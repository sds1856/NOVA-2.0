"""The M4-M7 verification probe, every phase, as the verification script runs it: NOVA
started, stopped (once abruptly) and started again on one isolated home, plus the
privacy, no-key and scale phases. Each phase is its own process.

On Windows CI the window is a real one (Qt's Windows platform); on Linux, offscreen.
The probe blocks and records any non-loopback connection itself; see m7_probe.py."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.test_run_mode import IS_WINDOWS, REPO

PLATFORM = "windows" if IS_WINDOWS else "offscreen"
PHASE_TIMEOUT_S = 180


def run_phase(phase: str, home: Path, state: Path, scale: str = "1") -> str:
    env = dict(os.environ, QT_QPA_PLATFORM=PLATFORM, QT_SCALE_FACTOR=scale)
    env["NOVA_VERIFY_CANARY"] = "nova-verify-canary-" + os.urandom(12).hex()
    command = [sys.executable, "-m", "tests.gui.m7_probe", phase]
    proc = subprocess.run(  # noqa: S603 - our own interpreter and module
        [*command, "--home", str(home), "--state", str(state)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=PHASE_TIMEOUT_S,
        check=False,
    )
    out = proc.stdout + proc.stderr
    assert env["NOVA_VERIFY_CANARY"] not in out  # the probe never prints the fake key
    print(out)  # shown with -rA in the CI log
    sigkill: int | None = getattr(signal, "SIGKILL", None)  # not on Windows
    ended = phase == "crash" and sigkill is not None and proc.returncode == -sigkill
    assert proc.returncode == 0 or ended, out
    assert "RESULT: PASS" in out, out
    assert "CHECK" in out, out
    assert " FAIL |" not in out, out
    return out


def test_chat_restart_crash_and_delete_all_on_one_home(tmp_path: Path) -> None:
    home, state = tmp_path / "home", tmp_path / "state"
    for phase in ("chat", "crash", "reopen", "final"):
        run_phase(phase, home, state)


@pytest.mark.parametrize("phase", ["privacy", "nokey"])
def test_nothing_is_sent_without_explicit_configuration(tmp_path: Path, phase: str) -> None:
    run_phase(phase, tmp_path / "home", tmp_path / "state")


@pytest.mark.parametrize("scale", ["1", "2"])
def test_streaming_and_layout_at_scale(tmp_path: Path, scale: str) -> None:
    run_phase("scale", tmp_path / "home", tmp_path / "state", scale)
