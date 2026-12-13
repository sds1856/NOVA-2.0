"""The four pages. Features that arrive in later milestones say so plainly: nothing
here pretends to work."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QFocusEvent
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget

from nova.ui import resources, theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.chat import (
    SYSTEM_NOTICE,
    VOICE_NOTICE,
    ChatViewModel,
    SubmitResult,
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
    "Memory arrives in a later milestone. NOVA does not store memories yet: "
    "nothing you type is saved."
)
SKILLS_NOTICE = "Skills arrive in a later milestone. No skills are installed yet."
KEY_HINT = "Enter to send  ·  Shift+Enter for a new line"
HINT_MS = 6000  # how long a notice replaces the key hint
ORB_MIN = 160
ORB_MAX = 340
ORB_COMPACT = 112
COLUMN_MAX = 860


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

    Before the first message the orb sits in the middle with the honest notice under
    it; once there is a conversation the orb gets smaller and the messages take the
    space. The conversation lives only in ``self.chat`` (memory): nothing here talks to
    the backend or the kernel.
    """

    def __init__(self, parent: QWidget | None = None, *, hint_ms: int = HINT_MS) -> None:
        super().__init__(parent)
        self.setAccessibleName("Chat")
        self.chat = ChatViewModel()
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
        self.conversation = ChatView(self.chat, self.column)
        self.empty_notice = _Notice(SYSTEM_NOTICE, self.column)
        self.input_bar = InputBar(self.column)
        self.hint = QLabel(KEY_HINT, self.column)
        self.hint.setProperty("role", "faint")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.hint.setAccessibleName("Hint")
        column.addWidget(self.conversation, 1)
        column.addWidget(self.empty_notice)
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
        self.chat.subscribe(lambda _change: self._apply_mode())
        self._compact: bool | None = None
        self._apply_mode()
        self.apply_status(None)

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

    def _on_submitted(self, text: str) -> None:
        notice_before = self.chat.notice_shown
        result = self.chat.submit(text)
        if result is SubmitResult.SENT:
            self.input_bar.clear()
            self._reset_hint()
            if not notice_before and self.chat.notice_shown:
                announce(self.conversation, SYSTEM_NOTICE)
        elif result is SubmitResult.TOO_LONG:
            self.show_hint(too_long_notice(text))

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


class _Column(QWidget):
    """The conversation column: as wide as the page, up to ``COLUMN_MAX``."""

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(COLUMN_MAX, super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(0, super().minimumSizeHint().height())


class _Notice(QWidget):
    """An info icon and a short muted text, centred."""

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
