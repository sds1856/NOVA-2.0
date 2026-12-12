"""``nova --gui`` as a real process: the window opens and closes cleanly on a stop
signal, and a missing Qt is exit code 3.

On Windows CI this uses Qt's real Windows platform (a native window with the dark title
bar); on Linux, the offscreen platform. The stop signal is Ctrl+Break on Windows (NOVA
in its own process group) and SIGINT on Linux, as in the ``--run`` tests.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from nova.ui.application import WINDOW_SHOWN_MESSAGE
from tests.integration.test_run_mode import IS_WINDOWS, READY_TIMEOUT_S, REPO, NovaProcess

PLATFORM = "windows" if IS_WINDOWS else "offscreen"


def wait_for_log(nova: NovaProcess, text: str) -> str:
    deadline = time.monotonic() + READY_TIMEOUT_S
    while time.monotonic() < deadline:
        if nova.proc.poll() is not None:
            break
        try:
            log = nova.log()
        except OSError:
            log = ""
        if text in log:
            return log
        time.sleep(0.05)
    nova.proc.kill()
    pytest.fail(f"{text!r} never appeared:\n{nova.diagnostics()}")


def test_nova_gui_opens_a_window_and_stops_cleanly_on_a_stop_signal(
    tmp_path: Path, record_property: Callable[[str, object], None]
) -> None:
    nova = NovaProcess(
        ["-m", "nova", "--gui"],
        tmp_path / "home",
        {"QT_QPA_PLATFORM": PLATFORM},
        shutdown_timeout_s=None,  # NOVA's production deadline
    )
    log = wait_for_log(nova, WINDOW_SHOWN_MESSAGE)
    shown = next(line for line in log.splitlines() if WINDOW_SHOWN_MESSAGE in line)
    record_property("window", shown)
    time.sleep(0.5)

    code, elapsed = nova.wait_exit(nova.interrupt())

    details = nova.diagnostics()
    assert code == 0, details
    assert elapsed < nova.exit_bound_s, details
    assert "stopped cleanly" in nova.output, details
    log = nova.log()
    assert f"platform {PLATFORM}" in shown, details
    assert "Closing the window: NOVA is shutting down" in log, details
    assert "FORCED EXIT" not in log, details
    if IS_WINDOWS:
        # Windows 10 20H1+ / 11 and Windows Server 2022+ (CI) accept the dark title bar.
        assert "dark title bar on" in shown, details


def test_missing_qt_libraries_are_exit_code_3(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "sys.modules['nova.ui.application'] = None  # import now fails, as without Qt\n"
        "from nova.app import main\n"
        "sys.exit(main(['--gui']))\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("NOVA_")}
    env["NOVA_HOME"] = str(tmp_path / "home")
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, "-c", script],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "the Qt libraries could not be loaded" in result.stderr
    assert "stopped cleanly" in result.stdout  # the kernel still shut down properly
