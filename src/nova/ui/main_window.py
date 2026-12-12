"""The NOVA main window: a native Windows frame around NOVA's own dark content.

Windows draws the title bar and the minimise, maximise and close buttons (snap layouts,
accessibility and scaling stay native); ``nova.ui.platform`` asks for a dark title bar.
Closing the window quits NOVA (ADR-0006): it never hides itself on close.
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QLabel, QMainWindow, QVBoxLayout, QWidget

from nova.ui import resources, theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.viewmodels.core_state import core_headline

WINDOW_TITLE = "NOVA"
MIN_SIZE = QSize(960, 600)
DEFAULT_SIZE = QSize(1280, 800)
DEFAULT_SCREEN_FRACTION = 0.9


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(WINDOW_TITLE)
        self.setWindowIcon(resources.app_icon())
        self.setMinimumSize(MIN_SIZE)
        self._size_for_screen()

        root = QWidget(self)
        root.setObjectName("novaRoot")
        layout = QVBoxLayout(root)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(8)

        self.wordmark = QLabel("NOVA", root)
        self.wordmark.setFont(theme.display_font(32, bold=True))
        self.wordmark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.wordmark.setAccessibleName("NOVA")

        self.headline = QLabel(root)
        self.headline.setFont(theme.display_font(14))
        self.headline.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.headline.setAccessibleName("Core status")

        self.detail = QLabel(root)
        self.detail.setProperty("role", "muted")
        self.detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail.setAccessibleName("Core status detail")

        for widget in (self.wordmark, self.headline, self.detail):
            layout.addWidget(widget)
        self.setCentralWidget(root)
        self.apply_status(None)

    def _size_for_screen(self) -> None:
        available = self.screen().availableGeometry().size() * DEFAULT_SCREEN_FRACTION
        self.resize(QSize(DEFAULT_SIZE).boundedTo(available).expandedTo(MIN_SIZE))

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        headline = core_headline(snapshot)
        self.headline.setText(headline.title)
        self.detail.setText(headline.detail)
