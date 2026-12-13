"""Measures the idle CPU of the whole main window on the Chat page (run in its own
process by test_chat_cpu.py): the animated orb, the text cursor blinking in the message
field and, with ``conversation``, a 20-message conversation on screen.

Prints one JSON line. The scale is set by the caller through QT_SCALE_FACTOR.
Usage: python -m tests.gui.window_cpu_probe SECONDS empty|conversation
"""

from __future__ import annotations

import json
import sys
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from tests.gui.conftest import OFFSCREEN_ARGV


def main() -> None:
    seconds = float(sys.argv[1])
    mode = sys.argv[2]
    app = QApplication(["nova-window-probe", *OFFSCREEN_ARGV[1:]])
    from nova.ui import platform
    from nova.ui.main_window import MainWindow
    from tests.gui.fakes import FakeBackend
    from tests.ui.snapshots import snapshot

    platform.system_prefers_reduced_motion = lambda: False  # measure the animated orb
    window = MainWindow(FakeBackend(snapshot()))
    window.resize(1440, 900)
    window.show()
    window.activateWindow()
    window.apply_status(snapshot())  # idle
    page = window.chat_page
    if mode == "conversation":
        for number in range(19):  # 19 messages and the notice
            page.input_bar.editor.setPlainText(f"Message number {number}, with a few words.")
            page.input_bar.submit()
    page.focus_input()  # the text cursor blinks while measuring

    def measure(duration: float) -> tuple[float, int]:
        loop = QEventLoop()
        QTimer.singleShot(round(duration * 1000), loop.quit)
        cpu, wall, paints = time.process_time(), time.perf_counter(), page.orb.paint_count
        loop.exec()
        elapsed = time.perf_counter() - wall
        return (time.process_time() - cpu) / elapsed * 100, page.orb.paint_count - paints

    measure(1.0)  # warm up: caches, the scroll animation, the first transition
    cpu, paints = measure(seconds)
    print(
        json.dumps(
            {
                "cpu": cpu,
                "orb_paints": paints,
                "messages": len(page.chat.messages),
                "orb_size": page.orb.width(),
                "dpr": window.devicePixelRatioF(),
            }
        )
    )
    window.close()
    app.quit()


if __name__ == "__main__":
    main()
