"""The README shows exactly one, current status line, and every local link or repository
path in the README and docs exists."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"


def test_readme_has_a_single_current_status() -> None:
    text = README.read_text(encoding="utf-8")
    status_lines = [line for line in text.splitlines() if "**Status:**" in line]
    assert status_lines == [
        "> **Status:** Phase 01 - Foundation, milestone **M7 (chat integration)**."
    ]
    assert "M3 (kernel)" not in text
    assert "M4 (desktop shell)" not in text
    assert "M5 (AI layer)" not in text
    assert "M6 (cloud AI adapters)" not in text


# Files the approved M8 plan names before they exist. Only that plan may cite them, and
# each entry must be removed once the file is created (test below), so the list shrinks.
PLANNED_IN_M8_PLAN = {
    "tests/unit/test_audit.py",
    "tests/integration/test_workers_network.py",
    "tests/fixtures/bench/short_en.txt",
}
M8_PLAN = REPO / "docs" / "roadmap" / "M8-IMPLEMENTATION-PLAN.md"


def test_planned_paths_are_removed_once_they_exist() -> None:
    assert sorted(p for p in PLANNED_IN_M8_PLAN if (REPO / p).exists()) == []


def documents() -> list[Path]:
    return [README, *sorted((REPO / "docs").rglob("*.md"))]


@pytest.mark.parametrize("document", documents(), ids=lambda p: p.name)
def test_local_links_and_repository_paths_exist(document: Path) -> None:
    text = document.read_text(encoding="utf-8")
    missing: list[str] = []
    for target in re.findall(r"\]\(([^)#\s]+)", text):
        external = target.startswith(("http://", "https://", "mailto:"))
        if not external and not (document.parent / target).exists():
            missing.append(target)
    for path in re.findall(r"`((?:src|tests|docs|config)/[\w./-]+)`", text):
        planned = document == M8_PLAN and path in PLANNED_IN_M8_PLAN
        if not (REPO / path).exists() and not planned:
            missing.append(path)
    assert missing == []
