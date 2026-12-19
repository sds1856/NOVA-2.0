"""Native window behaviour at 100, 125, 150 and 200 % (see native_window_probe.py):
minimise (the orb pauses), restore (it resumes), maximise (fills the work area, every
page still lays out cleanly), back to the normal size, the minimum size holds, and a
position saved on a monitor that is gone comes back onto a screen.

On Windows CI this is Qt's real Windows platform; snapping and several real monitors
need a person (docs/windows-manual-checklist.md)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
IS_WINDOWS = sys.platform == "win32"


@pytest.mark.parametrize("scale", ["1", "1.25", "1.5", "2"])
def test_minimise_maximise_restore_and_minimum_size(scale: str) -> None:
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    env["QT_SCALE_FACTOR"] = scale
    if not IS_WINDOWS:
        env["QT_QPA_PLATFORM"] = "offscreen"
    result = subprocess.run(
        [sys.executable, "-m", "tests.gui.native_window_probe"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    assert result.returncode == 0, result.stderr[-2000:]
    assert lines, result.stderr[-2000:]
    report = json.loads(lines[-1])
    print(f"native window at {scale}: {report}")  # shown by -rA in the CI log
    assert report["platform"] == ("windows" if IS_WINDOWS else "offscreen")
    assert report["dpr"] == pytest.approx(float(scale), abs=0.01)
    for step in (
        "shown",
        "orb_animating",
        "minimized",
        "orb_paused_when_minimized",
        "restored",
        "orb_resumed",
        "maximized",
        "maximized_fills_work_area",
        "normal_size_back",
        "min_size_held",
        "off_screen_restored_onto_a_screen",
        "closed_cleanly",
    ):
        assert report[step] is True, (step, report)
    if report["work_area_supported"]:
        assert report["maximized_problems"] == []
    else:  # a work area below 640 x 480: reported, not a supported configuration
        print(f"unsupported work area {report['available']}: {report['maximized_problems']}")
    if IS_WINDOWS:
        assert report["dark_title_bar"] is True
