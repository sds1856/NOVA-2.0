"""The ``--gui`` launcher in real subprocesses, without needing a working Qt.

* ``nova``, ``--diagnose`` and ``--version`` never load Qt (``--gui`` imports it lazily).
* Without a display (Linux), ``nova --gui`` reports it and exits with code 3, after a
  clean kernel shutdown, instead of letting Qt abort the process.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _env(home: Path, *, drop: tuple[str, ...] = ()) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOVA_") and k not in drop}
    env["NOVA_HOME"] = str(home)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _python(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("argv", [[], ["--diagnose"]])
def test_non_gui_modes_never_load_qt(tmp_path: Path, argv: list[str]) -> None:
    script = (
        "import sys\n"
        "from nova.app import main\n"
        f"code = main({argv!r})\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] in ('PySide6', 'shiboken6'))\n"
        "print('QT-MODULES:', loaded)\n"
        "print('UI-MODULES:', sorted(m for m in sys.modules if m.startswith('nova.ui')))\n"
    )
    result = _python(["-c", script], _env(tmp_path / "home"))
    assert "QT-MODULES: []" in result.stdout, result.stdout + result.stderr
    assert "UI-MODULES: ['nova.ui', 'nova.ui.contracts']" in result.stdout, result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="Windows always has a display")
def test_no_display_is_exit_code_3(tmp_path: Path) -> None:
    env = _env(tmp_path / "home", drop=("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"))
    result = _python(["-m", "nova", "--gui"], env)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "the window could not be shown: no display found" in result.stderr
    assert "stopped cleanly" in result.stdout
    log = (tmp_path / "home" / "logs" / "nova.log").read_text(encoding="utf-8")
    assert "The desktop UI could not start" in log
