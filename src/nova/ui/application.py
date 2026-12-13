"""``nova --gui``: create the Qt application and run the window on the main thread.

``app.run_gui`` calls ``run(backend)`` while the kernel runs on its own thread. This
module sees NOVA only through ``nova.ui.contracts.Backend``.

* Any failure before the window is shown raises ``UiUnavailableError`` (exit code 3).
* The window closes itself when the backend reports STOPPING or STOPPED (Ctrl+C in the
  console, a tray Quit, or a stop request from elsewhere).
* A short wake-up timer lets Python run signal handlers (Ctrl+C, Ctrl+Break) while
  Qt's event loop is waiting.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from nova.ui import platform, resources, theme
from nova.ui.contracts import Backend, Phase, StatusSnapshot, UiPreferences, UiUnavailableError
from nova.ui.main_window import MainWindow
from nova.ui.qt_log import install_qt_message_handler
from nova.ui.status_bridge import StatusBridge
from nova.ui.tray import Tray

logger = logging.getLogger("nova.ui")

WAKE_INTERVAL_MS = 200
WINDOW_SHOWN_MESSAGE = "Desktop window shown"
CLOSING_PHASES = frozenset({Phase.STOPPING, Phase.STOPPED})


def display_problem(environ: Mapping[str, str], platform_name: str) -> str | None:
    """Why no window can be shown, or None. Checked first: without a display, Qt would
    abort the whole process instead of raising an error NOVA can report."""
    if platform_name in ("win32", "darwin") or environ.get("QT_QPA_PLATFORM"):
        return None
    if environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY"):
        return None
    return "no display found (neither DISPLAY nor WAYLAND_DISPLAY is set)"


def _application() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    # Displays at 125 % or 150 % scale by exactly that factor (Qt's default in Qt 6,
    # stated here so it cannot change underneath us).
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    # Qt reads options such as -platform from argv: give it none of the user's arguments.
    app = QApplication(["nova"])
    app.setApplicationName("NOVA")
    return app


class _Shell:
    """One window session: the application, window, status bridge and timers."""

    def __init__(self, backend: Backend, on_shown: Callable[[MainWindow], None] | None) -> None:
        self.app = _application()
        self.app.setQuitOnLastWindowClosed(True)  # closing the window quits NOVA
        fonts = resources.load_fonts()
        theme.apply_theme(self.app)
        self.window = MainWindow(backend)
        self.window.apply_status(backend.latest_status())
        self.tray: Tray | None = None
        self.apply_tray(backend.preferences().tray_icon)
        self.window.preferences_changed.connect(self._on_preferences_changed)
        self.bridge = StatusBridge(backend)
        self.bridge.status.connect(self._on_status)
        self._closing = False
        self.window.closed.connect(self._on_window_closed)

        self.wake = QTimer(self.app)
        self.wake.setInterval(WAKE_INTERVAL_MS)
        self.wake.timeout.connect(lambda: None)

        dark_frame = platform.style_native_frame(int(self.window.winId()))
        self.window.show()
        logger.info(
            "%s (platform %s, scale %.2f, dark title bar %s, tray icon %s, layout %s, fonts %s)",
            WINDOW_SHOWN_MESSAGE,
            QGuiApplication.platformName(),
            self.window.devicePixelRatioF(),
            "on" if dark_frame else "off",
            "on" if self.tray is not None else "off",
            self.window.layout_spec.mode,
            ", ".join(fonts.families) or "system only",
        )
        self.wake.start()
        # Delivered inside the event loop: a stop requested before the window appeared
        # still closes it.
        latest = backend.latest_status()
        if latest is not None:
            QTimer.singleShot(0, lambda: self._on_status(latest))
        if on_shown is not None:
            QTimer.singleShot(0, lambda: on_shown(self.window))

    def _on_preferences_changed(self, preferences: object) -> None:
        if isinstance(preferences, UiPreferences):
            self.apply_tray(preferences.tray_icon)

    def apply_tray(self, wanted: bool) -> None:
        """Show or remove the tray icon to match the ``tray_icon`` preference."""
        if wanted and self.tray is None and Tray.available():
            self.tray = Tray(self.window, self.quit)
            self.tray.show()
            logger.info("Tray icon shown")
        elif not wanted and self.tray is not None:
            self.tray.hide()
            self.tray = None
            logger.info("Tray icon removed")

    def _on_status(self, snapshot: StatusSnapshot) -> None:
        self.window.apply_status(snapshot)
        if snapshot.phase in CLOSING_PHASES and not self._closing:
            logger.info("Closing the window: NOVA is shutting down")
            self.quit()

    def _on_window_closed(self) -> None:
        self._closing = True  # the user closed it: Qt ends the event loop

    def quit(self) -> None:
        """Close the window and end the event loop: NOVA then stops (run_gui). Used for
        a stop from elsewhere and for the tray's Quit; the event loop is ended
        explicitly too, because closing a window hidden from the tray does not."""
        if self._closing:
            return
        self._closing = True
        self.window.close()
        self.app.quit()

    def close(self) -> None:
        self.bridge.close()
        self.wake.stop()
        if self.tray is not None:
            self.tray.hide()
        self.window.hide()
        self.window.deleteLater()


def run(
    backend: Backend,
    *,
    on_shown: Callable[[MainWindow], None] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Show the window and run Qt's event loop until it closes. Returns Qt's exit code."""
    problem = display_problem(os.environ if environ is None else environ, sys.platform)
    if problem is not None:
        raise UiUnavailableError(problem)
    restore_log = install_qt_message_handler()
    try:
        try:
            shell = _Shell(backend, on_shown)
        except Exception as exc:  # any start-up failure is exit code 3
            raise UiUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        try:
            return shell.app.exec()
        finally:
            shell.close()
    finally:
        restore_log()
