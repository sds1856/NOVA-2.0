"""The CPU report script (``tests.gui.cpu_report``) runs every probe at a fractional
scale and writes a complete report. A short run: this checks the script, not the CPU
target (the gating CPU tests are in test_orb.py and test_chat_cpu.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.gui.cpu_report import PROBES, REPO, SCALES


def test_the_report_measures_every_probe_at_a_fractional_scale(tmp_path: Path) -> None:
    out = tmp_path / "cpu.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NOVA_", "QT_"))}
    result = subprocess.run(  # noqa: S603 - our own interpreter and script
        [
            sys.executable, "-m", "tests.gui.cpu_report",
            "--scales", "1.25", "--runs", "1", "--seconds", "0.5",
            "--json", str(out), "--observational",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["observational"] is True
    assert [r["probe"] for r in report["results"]] == [name for name, *_ in PROBES]
    for row in report["results"]:
        assert row["scale"] == "1.25"
        assert row["device_pixel_ratio"] == [1.25]  # the scale really applied
        assert len(row["samples_percent"]) == 1
        assert row["median_percent"] >= 0
    assert "125%" in result.stdout


def test_the_supported_scales_are_the_approved_ones() -> None:
    assert SCALES == ("1", "1.25", "1.5", "2")
