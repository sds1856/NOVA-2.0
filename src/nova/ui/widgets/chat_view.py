"""The conversation: a list model over ``ChatViewModel``, a bubble renderer and the view.

* ``QListView`` paints only the visible messages, so a long conversation stays cheap,
  and a new message repaints the list's viewport only (never the window or the orb).
* Text is laid out as plain text with ``QTextLayout``: no rich text, no links, no
  images, so nothing in a message can load a file or reach the network. Long words wrap
  anywhere instead of running off the bubble.
* Every message says who wrote it: "You", the AI service's name, or "NOVA (not AI)"
  for NOVA's own answers; a reply still arriving, stopped, cut off or failed says so.
* Screen readers read each message from ``AccessibleTextRole`` ("You, 14:02: …"). Up,
  Down, Page Up/Down, Home and End move through the messages; Ctrl+C (or the context
  menu) copies the selected message.
* Scrolling is per pixel; a new message scrolls into view with a short eased animation,
  or at once with reduced motion.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from PySide6.QtCore import (
    QAbstractListModel,
    QEasingCurve,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QFocusEvent,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QTextLayout,
    QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QListView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from nova.ui import resources
from nova.ui.theme import TOKENS, ui_font
from nova.ui.viewmodels.chat import ChatChange, ChatMessage, ChatViewModel, Sender
from nova.ui.widgets.focus import is_keyboard_focus

MESSAGE_ROLE = int(Qt.ItemDataRole.UserRole) + 1
SIDE_MARGIN = 8.0
ROW_GAP = 14.0
META_GAP = 5.0
PAD_X = 14.0
PAD_Y = 10.0
RADIUS = 14.0
ICON = 16.0
ICON_GAP = 9.0
MAX_BUBBLE = 640.0
BUBBLE_FRACTION = 0.78
SCROLL_MS = 220
_Index = QModelIndex | QPersistentModelIndex
NAVIGATION_KEYS = frozenset(
    {
        Qt.Key.Key_Up,
        Qt.Key.Key_Down,
        Qt.Key.Key_PageUp,
        Qt.Key.Key_PageDown,
        Qt.Key.Key_Home,
        Qt.Key.Key_End,
    }
)


class MessageListModel(QAbstractListModel):
    """Rows mirror ``ChatViewModel.messages``; updated from its change events."""

    rows_updated = Signal(list)  # rows whose text or state changed (a reply arriving)

    def __init__(self, chat: ChatViewModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._chat = chat
        self._messages: list[ChatMessage] = list(chat.messages)
        self._unsubscribe = chat.subscribe(self._apply)

    def detach(self) -> None:
        self._unsubscribe()

    def rowCount(self, parent: _Index = QModelIndex()) -> int:  # noqa: B008, N802 - Qt API
        return 0 if parent.isValid() else len(self._messages)

    def message(self, row: int) -> ChatMessage:
        return self._messages[row]

    def message_ids(self) -> set[int]:
        return {message.id for message in self._messages}

    def data(self, index: _Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._messages):
            return None
        message = self._messages[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return message.text
        if role == Qt.ItemDataRole.AccessibleTextRole:
            return message.accessible_text
        if role == MESSAGE_ROLE:
            return message
        return None

    def flags(self, index: _Index) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def _apply(self, change: ChatChange) -> None:
        if change.reset:
            self.beginResetModel()
            self._messages = list(self._chat.messages)
            self.endResetModel()
            return
        if change.removed:
            self.beginRemoveRows(QModelIndex(), 0, change.removed - 1)
            del self._messages[: change.removed]
            self.endRemoveRows()
        if change.added:
            first = len(self._messages)
            self.beginInsertRows(QModelIndex(), first, first + len(change.added) - 1)
            self._messages.extend(change.added)
            self.endInsertRows()
        if change.updated:
            current = self._chat.messages
            for row in change.updated:
                if 0 <= row < len(self._messages) and row < len(current):
                    self._messages[row] = current[row]
                    index = self.index(row, 0)
                    self.dataChanged.emit(index, index)
            self.rows_updated.emit(list(change.updated))


@dataclass(slots=True)
class _Laid:
    layout: QTextLayout
    text: str  # the text it was laid out for (a reply grows while it arrives)
    width: float  # the width it was laid out for
    text_width: float
    text_height: float


class MessageDelegate(QStyledItemDelegate):
    """Paints one message: the user's in a crimson-tinted bubble on the right, an AI
    reply in a glass card on the left, NOVA's own answers in a quieter card with an
    info icon."""

    def __init__(self, view: ChatView) -> None:
        super().__init__(view)
        self._view = view
        self._font = ui_font()
        self._meta_font = QFont(self._font)
        self._meta_font.setPointSizeF(self._font.pointSizeF() * 0.8)
        self._meta_height = QFontMetricsF(self._meta_font).height()
        self._cache: dict[int, _Laid] = {}
        self.layout_count = 0  # text layouts built (tests check that scrolling reuses them)

    def keep_only(self, message_ids: set[int]) -> None:
        """Drop the layouts of messages that are no longer in the conversation."""
        for message_id in set(self._cache) - message_ids:
            del self._cache[message_id]

    @property
    def cached_layouts(self) -> int:
        return len(self._cache)

    # ------------------------------------------------------------------ geometry

    def _bubble_max(self) -> float:
        width = self._view.viewport().width() - 2 * SIDE_MARGIN
        return max(min(width * BUBBLE_FRACTION, MAX_BUBBLE), 120.0)

    def _text_max(self, message: ChatMessage) -> float:
        extra = 2 * PAD_X + (ICON + ICON_GAP if message.sender is Sender.NOVA else 0.0)
        return max(self._bubble_max() - extra, 40.0)

    def laid_out(self, message: ChatMessage) -> _Laid:
        """The message's text layout for the current width (built once, then reused
        while the width stays the same)."""
        width = self._text_max(message)
        laid = self._cache.get(message.id)
        if laid is None or laid.width != width or laid.text != message.text:
            laid = self._lay_out(message.text, width)
            self._cache[message.id] = laid
        return laid

    def _lay_out(self, text: str, width: float) -> _Laid:
        self.layout_count += 1
        layout = QTextLayout(text.replace("\n", "\u2028"), self._font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.setCacheEnabled(True)
        height = 0.0
        natural = 0.0
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            line.setPosition(QPointF(0.0, height))
            height += line.height()
            natural = max(natural, line.naturalTextWidth())
        layout.endLayout()
        return _Laid(layout, text, width, min(natural, width), height)

    def _bubble_rect(self, message: ChatMessage, laid: _Laid, top: float) -> QRectF:
        extra = ICON + ICON_GAP if message.sender is Sender.NOVA else 0.0
        width = laid.text_width + extra + 2 * PAD_X
        height = max(laid.text_height, ICON if extra else 0.0) + 2 * PAD_Y
        y = top + ROW_GAP / 2 + self._meta_height + META_GAP
        if message.sender is Sender.USER:
            right = self._view.viewport().width() - SIDE_MARGIN
            return QRectF(right - width, y, width, height)
        return QRectF(SIDE_MARGIN, y, width, height)

    def sizeHint(self, option: QStyleOptionViewItem, index: _Index) -> QSize:  # noqa: N802 - Qt API
        message = cast("ChatMessage | None", index.data(MESSAGE_ROLE))
        if message is None:
            return QSize(0, 0)
        laid = self.laid_out(message)
        bubble = self._bubble_rect(message, laid, 0.0)
        return QSize(self._view.viewport().width(), round(bubble.bottom() + ROW_GAP / 2))

    # ------------------------------------------------------------------ painting

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: _Index) -> None:
        message = cast("ChatMessage | None", index.data(MESSAGE_ROLE))
        if message is None:
            return
        laid = self.laid_out(message)
        top = float(option.rect.top())  # type: ignore[attr-defined]
        bubble = self._bubble_rect(message, laid, top)
        user = message.sender is Sender.USER
        painter.save()
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # Who and when, above the bubble.
            painter.setFont(self._meta_font)
            painter.setPen(QColor(TOKENS.text_faint))
            meta = QRectF(bubble.left(), top + ROW_GAP / 2, bubble.width(), self._meta_height)
            if user:
                meta.setLeft(SIDE_MARGIN)
            align = Qt.AlignmentFlag.AlignRight if user else Qt.AlignmentFlag.AlignLeft
            painter.drawText(meta, int(align | Qt.AlignmentFlag.AlignVCenter), message.meta_label)

            path = QPainterPath()
            path.addRoundedRect(bubble.adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
            nova = message.sender is Sender.NOVA
            if user:
                painter.fillPath(path, QColor(TOKENS.accent_dim))
                painter.setPen(QPen(_alpha(TOKENS.accent, 110), 1.0))
            elif not nova:  # an AI reply
                painter.fillPath(path, QColor(TOKENS.surface_raised))
                painter.setPen(QPen(_alpha(TOKENS.accent_bright, 70), 1.0))
            else:
                painter.fillPath(path, QColor(TOKENS.surface_raised))
                painter.setPen(QPen(QColor(255, 255, 255, 20), 1.0))
            painter.drawPath(path)

            state = option.state  # type: ignore[attr-defined]
            if self._view.keyboard_focused and state & QStyle.StateFlag.State_HasFocus:
                painter.setPen(QPen(QColor(TOKENS.focus), 1.5))
                painter.drawRoundedRect(bubble.adjusted(-3, -3, 3, 3), RADIUS + 3, RADIUS + 3)

            text_x = bubble.left() + PAD_X
            if nova:
                icon = resources.icon("info", TOKENS.accent_bright).pixmap(
                    QSize(round(ICON), round(ICON)), self._view.devicePixelRatioF()
                )
                icon_rect = QRectF(text_x, bubble.top() + PAD_Y + 1, ICON, ICON)
                painter.drawPixmap(icon_rect, icon, QRectF(icon.rect()))
                text_x += ICON + ICON_GAP
            painter.setPen(QColor(TOKENS.text_muted if nova else TOKENS.text))
            laid.layout.draw(painter, QPointF(text_x, bubble.top() + PAD_Y))
        finally:
            painter.restore()


def _alpha(color: str, alpha: int) -> QColor:
    result = QColor(color)
    result.setAlpha(alpha)
    return result


class ChatView(QListView):
    COPY_TEXT = "Copy message"

    def __init__(self, chat: ChatViewModel, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.keyboard_focused = False
        self.reduced_motion = False
        self.context_menu: QMenu | None = None  # the open (or last) message menu
        self.message_model = MessageListModel(chat, self)
        self.delegate = MessageDelegate(self)
        self.setModel(self.message_model)
        self.setItemDelegate(self.delegate)
        self.setAccessibleName("Conversation")
        self.setAccessibleDescription(
            "Your messages and the replies, each with who wrote it. "
            "Use the arrow keys to move between messages."
        )
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setUniformItemSizes(False)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setMouseTracking(False)
        self.verticalScrollBar().setSingleStep(24)
        # An opaque viewport: repainting the conversation never repaints what is behind.
        self.viewport().setAutoFillBackground(True)
        self.setStyleSheet(
            f"QListView {{ background: {TOKENS.background}; border: none; outline: none; }}"
        )
        self._scroll = QPropertyAnimation(self.verticalScrollBar(), b"value", self)
        self._scroll.setDuration(SCROLL_MS)
        self._scroll.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.message_model.rowsInserted.connect(self._on_rows_inserted)
        self.message_model.rowsRemoved.connect(self._on_rows_removed)
        self.message_model.modelReset.connect(self._on_reset)
        self.message_model.rows_updated.connect(self._on_rows_updated)

    # ------------------------------------------------------------------ scrolling

    @property
    def scrolling(self) -> bool:
        return self._scroll.state() is QPropertyAnimation.State.Running

    def _on_rows_inserted(self, _parent: QModelIndex, _first: int, last: int) -> None:
        # The newest message becomes current (where arrow keys start), without Qt's
        # instant jump to it: scroll_to_end below eases there instead.
        self.setAutoScroll(False)
        self.setCurrentIndex(self.message_model.index(last, 0))
        self.setAutoScroll(True)
        # Items are laid out lazily: scroll once the new rows have their size.
        QTimer.singleShot(0, self.scroll_to_end)

    def _on_rows_removed(self, _parent: QModelIndex, _first: int, _last: int) -> None:
        self.delegate.keep_only(self.message_model.message_ids())

    def _on_reset(self) -> None:
        self.delegate.keep_only(self.message_model.message_ids())
        self._scroll.stop()
        QTimer.singleShot(0, self._jump_to_end)

    def _jump_to_end(self) -> None:
        self.doItemsLayout()
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())

    def _on_rows_updated(self, rows: list[int]) -> None:
        """A reply grew: its row gets its new size; the view follows it if it was
        showing the end."""
        following = self.at_end or self.scrolling
        for row in rows:
            self.delegate.sizeHintChanged.emit(self.message_model.index(row, 0))
        if following:
            QTimer.singleShot(0, self._jump_to_end)

    def scroll_to_end(self) -> None:
        self.doItemsLayout()
        bar = self.verticalScrollBar()
        target = bar.maximum()
        self._scroll.stop()
        if self.reduced_motion or not self.isVisible() or bar.value() == target:
            bar.setValue(target)
            return
        self._scroll.setStartValue(bar.value())
        self._scroll.setEndValue(target)
        self._scroll.start()

    @property
    def at_end(self) -> bool:
        bar = self.verticalScrollBar()
        return bar.value() >= bar.maximum()

    # ------------------------------------------------------------------ keyboard, copy

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = is_keyboard_focus(event)
        super().focusInEvent(event)
        if not self.currentIndex().isValid() and self.message_model.rowCount():
            self.setCurrentIndex(self.message_model.index(self.message_model.rowCount() - 1, 0))

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = False
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_current()
            event.accept()
            return
        if event.key() in NAVIGATION_KEYS:
            self.keyboard_focused = True  # arrow keys show where the focus is
        super().keyPressEvent(event)

    def copy_current(self) -> bool:
        index = self.currentIndex()
        if not index.isValid():
            return False
        QGuiApplication.clipboard().setText(str(index.data(Qt.ItemDataRole.DisplayRole)))
        return True

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt API
        """Right-click on a message: "Copy message". The menu opens with ``popup`` (not
        a nested ``exec`` loop), so nothing waits on it. From the keyboard (the Menu key
        or Shift+F10) the menu opens for the focused message, next to it."""
        keyboard = event.reason() is QContextMenuEvent.Reason.Keyboard
        index = self.currentIndex() if keyboard else self.indexAt(event.pos())
        if not index.isValid():
            event.ignore()
            return
        self.setCurrentIndex(index)
        where = event.globalPos()
        if keyboard:
            box = self.visualRect(index)
            where = self.viewport().mapToGlobal(
                box.topLeft() + QPoint(round(SIDE_MARGIN), box.height() // 2)
            )
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setAccessibleName("Message actions")
        menu.addAction(self.COPY_TEXT, self.copy_current)
        self.context_menu = menu
        menu.popup(where)
        event.accept()
