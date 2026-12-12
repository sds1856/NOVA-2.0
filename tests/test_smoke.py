"""M1 startup smoke tests: the package installs, imports and starts cleanly."""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

import nova
from nova import app


def test_version_is_resolved_from_installed_metadata() -> None:
    assert nova.__version__ == "0.1.0.dev0"


def test_main_starts_and_exits_cleanly(capsys: pytest.CaptureFixture[str]) -> None:
    assert app.main([]) == 0
    out = capsys.readouterr().out
    assert "NOVA 2.0" in out
    assert nova.__version__ in out


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        app.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"NOVA 2.0 {nova.__version__}"


def test_python_dash_m_entry_point() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "nova"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "NOVA 2.0" in result.stdout


@pytest.mark.parametrize(
    "package",
    ["nova.core", "nova.ai", "nova.ai.providers", "nova.modules", "nova.modules.chat", "nova.ui"],
)
def test_skeleton_packages_import(package: str) -> None:
    module = importlib.import_module(package)
    assert module.__doc__


def test_pyside6_is_installed() -> None:
    """The UI toolkit is installed and loadable (QtCore needs no display)."""
    from PySide6 import QtCore

    assert QtCore.qVersion().startswith("6.")


def test_core_does_not_import_ai_or_ui() -> None:
    """Architecture guard: importing the core must not pull in the AI layer or the UI."""
    code = (
        "import sys, nova.core; "
        "bad = [m for m in sys.modules if m.startswith(('nova.ai', 'nova.ui', 'PySide6'))]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    result = subprocess.run(  # noqa: S603 - fixed argv built from constants, no shell
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
