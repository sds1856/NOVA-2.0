"""``app.run_gui`` without Qt: a stand-in window drives the real core, kernel thread and exit.

The window itself is tested in tests/gui; here ``ui_main`` is a plain function that
behaves like the window: it waits for status snapshots and returns when the window would
close.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import NoReturn

import pytest

from nova import app
from nova.core.storage import Storage
from nova.ui.contracts import Backend, Phase, StatusSnapshot, UiUnavailableError
from tests.fixtures.modules import RELEASE, HangingStop, Recorder, StuckThread

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="in-process signals; Windows is covered by subprocess tests"
)


class ForcedExit(Exception):  # noqa: N818 - stands in for os._exit in tests
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def fake_exit(code: int) -> NoReturn:
    raise ForcedExit(code)


@pytest.fixture(autouse=True)
def _disarm_exit_watchdog() -> object:
    yield
    app.disarm_exit_watchdog()


def wait_for(backend: Backend, phases: set[Phase], timeout: float = 10) -> StatusSnapshot:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        snapshot = backend.latest_status()
        if snapshot is not None and snapshot.phase in phases:
            return snapshot
        time.sleep(0.01)
    raise AssertionError(f"never reached {phases}: {backend.latest_status()}")


def read_db(home: Path) -> dict[str, object]:
    conn = sqlite3.connect(home / "data" / "nova.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return {k: v for k, v in conn.execute("SELECT key, value_json FROM settings")}
    finally:
        conn.close()


def test_window_closed_by_the_user_stops_cleanly(
    nova_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[StatusSnapshot] = []

    def window(backend: Backend) -> int:
        backend.watch_status(seen.append)
        wait_for(backend, {Phase.RUNNING})
        return 0  # the user closed the window

    code = app.run_gui(ui_main=window, modules=[Recorder], hard_exit=fake_exit)
    assert code == app.EXIT_OK
    assert "NOVA 2.0 stopped cleanly." in capsys.readouterr().out
    assert seen[0].phase in {Phase.STARTING, Phase.RUNNING}
    assert [s.sequence for s in seen] == sorted(s.sequence for s in seen)
    data = read_db(nova_home)
    assert data["module:recorder:started"] == "true"
    assert data["module:recorder:stopped"] == "true"  # written during the bounded shutdown


def test_quit_from_the_window_shows_stopping_then_exits(nova_home: Path) -> None:
    phases: list[Phase] = []

    def window(backend: Backend) -> int:
        backend.watch_status(lambda s: phases.append(s.phase))
        wait_for(backend, {Phase.RUNNING})
        backend.request_quit()  # e.g. tray "Quit"
        wait_for(backend, {Phase.STOPPING, Phase.STOPPED})  # the window closes on this
        return 0

    assert app.run_gui(ui_main=window, modules=[Recorder], status_interval_s=0.02) == 0
    assert phases[-1] is Phase.STOPPED


def test_gui_start_failure_exits_3_and_still_stops_the_kernel(nova_home: Path) -> None:
    closed: list[bool] = []
    real_close = Storage.close

    def spy_close(self: Storage, timeout: float | None = None) -> bool:
        closed.append(real_close(self, timeout))
        return closed[-1]

    def window(backend: Backend) -> int:
        raise UiUnavailableError("no display")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Storage, "close", spy_close)
        code = app.run_gui(ui_main=window, modules=[Recorder])
    assert code == app.EXIT_GUI_UNAVAILABLE == 3
    assert closed == [True]
    assert read_db(nova_home)["module:recorder:stopped"] == "true"


def test_unusable_data_folder_exits_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("NOVA_HOME", str(blocker / "home"))
    assert app.run_gui(ui_main=lambda backend: 0) == app.EXIT_FATAL


def test_stuck_worker_thread_forces_a_bounded_exit(
    nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_KERNEL__SHUTDOWN_TIMEOUT_S", "1")

    def window(backend: Backend) -> int:
        wait_for(backend, {Phase.RUNNING})
        time.sleep(0.2)  # the stuck thread is blocking now
        return 0

    start = time.monotonic()
    with pytest.raises(ForcedExit) as info:
        app.run_gui(ui_main=window, modules=[Recorder, StuckThread], hard_exit=fake_exit)
    RELEASE.set()
    assert info.value.code == app.EXIT_DEGRADED
    assert time.monotonic() - start < 1 + app.GUI_KERNEL_JOIN_MARGIN_S + 5
    log = (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")
    assert "FORCED EXIT: 1 worker thread(s) still running after the 1s shutdown deadline" in log


def send_sigint(times: int, after: float, gap: float = 0.3) -> None:
    def worker() -> None:
        time.sleep(after)
        for _ in range(times):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(gap)

    threading.Thread(target=worker, daemon=True).start()


@posix_only
def test_ctrl_c_in_the_console_closes_the_window_and_stops_cleanly(nova_home: Path) -> None:
    def window(backend: Backend) -> int:
        wait_for(backend, {Phase.RUNNING})
        send_sigint(1, after=0.1)
        # The real window has a wake-up timer so Python can run the signal handler; here
        # the polling loop below runs Python code all the time.
        wait_for(backend, {Phase.STOPPING, Phase.STOPPED})
        return 0

    assert app.run_gui(ui_main=window, modules=[Recorder], status_interval_s=0.02) == 0


@posix_only
def test_second_ctrl_c_during_shutdown_exits_130(
    nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_KERNEL__SHUTDOWN_TIMEOUT_S", "60")
    monkeypatch.setenv("NOVA_KERNEL__STOP_TIMEOUT_S", "30")
    before = signal.getsignal(signal.SIGINT)

    def window(backend: Backend) -> int:
        wait_for(backend, {Phase.RUNNING})
        send_sigint(2, after=0.3)  # while run_gui waits for the hanging stop()
        return 0

    start = time.monotonic()
    code = app.run_gui(ui_main=window, modules=[Recorder, HangingStop], hard_exit=fake_exit)
    assert code == app.EXIT_INTERRUPTED
    assert time.monotonic() - start < 10  # not the 30 s stop timeout
    assert signal.getsignal(signal.SIGINT) is before  # handlers restored
