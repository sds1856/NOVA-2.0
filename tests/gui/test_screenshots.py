"""The reference-screenshot script runs and produces every picture (M4.9). Windows CI
also runs it on the real Windows platform and uploads the pictures."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtGui import QImage

REPO = Path(__file__).resolve().parents[2]
EXPECTED = {
    "chat-empty",
    "chat-messages",
    "memory",
    "skills",
    "settings",
    "settings-full",
    "window-1920x1080",
    "window-1366x768",
    "window-960x600",
    "orb-booting",
    "orb-idle",
    "orb-degraded",
    "orb-error",
    "orb-shutting-down",
}


def test_every_reference_screenshot_is_produced(tmp_path: Path) -> None:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_SCALE_FACTOR": "1"}
    result = subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-m", "tests.gui.screenshots", str(tmp_path)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert {name.removesuffix("-100pct.png") for name in report["files"]} == EXPECTED
    for name in report["files"]:
        image = QImage(str(tmp_path / name))
        assert not image.isNull(), name
        assert image.width() > 300, name
        corner = image.pixelColor(2, 2)
        assert corner.lightness() < 40, name  # the dark theme, not a blank white grab
