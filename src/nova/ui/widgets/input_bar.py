"""The input bar under the conversation: voice button, multi-line text field, send button.

* Enter sends; Shift+Enter starts a new line. Tab leaves the field (it never types a
  tab), so the bar works with the keyboard alone.
* The field grows with its text up to ``MAX_LINES`` lines, then scrolls.
* Pasting inserts plain text only (``QPlainTextEdit`` never accepts rich text).
* The microphone button is visual only: it never opens a microphone (PySide6-Essentials
  has no QtMultimedia and an architecture test forbids audio libraries). Pressing it
  only asks the page to show that voice input arrives in a later milestone.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPlainTextEdit, QSizePolicy, QWidget

from nova.ui import resources
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.chat import SubmitResult, check
from nova.ui.widgets.focus import is_keyboard_focus
from nova.ui.widgets.icon_button import IconButton

MAX_LINES = 6
PLACEHOLDER = "Type a message"
SEND_LABEL = "Send message"
VOICE_LABEL = "Voice input (not available yet)"
RADIUS = 22.0
BUTTON = 36
ENTER_KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter)


class ChatInput(QPlainTextEdit):
    """Multi-line text field: Enter asks to send, Shift+Enter adds a line."""

    submit_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setPlaceholderText(PLACEHOLDER)
        self.setAccessibleName("Message")
        self.setAccessibleDescription("Enter sends the message. Shift+Enter starts a new line.")
        self.setTabChangesFocus(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # Opaque, in the bar's own colour: the blinking cursor repaints only the field,
        # never the bar or the window behind it.
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Base, QColor(TOKENS.surface_raised))
        self.setPalette(palette)
        self._make_opaque()
        self.document().setDocumentMargin(4)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self._fit_height()

    def _make_opaque(self) -> None:
        self.viewport().setAutoFillBackground(True)

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        # The application style sheet turns the fill off whenever it polishes the field.
        if event.type() in (QEvent.Type.Polish, QEvent.Type.StyleChange):
            self._make_opaque()
        return handled

    @property
    def visible_lines(self) -> int:
        # QPlainTextEdit's document height is counted in (wrapped) lines.
        lines = math.ceil(self.document().documentLayout().documentSize().height())
        return max(1, min(lines, MAX_LINES))

    def _fit_height(self) -> None:
        line = self.fontMetrics().lineSpacing()
        margins = self.contentsMargins()
        height = (
            self.visible_lines * line
            + 2 * round(self.document().documentMargin())
            + margins.top()
            + margins.bottom()
        )
        if self.height() != height or self.minimumHeight() != height:
            self.setFixedHeight(height)
        # A scroll bar only once the text is taller than the field can grow.
        lines = self.document().documentLayout().documentSize().height()
        policy = Qt.ScrollBarPolicy
        self.setVerticalScrollBarPolicy(
            policy.ScrollBarAsNeeded if lines > MAX_LINES else policy.ScrollBarAlwaysOff
        )

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        if event.key() in ENTER_KEYS:
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.textCursor().insertText("\n")
                self.ensureCursorVisible()
            elif not event.isAutoRepeat():  # holding Enter sends once
                self.submit_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class SendButton(IconButton):
    """The send button: a crimson disc when there is something to send."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("send-horizontal", SEND_LABEL, parent, size=BUTTON)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
            enabled = self.isEnabled()
            fill = QColor(TOKENS.accent if enabled else TOKENS.surface_raised)
            if enabled and (self.isDown() or self.underMouse()):
                fill = QColor(TOKENS.accent_bright)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawEllipse(rect)
            if self.hasFocus() and self.keyboard_focused:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.text), 1.5))
                painter.drawEllipse(QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75))
            side = round(BUTTON * 0.46)
            color = "#FFFFFF" if enabled else TOKENS.text_faint
            pixmap = resources.icon(self.icon_name, color).pixmap(
                QSize(side, side), self.devicePixelRatioF()
            )
            offset = (BUTTON - side) / 2
            painter.drawPixmap(QRectF(offset, offset, side, side), pixmap, QRectF(pixmap.rect()))
        finally:
            painter.end()


class InputBar(QFrame):
    """Emits ``submitted`` with the field's text (Enter or the send button) and
    ``voice_requested`` when the microphone button is pressed. Sending is decided by the
    page (``ChatViewModel.submit``); the bar clears itself only via ``clear``."""

    submitted = Signal(str)
    voice_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("inputBar")
        self.setAccessibleName("Message input")
        self._focused = False
        self._keyboard_focus = False
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 7, 8, 7)
        row.setSpacing(6)
        self.voice_button = IconButton("mic", VOICE_LABEL, self, size=BUTTON)
        self.voice_button.setAccessibleDescription("Voice input arrives in a later milestone.")
        self.editor = ChatInput(self)
        self.send_button = SendButton(self)
        row.addWidget(self.voice_button, 0, Qt.AlignmentFlag.AlignBottom)
        row.addWidget(self.editor, 1, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignBottom)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        QWidget.setTabOrder(self.voice_button, self.editor)
        QWidget.setTabOrder(self.editor, self.send_button)

        self.editor.submit_requested.connect(self.submit)
        self.editor.textChanged.connect(self._update_send)
        self.editor.installEventFilter(self)
        self.send_button.clicked.connect(self.submit)
        self.voice_button.clicked.connect(self.voice_requested)
        self._update_send()

    @property
    def text(self) -> str:
        return self.editor.toPlainText()

    def clear(self) -> None:
        self.editor.clear()

    def submit(self) -> None:
        text = self.text
        if check(text) is SubmitResult.EMPTY:
            return  # nothing to send: Enter in an empty field does nothing
        self.submitted.emit(text)

    def _update_send(self) -> None:
        self.send_button.setEnabled(check(self.text) is not SubmitResult.EMPTY)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if (
            watched is self.editor
            and isinstance(event, QFocusEvent)
            and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut)
        ):
            self._focused = event.type() is QEvent.Type.FocusIn
            self._keyboard_focus = self._focused and is_keyboard_focus(event)
            self.update()
        return super().eventFilter(watched, event)

    @property
    def focused(self) -> bool:
        return self._focused

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            radius = min(RADIUS, rect.height() / 2)
            painter.setBrush(QColor(TOKENS.surface_raised))
            if self._focused:
                border = QColor(TOKENS.accent_bright if self._keyboard_focus else TOKENS.accent)
                pen = QPen(border, 1.5 if self._keyboard_focus else 1.0)
            else:
                pen = QPen(QColor(255, 255, 255, 26), 1.0)
            painter.setPen(pen)
            painter.drawRoundedRect(rect, radius, radius)
        finally:
            painter.end()
