"""Responsive layout at the five M4.9 window sizes and four display scales: no text cut
off, nothing outside its parent, no overlapping neighbours, on every page and in every
layout state (see layout_probe.py). Each scale runs in its own process, because Qt fixes
the scale when the application starts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from nova.ui import platform, resources, theme
from nova.ui.main_window import MainWindow
from tests.gui.fakes import FakeBackend
from tests.gui.layout_probe import PAGES, SIZES, SMALL_WORK_AREAS, problems
from tests.ui.test_status_panel_model import running

REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("scale", ["1", "1.25", "1.5", "2"])
def test_every_size_page_and_state_lays_out_cleanly(scale: str) -> None:
    env = {**os.environ, "QT_SCALE_FACTOR": scale, "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run(
        [sys.executable, "-m", "tests.gui.layout_probe"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    assert result.returncode == 0, result.stderr[-2000:]
    assert lines, result.stderr[-2000:]
    report = json.loads(lines[-1])
    assert report["scale"] == scale
    # 2 passes (empty, conversation) x 5 sizes x 4 pages + the status toggled where
    # the layout has a status button (1366, 1280: hidden panel; 960: open drawer).
    assert report["checked"] == (
        2 * len(SIZES) * len(PAGES) + 2 * 3 * len(PAGES) + len(SMALL_WORK_AREAS) * len(PAGES)
    )
    assert report["problems"] == []


# ---------------------------------------------------------------- the checker itself


@pytest.fixture
def window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MainWindow]:
    resources.load_fonts()
    theme.apply_theme(qapp)
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)
    win = MainWindow(FakeBackend(running()))
    win.resize(1440, 900)
    win.show()
    win.apply_status(running())
    QApplication.processEvents()
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


def test_the_checker_finds_nothing_in_a_clean_window(window: MainWindow) -> None:
    assert problems(window, "clean") == []


def test_the_checker_finds_cut_off_text(window: MainWindow) -> None:
    window.header.title.setFixedWidth(20)
    found = problems(window, "cut")
    assert any("Page title" in p and "cut off" in p for p in found)


def test_the_checker_finds_a_wrapped_label_that_is_too_short(window: MainWindow) -> None:
    window.show_page("settings")
    window.settings_page.motion_row.summary.setFixedHeight(4)
    assert any("needs" in p for p in problems(window, "short"))


def test_the_checker_finds_a_widget_outside_its_parent(window: MainWindow) -> None:
    stray = QLabel("stray", window.sidebar)
    stray.setGeometry(500, 10, 80, 20)
    stray.show()
    assert any("outside" in p for p in problems(window, "outside"))


def test_the_checker_finds_overlapping_neighbours(window: MainWindow) -> None:
    window.show_page("memory")
    QApplication.processEvents()
    header = window.header
    layout = header.layout()
    assert layout is not None
    layout.setEnabled(False)  # stop the layout so a neighbour can be moved onto another
    header.status_toggle.show()
    header.status_toggle.setGeometry(header.title.geometry())
    assert any("overlaps" in p for p in problems(window, "overlap"))
