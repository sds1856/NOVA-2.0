"""The content header: the current page's title and the status panel toggle."""

from __future__ import annotations

from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from nova.ui import theme
from nova.ui.widgets.icon_button import IconButton

SHOW_STATUS = "Show system status"
HIDE_STATUS = "Hide system status"


class Header(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel(self)
        self.title.setFont(theme.display_font(18))
        self.title.setAccessibleName("Page title")
        self.status_toggle = IconButton("panel-right-open", SHOW_STATUS, self)
        layout.addWidget(self.title)
        layout.addStretch(1)
        layout.addWidget(self.status_toggle)

    def set_status_shown(self, shown: bool) -> None:
        self.status_toggle.set_icon_name("panel-right-close" if shown else "panel-right-open")
        self.status_toggle.set_label(HIDE_STATUS if shown else SHOW_STATUS)
