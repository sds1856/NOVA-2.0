"""The right-hand system status panel. Every value comes from a real status snapshot."""

from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from nova.ui import theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.viewmodels.core_state import core_headline
from nova.ui.widgets.glass import GlassPanel
from nova.ui.widgets.icon_button import IconButton


class StatusPanel(GlassPanel):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("System status")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 14, 20)
        layout.setSpacing(6)

        top = QWidget(self)
        row = QHBoxLayout(top)
        row.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("System status", top)
        self.title.setFont(theme.display_font(12, bold=True))
        self.close_button = IconButton("x", "Close system status", top, size=30)
        row.addWidget(self.title)
        row.addStretch(1)
        row.addWidget(self.close_button)
        layout.addWidget(top)

        self.headline = QLabel(self)
        self.headline.setAccessibleName("Core status")
        self.detail = QLabel(self)
        self.detail.setProperty("role", "muted")
        self.detail.setWordWrap(True)
        self.detail.setAccessibleName("Core status detail")
        layout.addWidget(self.headline)
        layout.addWidget(self.detail)
        layout.addStretch(1)
        self.set_drawer(False)
        self.apply_status(None)

    def set_drawer(self, drawer: bool) -> None:
        """As a drawer the panel has its own close button."""
        self.close_button.setVisible(drawer)

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        headline = core_headline(snapshot)
        self.headline.setText(headline.title)
        self.detail.setText(headline.detail)
