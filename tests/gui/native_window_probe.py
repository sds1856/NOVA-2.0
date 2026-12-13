"""Native window behaviour (run in its own process by test_native_window.py).

On Windows this uses Qt's real ``windows`` platform: a real top-level window with the
Windows frame, Windows fonts and Windows' DPI handling at the scale given through
QT_SCALE_FACTOR. Elsewhere it uses the offscreen platform. Prints one JSON line with
what happened at each step; the test decides what must hold.

Usage: python -m tests.gui.native_window_probe
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable

from PySide6.QtCore import QByteArray, QRect
from PySide6.QtWidgets import QApplication

from tests.gui.conftest import OFFSCREEN_ARGV


def wait(condition: Callable[[], bool], seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    QApplication.processEvents()
    return condition()


def rect(r: QRect) -> list[int]:
    return [r.x(), r.y(), r.width(), r.height()]


def main() -> None:
    native = sys.platform == "win32"
    argv = ["nova-native-probe"] if native else ["nova-native-probe", *OFFSCREEN_ARGV[1:]]
    app = QApplication(argv)
    from nova.ui import platform, resources, theme
    from nova.ui.main_window import MIN_SIZE, MainWindow
    from tests.gui.fakes import FakeBackend
    from tests.gui.layout_probe import PAGES, SMALL_WORK_AREAS, problems

    smallest_work_area = SMALL_WORK_AREAS[-1]
    from tests.ui.test_status_panel_model import running

    resources.load_fonts()
    theme.apply_theme(app)
    platform.system_prefers_reduced_motion = lambda: False  # the orb animates
    backend = FakeBackend(running())
    window = MainWindow(backend)
    window.show()
    window.apply_status(running())
    shown = wait(window.isVisible)
    screen = window.screen()
    available = screen.availableGeometry()
    report: dict[str, object] = {
        "platform": app.platformName(),
        "scale": os.environ.get("QT_SCALE_FACTOR", "1"),
        "dpr": window.devicePixelRatioF(),
        "screens": len(app.screens()),
        "available": rect(available),
        "shown": shown,
        "dark_title_bar": platform.style_native_frame(int(window.winId())) if native else None,
        "orb_animating": wait(lambda: window.chat_page.orb.animating),
    }
    normal = window.geometry()

    window.showMinimized()
    report["minimized"] = wait(window.isMinimized)
    report["orb_paused_when_minimized"] = wait(lambda: not window.chat_page.orb.animating)

    window.showNormal()
    report["restored"] = wait(lambda: not window.isMinimized() and window.isVisible())
    report["orb_resumed"] = wait(lambda: window.chat_page.orb.animating)

    window.showMaximized()
    report["maximized"] = wait(window.isMaximized)
    wait(lambda: window.width() >= min(available.width(), MIN_SIZE.width()) - 2, 1.0)
    frame = window.frameGeometry()
    report["maximized_frame"] = rect(frame)
    report["maximized_fills_work_area"] = (
        abs(window.width() - available.width()) <= 24
        and window.height() <= available.height()
        and window.height() >= available.height() - 64  # minus the title bar
    ) or (
        # A work area smaller than NOVA's minimum size: NOVA keeps its minimum.
        available.width() < MIN_SIZE.width() or available.height() < MIN_SIZE.height()
    )
    found: list[str] = []
    for key in PAGES:
        window.show_page(key)
        found += problems(window, f"maximized {key}")
    report["maximized_problems"] = found
    # Below this work area (for example a 1024 x 768 screen at 200 %, which Windows
    # does not offer) NOVA's layout is not guaranteed; the test only reports it.
    report["work_area_supported"] = available.width() >= smallest_work_area[0] and (
        available.height() >= smallest_work_area[1]
    )
    window.show_page("chat")

    window.showNormal()
    wait(lambda: not window.isMaximized())
    wait(lambda: window.geometry().size() == normal.size(), 1.5)
    report["normal_size_back"] = window.geometry().size() == normal.size()

    window.resize(MIN_SIZE.width() - 200, MIN_SIZE.height() - 200)
    wait(lambda: False, 0.3)
    report["min_size_held"] = (
        window.width() >= MIN_SIZE.width() and window.height() >= MIN_SIZE.height()
    )

    # A saved position on a monitor that is no longer connected: Qt moves the window
    # back onto a screen that exists.
    window.move(available.right() + 4000, available.bottom() + 4000)
    wait(lambda: False, 0.2)
    lost = window.saveGeometry()
    window.close()
    wait(lambda: not window.isVisible())
    backend.window_state = bytes(QByteArray(lost).toBase64().data()).decode("ascii")
    again = MainWindow(backend)
    again.show()
    wait(again.isVisible)
    report["off_screen_restored_onto_a_screen"] = any(
        s.availableGeometry().intersects(again.frameGeometry()) for s in app.screens()
    )
    report["closed_cleanly"] = again.close()
    print(json.dumps(report))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
