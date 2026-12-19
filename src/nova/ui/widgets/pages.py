"""The four pages. Features that arrive in later milestones say so plainly: nothing
here pretends to work."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QFocusEvent, QResizeEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nova.ui import resources, theme
from nova.ui.contracts import Backend, StatusSnapshot
from nova.ui.status_bridge import ChatBridge
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.chat import (
    NEW_TITLE,
    VOICE_NOTICE,
    ChatChange,
    ChatViewModel,
    SubmitResult,
    ai_notice,
    too_long_notice,
)
from nova.ui.viewmodels.core_state import core_headline
from nova.ui.widgets.announce import announce
from nova.ui.widgets.chat_view import ChatView
from nova.ui.widgets.focus import is_keyboard_focus
from nova.ui.widgets.glass import GlassPanel
from nova.ui.widgets.input_bar import InputBar
from nova.ui.widgets.orb import OrbWidget

MEMORY_NOTICE = (
    "Memory arrives in a later milestone. NOVA does not learn or store memories yet; "
    "your chat conversations are saved on this PC and can be deleted on the Chat page."
)
SKILLS_NOTICE = "Skills arrive in a later milestone. No skills are installed yet."
KEY_HINT = "Enter to send  ·  Shift+Enter for a new line"
HINT_MS = 6000  # how long a notice replaces the key hint
ORB_MIN = 160
ORB_MAX = 340
ORB_COMPACT = 112
COLUMN_MAX = 860
HISTORY_MENU_ITEMS = 30


class PlaceholderPage(QWidget):
    def __init__(self, title: str, icon_name: str, notice: str, parent: QWidget | None = None):
        super().__init__(parent)
        # Focusable (Tab, or Ctrl+2 / Ctrl+3), so a screen reader reads the notice.
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName(title)
        self.setAccessibleDescription(notice)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        self.card = card = GlassPanel(self)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(28, 28, 28, 28)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon = QLabel(card)
        icon.setPixmap(
            resources.icon(icon_name, TOKENS.accent_bright).pixmap(
                QSize(36, 36), self.devicePixelRatioF()
            )
        )
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        heading = QLabel(title, card)
        heading.setFont(theme.display_font(16, bold=True))
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.notice = QLabel(notice, card)
        self.notice.setProperty("role", "muted")
        self.notice.setWordWrap(True)
        self.notice.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.notice.setMaximumWidth(460)
        for widget in (icon, heading, self.notice):
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addWidget(card, 1)

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.card.set_focus_ring(is_keyboard_focus(event))
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.card.set_focus_ring(False)
        super().focusOutEvent(event)


class ChatPage(QWidget):
    """The NOVA orb with the real core status, the conversation and the input bar.

    Before the first message the orb sits in the middle with one honest line about
    where replies come from; once there is a conversation the orb gets smaller and the
    messages take the space. Messages go to NOVA's backend, which saves them and writes
    the reply on the kernel thread; replies arrive through a :class:`ChatBridge`.
    """

    def __init__(
        self, backend: Backend, parent: QWidget | None = None, *, hint_ms: int = HINT_MS
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName("Chat")
        self._backend = backend
        self.chat = ChatViewModel(backend)
        self.bridge = ChatBridge(backend, self)
        self.bridge.update.connect(self.chat.apply)
        self._hint_ms = hint_ms
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.orb = OrbWidget(self)
        self.headline = QLabel(self)
        self.headline.setFont(theme.display_font(15))
        self.headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.headline.setAccessibleName("Core status")
        self.detail = QLabel(self)
        self.detail.setProperty("role", "muted")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for label in (self.headline, self.detail):
            label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

        self.column = _Column(self)
        column = QVBoxLayout(self.column)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        self.conversation_bar = _ConversationBar(self.column)
        self.confirm_bar = _ConfirmBar(self.column)
        self.conversation = ChatView(self.chat, self.column)
        self.empty_notice = _Notice(ai_notice(None), self.column)
        self.reply_bar = _ReplyBar(self.column)
        self.input_bar = InputBar(self.column)
        self.hint = QLabel(KEY_HINT, self.column)
        self.hint.setProperty("role", "faint")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.hint.setAccessibleName("Hint")
        self.hint.setWordWrap(True)
        column.addWidget(self.conversation_bar)
        column.addWidget(self.confirm_bar)
        column.addWidget(self.conversation, 1)
        column.addWidget(self.empty_notice)
        column.addWidget(self.reply_bar)
        column.addWidget(self.input_bar)
        column.addWidget(self.hint)
        self._hint_timer = QTimer(self)
        self._hint_timer.setSingleShot(True)
        self._hint_timer.timeout.connect(self._reset_hint)

        # Orb and status stay together; the stretches around them hold the spare height
        # until there is a conversation, which then takes it.
        layout.addStretch(1)
        layout.addWidget(self.orb, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.headline)
        layout.addWidget(self.detail)
        layout.addStretch(1)
        layout.addWidget(self.column, 0, Qt.AlignmentFlag.AlignHCenter)
        self._layout = layout

        self.input_bar.submitted.connect(self._on_submitted)
        self.input_bar.voice_requested.connect(self.show_voice_notice)
        self.conversation_bar.new_button.clicked.connect(self.new_conversation)
        self.conversation_bar.history_button.clicked.connect(self.show_history_menu)
        self.reply_bar.stop_button.clicked.connect(self.chat.stop)
        self.reply_bar.retry_button.clicked.connect(self.retry)
        self.confirm_bar.confirm_button.clicked.connect(self._delete_all_confirmed)
        self.confirm_bar.cancel_button.clicked.connect(self.confirm_bar.hide)
        self.chat.subscribe(self._on_change)
        self.history_menu: QMenu | None = None
        self._compact: bool | None = None
        self._apply_mode()
        self._update_controls()
        self.apply_status(None)

    def shutdown(self) -> None:
        """Stop listening for replies (the window is closing). The history stays saved."""
        self.bridge.close()
        self.chat.clear()

    # ------------------------------------------------------------------ status

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        headline = core_headline(snapshot)
        previous = self.headline.text()
        self.headline.setText(headline.title)
        self.detail.setText(headline.detail)
        self.orb.set_core_state(headline.state)
        if previous and previous != headline.title:  # not the first one, never repeated
            text = f"NOVA: {headline.title}. {headline.detail}".strip()
            announce(self.headline, text)
        self.refresh_ai_notice()

    def refresh_ai_notice(self) -> None:
        self.empty_notice.set_text(ai_notice(self._backend.providers()))

    def set_reduced_motion(self, reduced: bool) -> None:
        self.orb.set_reduced_motion(reduced)
        self.conversation.reduced_motion = reduced

    # ------------------------------------------------------------------ conversation

    @property
    def compact(self) -> bool:
        """True once there is a conversation (smaller orb, messages fill the page)."""
        return bool(self._compact)

    def _apply_mode(self) -> None:
        compact = self.chat.has_messages
        if compact == self._compact:
            return
        self._compact = compact
        self.conversation.setVisible(compact)
        self.empty_notice.setVisible(not compact)
        if compact:
            self.orb.setMinimumSize(QSize(ORB_COMPACT, ORB_COMPACT))
            self.orb.setMaximumSize(QSize(ORB_COMPACT, ORB_COMPACT))
        else:
            self.orb.setMinimumSize(QSize(ORB_MIN, ORB_MIN))
            self.orb.setMaximumSize(QSize(ORB_MAX, ORB_MAX))
        spare = 0 if compact else 1
        self._layout.setStretch(0, spare)
        self._layout.setStretch(4, spare)
        self._layout.setStretch(5, 1 - spare)

    def _on_change(self, change: ChatChange) -> None:
        self._apply_mode()
        self._update_controls()
        if change.notice:
            self.show_hint(change.notice)
        if change.announcement:
            announce(self.conversation, change.announcement)

    def _update_controls(self) -> None:
        self.conversation_bar.set_title(self.chat.title)
        self.reply_bar.update_state(self.chat.writing_label, self.chat.busy, self.chat.can_retry)

    def _on_submitted(self, text: str) -> None:
        result = self.chat.submit(text)
        if result is SubmitResult.SENT:
            self.input_bar.clear()
            self._reset_hint()
        elif result is SubmitResult.TOO_LONG:
            self.show_hint(too_long_notice(text))
        elif result is SubmitResult.BUSY:
            self.show_hint(self.chat.problem)
        # REFUSED: the change listener already showed why; the text stays to be edited

    def retry(self) -> None:
        if self.chat.retry():
            self._reset_hint()

    def new_conversation(self) -> None:
        self.confirm_bar.hide()
        self.chat.new_conversation()
        self.focus_input(Qt.FocusReason.OtherFocusReason)
        announce(self.conversation_bar, "New conversation")

    def open_conversation(self, conversation_id: int) -> None:
        self.confirm_bar.hide()
        if self.chat.open(conversation_id):
            announce(
                self.conversation_bar,
                f"Opened {self.chat.title}, {len(self.chat.messages)} messages",
            )

    def delete_current(self) -> None:
        self.confirm_bar.hide()
        self.chat.delete_current()

    def ask_delete_all(self) -> None:
        count = len(self.chat.conversations())
        if not count:
            self.show_hint("There are no saved conversations.")
            return
        self.confirm_bar.ask(f"Delete all {count} saved conversation(s)? This cannot be undone.")

    def _delete_all_confirmed(self) -> None:
        self.confirm_bar.hide()
        self.chat.delete_all()
        self.focus_input(Qt.FocusReason.OtherFocusReason)

    def show_history_menu(self) -> None:
        """Saved conversations to open, and the delete commands. The menu opens with
        ``popup`` (no nested event loop)."""
        button = self.conversation_bar.history_button
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        menu.setAccessibleName("Conversation history")
        conversations = self.chat.conversations()[:HISTORY_MENU_ITEMS]
        if not conversations:
            empty = menu.addAction("No saved conversations")
            empty.setEnabled(False)
        for summary in conversations:
            title = summary.title if len(summary.title) <= 60 else summary.title[:59] + "..."
            action = menu.addAction(title.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(summary.conversation_id == self.chat.conversation_id)
            action.triggered.connect(
                lambda _=False, cid=summary.conversation_id: self.open_conversation(cid)
            )
        menu.addSeparator()
        delete = menu.addAction("Delete this conversation", self.delete_current)
        delete.setEnabled(self.chat.has_messages and not self.chat.busy)
        delete_all = menu.addAction("Delete all conversations...", self.ask_delete_all)
        delete_all.setEnabled(bool(conversations))
        self.history_menu = menu
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def focus_input(self, reason: Qt.FocusReason = Qt.FocusReason.OtherFocusReason) -> None:
        self.input_bar.editor.setFocus(reason)

    # ------------------------------------------------------------------ hints

    def show_voice_notice(self) -> None:
        """The microphone button's only effect: say that voice input is not here yet."""
        self.show_hint(VOICE_NOTICE)

    def show_hint(self, text: str) -> None:
        self.hint.setProperty("role", "notice")
        self.hint.setText(text)
        _restyle(self.hint)
        self._hint_timer.start(self._hint_ms)
        announce(self.hint, text)

    def _reset_hint(self) -> None:
        self._hint_timer.stop()
        if self.hint.text() != KEY_HINT:
            self.hint.setProperty("role", "faint")
            self.hint.setText(KEY_HINT)
            _restyle(self.hint)


class _ConversationBar(QWidget):
    """The conversation's title, "New chat" and "History"."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.title = _ElidedLabel(NEW_TITLE, self)
        self.title.setProperty("role", "muted")
        self.title.setAccessibleName("Conversation title")
        self.new_button = QPushButton("New chat", self)
        self.new_button.setAccessibleName("New chat")
        self.new_button.setAccessibleDescription(
            "Start a new conversation. The current one stays saved."
        )
        self.history_button = QPushButton("History", self)
        self.history_button.setAccessibleName("Conversation history")
        self.history_button.setAccessibleDescription(
            "Open a saved conversation, or delete conversations."
        )
        row.addWidget(self.title, 1)
        row.addWidget(self.new_button)
        row.addWidget(self.history_button)

    def set_title(self, title: str) -> None:
        self.title.set_full_text(title)


class _ElidedLabel(QLabel):
    """One line that ends in "..." when it does not fit; the whole text is in the
    tooltip and the accessible description."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._full = ""
        self.set_full_text(text)

    @property
    def full_text(self) -> str:
        return self._full

    def set_full_text(self, text: str) -> None:
        self._full = text
        self.setToolTip(text)
        self.setAccessibleDescription(text)
        self._elide()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        width = max(self.width(), 1)
        shown = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, width)
        if shown != self.text():
            self.setText(shown)


class _ReplyBar(QWidget):
    """Who is writing, Stop (while a reply arrives) and Retry (after it went wrong)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.status = QLabel(self)
        self.status.setProperty("role", "muted")
        self.status.setAccessibleName("Reply status")
        self.stop_button = QPushButton("Stop", self)
        self.stop_button.setAccessibleName("Stop the reply")
        self.stop_button.setAccessibleDescription("The part already written is kept.")
        self.retry_button = QPushButton("Retry", self)
        self.retry_button.setAccessibleName("Answer again")
        self.retry_button.setAccessibleDescription("Ask the last question again.")
        row.addWidget(self.status, 1)
        row.addWidget(self.stop_button)
        row.addWidget(self.retry_button)

    def update_state(self, writing: str, busy: bool, can_retry: bool) -> None:
        if writing != self.status.text():
            self.status.setText(writing)
            if writing:
                announce(self.status, writing)
        self.stop_button.setVisible(busy)
        self.retry_button.setVisible(can_retry)
        self.setVisible(busy or can_retry)


class _ConfirmBar(GlassPanel):
    """An inline question (no modal dialog): used before deleting all conversations."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 10, 14, 10)
        row.setSpacing(8)
        self.question = QLabel(self)
        self.question.setWordWrap(True)
        self.confirm_button = QPushButton("Delete all", self)
        self.cancel_button = QPushButton("Cancel", self)
        row.addWidget(self.question, 1)
        row.addWidget(self.confirm_button)
        row.addWidget(self.cancel_button)
        self.hide()

    def ask(self, question: str) -> None:
        self.question.setText(question)
        self.setAccessibleName(question)
        self.show()
        self.cancel_button.setFocus(Qt.FocusReason.OtherFocusReason)  # the safe choice
        announce(self.question, question)


class _Column(QWidget):
    """The conversation column: as wide as the page, up to ``COLUMN_MAX``."""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(COLUMN_MAX, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, super().minimumSizeHint().height())


class _Notice(QWidget):
    """An info icon and a short muted text, centred."""

    def set_text(self, text: str) -> None:
        if text != self.label.text():
            self.label.setText(text)
            self.setAccessibleDescription(text)

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 4)
        row.setSpacing(8)
        icon = QLabel(self)
        icon.setPixmap(
            resources.icon("info", TOKENS.accent_bright).pixmap(
                QSize(16, 16), self.devicePixelRatioF()
            )
        )
        self.label = QLabel(text, self)
        self.label.setProperty("role", "muted")
        self.label.setWordWrap(True)
        self.setAccessibleName("Notice")
        self.setAccessibleDescription(text)
        row.addStretch(1)
        row.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self.label)
        row.addStretch(1)


def _restyle(widget: QWidget) -> None:
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
