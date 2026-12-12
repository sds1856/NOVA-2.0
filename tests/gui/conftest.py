"""Desktop UI tests (Qt). In-process tests use Qt's offscreen platform; the launch tests
start the real ``nova --gui`` (on Windows: the real Windows platform).

* Qt is probed once, in a subprocess: on a machine without Qt's system libraries or a
  usable platform plugin, Qt can abort the whole process, which must not take pytest
  with it.
* Without Qt, these tests are skipped (``test_qt_available`` reports why) unless
  ``NOVA_REQUIRE_GUI=1``, which Windows CI sets: then a missing Qt, or ANY skipped test
  in this folder, is a failure. Windows GUI coverage can never silently disappear.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

REQUIRE_GUI = os.environ.get("NOVA_REQUIRE_GUI") == "1"
OFFSCREEN_ARGV = ["nova-tests", "-platform", "offscreen"]
_PROBE = (
    "from PySide6.QtWidgets import QApplication\n"
    f"app = QApplication({OFFSCREEN_ARGV!r})\n"
    "print(app.platformName())\n"
)


def _probe_qt() -> str | None:
    """None if Qt works here, else the reason it does not."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
            [sys.executable, "-c", _PROBE],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"Qt probe could not run: {exc}"
    if result.returncode != 0 or "offscreen" not in result.stdout:
        lines = (result.stderr or result.stdout).strip().splitlines()
        return f"Qt is not usable here (exit {result.returncode}): {lines[-1] if lines else ''}"
    return None


QT_PROBLEM = _probe_qt()

if QT_PROBLEM is not None and not REQUIRE_GUI:
    # The modules import Qt at import time; test_qt_available reports the skip.
    collect_ignore = [
        p.name for p in Path(__file__).parent.glob("test_*.py") if p.name != "test_qt_available.py"
    ]


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if REQUIRE_GUI and report.skipped:
        report.outcome = "failed"
        report.longrepr = f"GUI test skipped although NOVA_REQUIRE_GUI=1: {report.longrepr}"
    return report


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    from PySide6.QtWidgets import QApplication

    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication(OFFSCREEN_ARGV)
