"""The four pages. Features that arrive in later milestones say so plainly: nothing
here pretends to work."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from nova.ui import resources, theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.core_state import core_headline
from nova.ui.widgets.glass import GlassPanel
from nova.ui.widgets.orb import OrbWidget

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
    """The NOVA orb and the real core status. The conversation and input bar (M4.6) are
    added below the orb."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("Chat")
        layout = QVBoxLayout(self)
        layout.setSpacing(6)
        self.orb = OrbWidget(self)
        self.orb.setMaximumSize(QSize(340, 340))
        self.headline = QLabel(self)
        self.headline.setFont(theme.display_font(15))
        self.headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.headline.setAccessibleName("Core status")
        self.detail = QLabel(self)
        self.detail.setProperty("role", "muted")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for label in (self.headline, self.detail):
            label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        # Orb and status stay together, centred; spare height goes above and below.
        layout.addStretch(1)
        layout.addWidget(self.orb, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.headline)
        layout.addWidget(self.detail)
        layout.addStretch(1)
        self.apply_status(None)

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        headline = core_headline(snapshot)
        self.headline.setText(headline.title)
        self.detail.setText(headline.detail)
        self.orb.set_core_state(headline.state)
