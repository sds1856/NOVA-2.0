"""The four pages. Features that arrive in later milestones say so plainly: nothing
here pretends to work."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from nova.ui import resources, theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.core_state import core_headline
from nova.ui.widgets.glass import GlassPanel

MEMORY_NOTICE = (
    "Memory arrives in a later milestone. NOVA does not store memories yet: "
    "nothing you type is saved."
)
SKILLS_NOTICE = "Skills arrive in a later milestone. No skills are installed yet."
SETTINGS_NOTICE = "Settings for the desktop window are on the way."


class PlaceholderPage(QWidget):
    def __init__(self, title: str, icon_name: str, notice: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setAccessibleName(title)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 8, 0, 0)
        card = GlassPanel(self)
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


class ChatPage(QWidget):
    """M4.4: NOVA's mark and real core status. The orb (M4.5) and the conversation and
    input bar (M4.6) are added here."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("Chat")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(8)
        self.wordmark = QLabel("NOVA", self)
        self.wordmark.setFont(theme.display_font(32, bold=True))
        self.wordmark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.headline = QLabel(self)
        self.headline.setFont(theme.display_font(14))
        self.headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.headline.setAccessibleName("Core status")
        self.detail = QLabel(self)
        self.detail.setProperty("role", "muted")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for widget in (self.wordmark, self.headline, self.detail):
            layout.addWidget(widget)
        self.apply_status(None)

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        headline = core_headline(snapshot)
        self.headline.setText(headline.title)
        self.detail.setText(headline.detail)
