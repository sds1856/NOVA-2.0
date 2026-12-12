"""``nova --run`` in real subprocesses: bounded exit, signals, no data loss.

These run on Linux (SIGINT / SIGTERM) and on Windows CI (Ctrl+Break, delivered as
SIGBREAK to a process started in its own process group). Each scenario checks:

* the exit code and that the process exits within the shutdown deadline plus a margin;
* data a module wrote at start AND at stop is in the database, which passes an
  integrity check;
* the log has the shutdown summary; "FORCED EXIT" appears only when a worker thread is
  stuck;
* an atexit marker proves ``os._exit`` was used only when a worker thread is stuck.

The second-Ctrl+C tests (exit code 130) send a real Ctrl+C on both platforms: SIGINT on
Linux, a console CTRL_C_EVENT on Windows (NOVA runs in its own hidden console).
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest

from nova.app import READY_LINE
from nova.core.config import KernelSettings

REPO = Path(__file__).resolve().parents[2]
# Two separate clocks:
# * NOVA's INTERNAL shutdown deadline (`[kernel] shutdown_timeout_s`). Scenarios that must
#   reach the deadline (hanging stop, refusing task, stuck thread) shorten it to
#   SHUTDOWN_TIMEOUT_S so they run quickly. Scenarios that test a clean shutdown keep
#   NOVA's production default (they pass shutdown_timeout_s=None): they test cleanliness
#   and data retention, not how NOVA behaves when a 3 s deadline meets a slow CI machine.
# * The test harness's EXTERNAL bound: NOVA's deadline + SCHEDULING_MARGIN_S (loop close,
#   interpreter exit, a slow CI machine). Past that the test fails; 30 s later still, the
#   process is killed so the test run itself can never hang.
SHUTDOWN_TIMEOUT_S = 3.0
PRODUCTION_SHUTDOWN_TIMEOUT_S = KernelSettings().shutdown_timeout_s
STOP_TIMEOUT_S = 0.5
SCHEDULING_MARGIN_S = 6.0
EXIT_BOUND_S = SHUTDOWN_TIMEOUT_S + SCHEDULING_MARGIN_S
KILL_AFTER_S = 30.0
# A clean shutdown normally takes milliseconds. Slower is not a failure (CI machines
# stall), but it is reported as a warning with NOVA's log so a real problem is visible.
SLOW_CLEAN_SHUTDOWN_S = 1.0
READY_TIMEOUT_S = 60.0
IS_WINDOWS = sys.platform == "win32"
STOP_SIGNAL_NAME = "SIGBREAK" if IS_WINDOWS else "SIGINT"


# Sends CTRL_C_EVENT to every process attached to the console of process <pid> (NOVA and
# its venv launcher, which ignores it) while ignoring it itself.
WINDOWS_CTRL_C_HELPER = """
import ctypes, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.FreeConsole()
if not k.AttachConsole(int(sys.argv[1])):
    sys.exit(f"AttachConsole failed: {ctypes.get_last_error()}")
k.SetConsoleCtrlHandler(None, True)
if not k.GenerateConsoleCtrlEvent(0, 0):
    sys.exit(f"GenerateConsoleCtrlEvent failed: {ctypes.get_last_error()}")
"""


class NovaProcess:
    def __init__(
        self,
        args: list[str],
        home: Path,
        extra_env: dict[str, str] | None = None,
        *,
        own_console: bool = False,
        shutdown_timeout_s: float | None = SHUTDOWN_TIMEOUT_S,
    ) -> None:
        """``own_console``: on Windows, run in a new (hidden) console so a real Ctrl+C can
        be sent to it alone (see ``ctrl_c``). Otherwise, on Windows, NOVA gets its own
        process group, which receives Ctrl+Break but ignores Ctrl+C.

        ``shutdown_timeout_s``: NOVA's internal deadline; None keeps the production
        default. The harness's external bound is derived from it (``exit_bound_s``)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("NOVA_")}
        env.update(
            {
                "NOVA_HOME": str(home),
                "NOVA_KERNEL__STOP_TIMEOUT_S": str(STOP_TIMEOUT_S),
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        if shutdown_timeout_s is not None:
            env["NOVA_KERNEL__SHUTDOWN_TIMEOUT_S"] = str(shutdown_timeout_s)
        env.update(extra_env or {})
        deadline = (
            PRODUCTION_SHUTDOWN_TIMEOUT_S if shutdown_timeout_s is None else shutdown_timeout_s
        )
        self.exit_bound_s = deadline + SCHEDULING_MARGIN_S
        flags = 0
        startupinfo = None
        if sys.platform == "win32":
            if own_console:  # Ctrl+C must reach only this console
                flags = subprocess.CREATE_NEW_CONSOLE
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 0  # SW_HIDE
            else:  # Ctrl+Break must reach only this process group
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
            startupinfo=startupinfo,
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

    def ctrl_c(self) -> float:
        """Send a real Ctrl+C; returns the time it was sent.

        Linux: SIGINT. Windows: a helper process attaches to NOVA's own console and
        generates CTRL_C_EVENT there, exactly what pressing Ctrl+C in that console does
        (NOVA must have been started with ``own_console=True``).
        """
        sent = time.monotonic()
        if sys.platform == "win32":
            subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
                [sys.executable, "-c", WINDOWS_CTRL_C_HELPER, str(self.proc.pid)],
                check=True,
                timeout=30,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            self.proc.send_signal(signal.SIGINT)
        return sent

    def wait_exit(self, sent: float) -> tuple[int, float]:
        try:
            code = self.proc.wait(timeout=self.exit_bound_s + KILL_AFTER_S)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            pytest.fail(f"NOVA did not exit:\n{self.output}")
        self._reader.join(5)
        return code, time.monotonic() - sent

    def log(self) -> str:
        return (self.home / "logs" / "nova.log").read_text(encoding="utf-8")

    def diagnostics(self) -> str:
        """Console output and NOVA's log, for assertion messages (CI also uploads logs)."""
        try:
            log = self.log()
        except OSError as exc:
            log = f"(no log: {exc})"
        return f"--- console ---\n{self.output}\n--- {self.home / 'logs' / 'nova.log'} ---\n{log}"

    def settings(self) -> dict[str, object]:
        db = self.home / "data" / "nova.db"
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        finally:
            conn.close()
        return {str(k): json.loads(v) for k, v in rows}


def run_scenario(
    tmp_path: Path, scenario: str, shutdown_timeout_s: float | None = SHUTDOWN_TIMEOUT_S
) -> tuple[NovaProcess, int, float, Path]:
    marker = tmp_path / "atexit-marker.txt"
    nova = NovaProcess(
        ["-m", "tests.fixtures.run_harness", scenario, str(marker)],
        tmp_path / "home",
        shutdown_timeout_s=shutdown_timeout_s,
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


def clean_shutdown_seconds(log: str) -> float:
    match = re.search(r"Shutdown \(signal \w+\) clean in ([0-9.]+)s", log)
    assert match is not None, "no clean shutdown summary in the log"
    return float(match.group(1))


def test_clean_scenario_keeps_all_data(tmp_path: Path) -> None:
    # Production shutdown deadline (not the shortened 3 s): see the note at the top.
    nova, code, elapsed, marker = run_scenario(tmp_path, "clean", shutdown_timeout_s=None)
    details = nova.diagnostics()
    assert code == 0, details
    assert "NOVA 2.0 stopped cleanly." in nova.output, details
    assert elapsed < nova.exit_bound_s, details
    assert marker.exists(), details  # normal interpreter exit
    log = nova.log()
    assert f"Shutdown (signal {STOP_SIGNAL_NAME}) clean" in log, details
    assert "FORCED EXIT" not in log, details
    assert_recorder_data_saved(nova)  # database integrity_check == ok, data kept
    took = clean_shutdown_seconds(log)
    if took > SLOW_CLEAN_SHUTDOWN_S:
        warnings.warn(
            f"clean shutdown took {took:.2f}s (normally milliseconds); NOVA log:\n{details}",
            stacklevel=1,
        )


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
# After the second Ctrl+C: loop close (<= 2 s) + exit watchdog (5 s) is the hard bound.
INTERRUPT_EXIT_BOUND_S = 2.0 + 5.0 + 3.0  # + slack for a slow CI machine


def start_scenario(
    tmp_path: Path, scenario: str, extra_env: dict[str, str], *, own_console: bool = False
) -> tuple[NovaProcess, Path]:
    marker = tmp_path / "atexit-marker.txt"
    nova = NovaProcess(
        ["-m", "tests.fixtures.run_harness", scenario, str(marker)],
        tmp_path / "home",
        extra_env,
        own_console=own_console,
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


def press_ctrl_c_twice(nova: NovaProcess) -> tuple[int, float]:
    nova.ctrl_c()
    wait_for_log(nova, "Shutdown requested (signal SIGINT)")  # graceful shutdown started
    time.sleep(0.5)  # now held up (hanging stop() / stuck worker thread)
    return nova.wait_exit(nova.ctrl_c())


def test_second_ctrl_c_interrupts_shutdown_with_exit_130(tmp_path: Path) -> None:
    nova, marker = start_scenario(tmp_path, "hanging_stop", LONG_STOP_ENV, own_console=True)
    code, elapsed = press_ctrl_c_twice(nova)
    assert code == 130, nova.output
    assert elapsed < INTERRUPT_EXIT_BOUND_S  # did not wait for the 30 s stop timeout
    assert "NOVA 2.0 interrupted." in nova.output
    assert "stopped cleanly" not in nova.output
    assert marker.exists()  # nothing stuck: normal interpreter exit, no os._exit
    log = nova.log()
    assert "Interrupted again during shutdown (second Ctrl+C)" in log  # log flushed
    assert "FORCED EXIT" not in log
    data = nova.settings()  # database intact (integrity check) and data kept
    assert data["module:recorder:started"] is True
    assert data["module:recorder:runs"] == 1


def test_second_ctrl_c_forces_bounded_exit_130_with_stuck_thread_and_no_data_loss(
    tmp_path: Path,
) -> None:
    # Deadline 60 s: without the second Ctrl+C NOVA would wait a minute for the thread,
    # and without the forced exit Python would wait for it forever.
    env = {"NOVA_KERNEL__SHUTDOWN_TIMEOUT_S": "60"}
    nova, marker = start_scenario(tmp_path, "stuck_thread", env, own_console=True)
    code, elapsed = press_ctrl_c_twice(nova)
    assert code == 130, nova.output
    assert elapsed < INTERRUPT_EXIT_BOUND_S
    assert "NOVA 2.0 interrupted." in nova.output
    assert not marker.exists()  # os._exit skipped atexit: forced exit really happened
    log = nova.log()  # storage and log were flushed and closed before os._exit
    assert "FORCED EXIT: 1 worker thread(s) still running after a second Ctrl+C" in log
    assert "FORCED EXIT: storage closed; exiting with code 130" in log
    assert_recorder_data_saved(nova)  # incl. the value written during shutdown
    assert nova.settings()["module:stuck_thread:before_stuck"] is True


def test_repeated_break_or_sigterm_is_ignored_and_shutdown_stays_bounded(
    tmp_path: Path,
) -> None:
    env = {"NOVA_KERNEL__SHUTDOWN_TIMEOUT_S": "60", "NOVA_KERNEL__STOP_TIMEOUT_S": "2"}
    nova, marker = start_scenario(tmp_path, "hanging_stop", env)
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
