"""The system tray icon: Show / Hide the window, and Quit NOVA.

Closing the window always quits NOVA (ADR-0006): the window never disappears into the
tray on close. Hide is an explicit menu choice, and Quit stops NOVA the same way as
closing the window.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from nova.ui import resources

SHOW_TEXT = "Show NOVA"
HIDE_TEXT = "Hide NOVA"
QUIT_TEXT = "Quit NOVA"


class Tray:
    def __init__(self, window: QWidget, quit_app: Callable[[], None]) -> None:
        self._window = window
        self._quit_app = quit_app
        self.menu = QMenu()
        self.toggle_action = QAction(HIDE_TEXT, self.menu)
        self.quit_action = QAction(QUIT_TEXT, self.menu)
        self.menu.addAction(self.toggle_action)
        self.menu.addSeparator()
        self.menu.addAction(self.quit_action)
        self.menu.aboutToShow.connect(self.refresh)
        self.toggle_action.triggered.connect(self.toggle_window)
        self.quit_action.triggered.connect(self._quit_app)

        self.icon = QSystemTrayIcon(resources.app_icon())
        self.icon.setToolTip("NOVA")
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._on_activated)

    @staticmethod
    def available() -> bool:
        return QSystemTrayIcon.isSystemTrayAvailable()

    def show(self) -> None:
        self.icon.show()

    def hide(self) -> None:
        self.icon.hide()

    def refresh(self) -> None:
        self.toggle_action.setText(HIDE_TEXT if self._window.isVisible() else SHOW_TEXT)

    def toggle_window(self) -> None:
        if self._window.isVisible():
            self._window.hide()
        else:
            if self._window.isMinimized():
                self._window.showNormal()
            else:
                self._window.show()
            self._window.raise_()
            self._window.activateWindow()
        self.refresh()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_window()
