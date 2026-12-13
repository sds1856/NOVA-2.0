"""Measures the CPU cost of the idle orb (run in its own process by test_orb.py).

Prints one JSON line: CPU percent while the idle orb animates, CPU percent with reduced
motion (no animation), paints in each period and the device pixel ratio. The scale is
set by the caller through QT_SCALE_FACTOR (100 % and 200 % are measured).
"""

from __future__ import annotations

import json
import sys
import time

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication


def main() -> None:
    app = QApplication(["nova-orb-probe", "-platform", "offscreen"])
    from nova.ui.viewmodels.core_state import CoreState
    from nova.ui.widgets.orb import OrbWidget

    orb = OrbWidget()
    orb.resize(340, 340)  # the orb's maximum size on the chat page
    orb.show()
    orb.set_core_state(CoreState.IDLE)

    def measure(seconds: float) -> tuple[float, int]:
        loop = QEventLoop()
        QTimer.singleShot(round(seconds * 1000), loop.quit)
        cpu, wall, paints = time.process_time(), time.perf_counter(), orb.paint_count
        loop.exec()
        elapsed = time.perf_counter() - wall
        return (time.process_time() - cpu) / elapsed * 100, orb.paint_count - paints

    measure(1.0)  # warm up: caches, first transition
    animating, animating_paints = measure(float(sys.argv[1]) if len(sys.argv) > 1 else 4.0)
    orb.set_reduced_motion(True)
    measure(0.3)
    still, still_paints = measure(2.0)
    print(
        json.dumps(
            {
                "animating_cpu": animating,
                "animating_paints": animating_paints,
                "still_cpu": still,
                "still_paints": still_paints,
                "dpr": orb.devicePixelRatioF(),
                "interval_ms": orb.machine.frame_interval_ms,
            }
        )
    )
    app.quit()


if __name__ == "__main__":
    main()
