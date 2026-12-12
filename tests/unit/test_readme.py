"""The README shows exactly one, current status line."""

from __future__ import annotations

from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"


def test_readme_has_a_single_current_status() -> None:
    text = README.read_text(encoding="utf-8")
    status_lines = [line for line in text.splitlines() if "**Status:**" in line]
    assert status_lines == ["> **Status:** Phase 01 - Foundation, milestone **M3 (kernel)**."]
    assert "M2 (core services)" not in text
