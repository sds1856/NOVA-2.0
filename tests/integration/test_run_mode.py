"""``nova --run`` in real subprocesses: bounded exit, signals, no data loss.

These run on Linux (SIGINT / SIGTERM) and on Windows CI (Ctrl+Break, delivered as
SIGBREAK to a process started in its own process group). Each scenario checks:

* the exit code and that the process exits within the shutdown deadline plus a margin;
* data a module wrote at start AND at stop is in the database, which passes an
  integrity check;
* the log has the shutdown summary; "FORCED EXIT" appears only in the stuck-thread case;
* an atexit marker proves ``os._exit`` was used only in the stuck-thread case.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from nova.app import READY_LINE

REPO = Path(__file__).resolve().parents[2]
SHUTDOWN_TIMEOUT_S = 3.0
STOP_TIMEOUT_S = 0.5
# Process exit must follow within the shutdown deadline plus loop close (1 s) and slack
# for a slow CI machine.
EXIT_BOUND_S = SHUTDOWN_TIMEOUT_S + 6.0
READY_TIMEOUT_S = 60.0
IS_WINDOWS = sys.platform == "win32"
STOP_SIGNAL_NAME = "SIGBREAK" if IS_WINDOWS else "SIGINT"


class NovaProcess:
    def __init__(
        self, args: list[str], home: Path, extra_env: dict[str, str] | None = None
    ) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOVA_")}
        env.update(
            {
                "NOVA_HOME": str(home),
                "NOVA_KERNEL__SHUTDOWN_TIMEOUT_S": str(SHUTDOWN_TIMEOUT_S),
                "NOVA_KERNEL__STOP_TIMEOUT_S": str(STOP_TIMEOUT_S),
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        env.update(extra_env or {})
        flags = 0
        if sys.platform == "win32":  # Ctrl+Break must reach only this process group
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
        self.home = home
        self.proc = subprocess.Popen(  # noqa: S603 - fixed arguments, our own interpreter
            [sys.executable, *args],
            cwd=REPO,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        self.lines: list[str] = []
        self._ready = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.append(line.rstrip("\n"))
            if READY_LINE in line:
                self._ready.set()

    @property
    def output(self) -> str:
        return "\n".join(self.lines)

    def wait_ready(self) -> None:
        if not self._ready.wait(READY_TIMEOUT_S):
            self.proc.kill()
            pytest.fail(f"NOVA did not become ready:\n{self.output}")

    def interrupt(self, sig: int | None = None) -> float:
        """Send the stop signal; returns the time it was sent."""
        sent = time.monotonic()
        if sys.platform == "win32":
            self.proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            self.proc.send_signal(signal.SIGINT if sig is None else sig)
        return sent

    def wait_exit(self, sent: float) -> tuple[int, float]:
        try:
            code = self.proc.wait(timeout=EXIT_BOUND_S + 30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            pytest.fail(f"NOVA did not exit:\n{self.output}")
        self._reader.join(5)
        return code, time.monotonic() - sent

    def log(self) -> str:
        return (self.home / "logs" / "nova.log").read_text(encoding="utf-8")

    def settings(self) -> dict[str, object]:
        db = self.home / "data" / "nova.db"
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        finally:
            conn.close()
        return {str(k): json.loads(v) for k, v in rows}


def run_scenario(tmp_path: Path, scenario: str) -> tuple[NovaProcess, int, float, Path]:
    marker = tmp_path / "atexit-marker.txt"
    nova = NovaProcess(
        ["-m", "tests.fixtures.run_harness", scenario, str(marker)], tmp_path / "home"
    )
    nova.wait_ready()
    time.sleep(0.3)  # let modules settle (e.g. the stuck thread starts blocking)
    code, elapsed = nova.wait_exit(nova.interrupt())
    return nova, code, elapsed, marker


def assert_recorder_data_saved(nova: NovaProcess) -> None:
    data = nova.settings()
    assert data["module:recorder:started"] is True
    assert data["module:recorder:stopped"] is True  # written during shutdown
    assert data["module:recorder:runs"] == 1


def test_real_nova_run_stops_cleanly(tmp_path: Path) -> None:
    nova = NovaProcess(["-m", "nova", "--run"], tmp_path / "home")
    nova.wait_ready()
    code, elapsed = nova.wait_exit(nova.interrupt())
    assert code == 0, nova.output
    assert elapsed < EXIT_BOUND_S
    assert "NOVA 2.0 stopped cleanly." in nova.output
    log = nova.log()
    assert f"Shutdown (signal {STOP_SIGNAL_NAME}) clean" in log
    assert "FORCED EXIT" not in log
    assert nova.settings() == {}  # nothing written without modules


@pytest.mark.skipif(IS_WINDOWS, reason="SIGTERM cannot be sent to a process on Windows")
def test_sigterm_stops_cleanly(tmp_path: Path) -> None:
    nova = NovaProcess(["-m", "nova", "--run"], tmp_path / "home")
    nova.wait_ready()
    code, _ = nova.wait_exit(nova.interrupt(signal.SIGTERM))
    assert code == 0, nova.output
    assert "Shutdown (signal SIGTERM) clean" in nova.log()


def test_clean_scenario_keeps_all_data(tmp_path: Path) -> None:
    nova, code, elapsed, marker = run_scenario(tmp_path, "clean")
    assert code == 0, nova.output
    assert elapsed < EXIT_BOUND_S
    assert marker.exists()  # normal interpreter exit
    assert_recorder_data_saved(nova)
    assert "FORCED EXIT" not in nova.log()


def test_hanging_stop_is_bounded(tmp_path: Path) -> None:
    nova, code, elapsed, marker = run_scenario(tmp_path, "hanging_stop")
    assert code == 1, nova.output
    assert elapsed < EXIT_BOUND_S
    assert marker.exists()
    assert_recorder_data_saved(nova)
    log = nova.log()
    assert f"hanging_stop: stop() did not finish within {STOP_TIMEOUT_S:g}s" in log
    assert "FORCED EXIT" not in log
    assert "stopped with problems" in nova.output


def test_refusing_task_is_reported_without_forced_exit(tmp_path: Path) -> None:
    nova, code, elapsed, marker = run_scenario(tmp_path, "refusing_task")
    assert code == 1, nova.output
    assert elapsed < EXIT_BOUND_S
    assert marker.exists()  # a stuck *task* never needs os._exit
    assert_recorder_data_saved(nova)
    log = nova.log()
    assert "task refused to stop: nova.refusing_task.stubborn" in log
    assert "FORCED EXIT" not in log


def test_stuck_thread_forces_a_bounded_exit_without_data_loss(tmp_path: Path) -> None:
    nova, code, elapsed, marker = run_scenario(tmp_path, "stuck_thread")
    assert code == 1, nova.output
    assert elapsed < EXIT_BOUND_S
    assert elapsed >= SHUTDOWN_TIMEOUT_S - 0.5  # it waited for the deadline first
    assert not marker.exists()  # os._exit skipped atexit: forced exit really happened
    assert_recorder_data_saved(nova)
    assert nova.settings()["module:stuck_thread:before_stuck"] is True
    log = nova.log()
    assert "worker thread still running: thread nova-worker" in log
    assert "FORCED EXIT: 1 worker thread(s) still running" in log
    assert "FORCED EXIT: storage closed; exiting with code 1" in log  # log was flushed
    assert "forced exit - a worker thread did not stop" in nova.output


# --- repeated stop signals --------------------------------------------------------------
# Exit-code contract (app.run_headless, README, ADR-0004): only a second Ctrl+C (SIGINT)
# interrupts a running shutdown, with exit code 130; repeated SIGTERM / Ctrl+Break are
# ignored and the shutdown finishes within its deadline as usual.

LONG_STOP_ENV = {
    # The hanging stop() would hold the shutdown for 30 s: only an interrupt ends it early.
    "NOVA_KERNEL__SHUTDOWN_TIMEOUT_S": "60",
    "NOVA_KERNEL__STOP_TIMEOUT_S": "30",
}


def start_hanging_stop(tmp_path: Path, extra_env: dict[str, str]) -> tuple[NovaProcess, Path]:
    marker = tmp_path / "atexit-marker.txt"
    nova = NovaProcess(
        ["-m", "tests.fixtures.run_harness", "hanging_stop", str(marker)],
        tmp_path / "home",
        extra_env,
    )
    nova.wait_ready()
    time.sleep(0.3)
    return nova, marker


def wait_for_log(nova: NovaProcess, text: str, timeout: float = 20.0) -> None:
    log = nova.home / "logs" / "nova.log"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if log.exists() and text in log.read_text(encoding="utf-8"):
            return
        time.sleep(0.05)
    pytest.fail(f"log never showed {text!r}:\n{nova.output}")


@pytest.mark.skipif(IS_WINDOWS, reason="a console Ctrl+C cannot be sent to one process on CI")
def test_second_ctrl_c_interrupts_shutdown_with_exit_130(tmp_path: Path) -> None:
    nova, marker = start_hanging_stop(tmp_path, LONG_STOP_ENV)
    nova.interrupt(signal.SIGINT)
    wait_for_log(nova, "Shutdown requested")  # first Ctrl+C: graceful shutdown under way
    time.sleep(0.3)  # now stuck in the hanging stop() (up to 30 s)
    code, elapsed = nova.wait_exit(nova.interrupt(signal.SIGINT))
    assert code == 130, nova.output
    assert elapsed < 5.0  # did not wait for the 30 s stop timeout
    assert "NOVA 2.0 interrupted." in nova.output
    assert "stopped cleanly" not in nova.output
    assert marker.exists()  # normal interpreter exit, no os._exit
    assert "Interrupted again during shutdown" in nova.log()  # log flushed and closed
    assert "FORCED EXIT" not in nova.log()
    data = nova.settings()  # database intact (integrity check) and data kept
    assert data["module:recorder:started"] is True
    assert data["module:recorder:runs"] == 1


def test_repeated_break_or_sigterm_is_ignored_and_shutdown_stays_bounded(
    tmp_path: Path,
) -> None:
    env = {"NOVA_KERNEL__SHUTDOWN_TIMEOUT_S": "60", "NOVA_KERNEL__STOP_TIMEOUT_S": "2"}
    nova, marker = start_hanging_stop(tmp_path, env)
    repeat = None if IS_WINDOWS else signal.SIGTERM  # Windows: Ctrl+Break twice
    sent = nova.interrupt(repeat)
    wait_for_log(nova, "Shutdown requested")
    nova.interrupt(repeat)
    code, elapsed = nova.wait_exit(sent)
    assert code == 1, nova.output  # the hanging stop() timed out: "problems", not 130
    assert elapsed >= 1.5  # the second signal did not cut the shutdown short
    assert elapsed < 2.0 + 6.0
    assert marker.exists()
    assert "interrupted" not in nova.output
    assert "stop() did not finish within 2s" in nova.log()
    assert_recorder_data_saved(nova)
