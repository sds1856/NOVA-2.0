"""The bootstrap with the kernel: boot check, diagnostics, event-loop runner, forced exit."""

from __future__ import annotations

import asyncio
import io
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NoReturn, cast

import pytest

from nova import app
from nova.core.errors import StorageError
from nova.core.module import ModuleContext
from nova.core.storage import Storage
from tests.fakes import memory_store_factory
from tests.fixtures.modules import (
    RELEASE,
    HangingStop,
    Recorder,
    StuckThread,
    make_module,
    refuse_cancellation,
)


class ForcedExit(Exception):  # noqa: N818 - stands in for os._exit in tests
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def fake_exit(code: int) -> NoReturn:
    raise ForcedExit(code)


@pytest.fixture(autouse=True)
def _disarm_exit_watchdog() -> Iterator[None]:
    yield
    app.disarm_exit_watchdog()


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    svc = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )
    yield svc
    svc.close()


# ---------------------------------------------------------------- boot check / diagnose


def test_boot_check_adds_kernel_health(services: app.CoreServices) -> None:
    kernel = app.boot_check(services)
    assert kernel.summary is not None
    assert kernel.summary.clean
    assert services.health.get("kernel").reason == "stopped cleanly"  # type: ignore[union-attr]
    assert "no modules installed" in services.health.get("modules").reason  # type: ignore[union-attr]


def test_diagnostics_show_kernel_modules_and_bus(services: app.CoreServices) -> None:
    mods = [
        make_module("keeper", permissions=("storage.own", "network")),
        make_module("spy", permissions=("secrets",)),
        make_module("needs_spy", requires=("spy",)),
    ]
    kernel = app.boot_check(services, mods)
    report = app.render_diagnostics(services, kernel)
    assert "\nKernel\n" in report
    assert "start-up check OK" in report
    assert "[STOPPED ] keeper 0.1.0" in report
    assert "permissions: network (declared only), storage.own" in report
    assert "[FAILED  ] spy 0.1.0: permission denied: 'secrets': reserved" in report
    assert "[BLOCKED ] needs_spy" in report
    assert "requires: spy" in report
    assert "\nEvent bus\n" in report
    assert "[DEGRADED] modules:" in report
    assert "Overall: DEGRADED" in report


def test_main_run_and_diagnose_are_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        app.main(["--run", "--diagnose"])
    assert info.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_run_with_modules(nova_home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = app.run(diagnose=True, modules=[Recorder])
    out = capsys.readouterr().out
    # OK on Windows (real Credential Manager), DEGRADED elsewhere (no secure backend)
    assert code == (app.EXIT_OK if "Overall: OK" in out else app.EXIT_DEGRADED)
    assert "[STOPPED ] recorder 0.1.0" in out
    assert "[OK      ] modules: 1 stopped" in out


# ---------------------------------------------------------------- event loop runner


def test_run_event_loop_returns_result() -> None:
    async def answer() -> int:
        return 42

    assert app.run_event_loop(answer) == 42


def test_run_event_loop_never_hangs_on_tasks_that_ignore_cancellation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def leave_stubborn_task() -> None:
        asyncio.get_running_loop().create_task(refuse_cancellation(), name="stubborn")
        await asyncio.sleep(0)

    start = time.monotonic()
    app.run_event_loop(leave_stubborn_task)
    assert time.monotonic() - start < app.LOOP_CLOSE_TIMEOUT_S + 1
    assert "Task stubborn ignored cancellation; abandoned at exit" in caplog.text
    RELEASE.set()


# ---------------------------------------------------------------- forced exit


def test_forced_exit_closes_storage_and_flushes_logs_first(
    services: app.CoreServices, nova_home: Path
) -> None:
    services.storage.set_setting("module:recorder:saved", True)
    with pytest.raises(ForcedExit) as info:
        app._forced_exit(  # pyright: ignore[reportPrivateUsage]
            services,
            ["thread nova-worker_0 running x.y for 9.0s"],
            "after the 15s shutdown deadline",
            fake_exit,
        )
    assert info.value.code == app.EXIT_DEGRADED
    log = (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")
    assert "FORCED EXIT: 1 worker thread(s) still running after the 15s" in log
    assert "FORCED EXIT: storage closed; exiting with code 1" in log
    with pytest.raises(StorageError, match="ProgrammingError"):
        services.storage.get_setting("x")  # really closed: sqlite refuses to use it
    from nova.core.storage import Storage

    reopened = Storage.open(nova_home / "data" / "nova.db", backups_dir=nova_home / "b")
    assert reopened.get_setting("module:recorder:saved") is True
    reopened.close()


def test_forced_exit_with_storage_held_by_a_stuck_thread(
    services: app.CoreServices, nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "FORCED_EXIT_STORAGE_TIMEOUT_S", 0.1)
    held = threading.Event()

    def hold() -> None:
        with services.storage._lock:  # pyright: ignore[reportPrivateUsage]
            held.set()
            RELEASE.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    held.wait(5)
    try:
        with pytest.raises(ForcedExit):
            app._forced_exit(  # pyright: ignore[reportPrivateUsage]
                services, ["t"], "after the 1s shutdown deadline", fake_exit
            )
    finally:
        RELEASE.set()
        thread.join()
    log = (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")
    assert "storage NOT closed (committed data is safe)" in log


# ---------------------------------------------------------------- run_headless (POSIX)

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="in-process signals; Windows is covered by test_run_mode"
)


def send_sigint_when_ready(out: io.StringIO, delay: float = 0.2) -> threading.Thread:
    def worker() -> None:
        for _ in range(500):
            if app.READY_LINE in out.getvalue():
                break
            time.sleep(0.01)
        time.sleep(delay)
        os.kill(os.getpid(), signal.SIGINT)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


@posix_only
def test_run_headless_clean(nova_home: Path) -> None:
    out = io.StringIO()
    send_sigint_when_ready(out)
    code = app.run_headless(modules=[Recorder], out=out, hard_exit=fake_exit)
    assert code == app.EXIT_OK, out.getvalue()
    assert "NOVA 2.0 stopped cleanly." in out.getvalue()


@posix_only
def test_run_headless_forced_exit_only_when_thread_stuck_after_deadline(
    nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_KERNEL__SHUTDOWN_TIMEOUT_S", "1")
    out = io.StringIO()
    send_sigint_when_ready(out)
    with pytest.raises(ForcedExit):
        app.run_headless(modules=[Recorder, StuckThread], out=out, hard_exit=fake_exit)
    RELEASE.set()


@posix_only
def test_run_headless_problems_exit_1(nova_home: Path) -> None:
    out = io.StringIO()
    send_sigint_when_ready(out)
    mods = [make_module("broken", setup=_boom)]
    code = app.run_headless(modules=mods, out=out, hard_exit=fake_exit)
    assert code == app.EXIT_DEGRADED
    assert "module failed: broken" in out.getvalue()


async def _boom(ctx: ModuleContext) -> None:
    raise RuntimeError("boom")


def test_run_headless_fatal_data_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("NOVA_HOME", str(blocker / "home"))
    assert app.run_headless(hard_exit=fake_exit) == app.EXIT_FATAL


@posix_only
def test_run_headless_second_ctrl_c_exits_130_and_closes_storage(
    nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_KERNEL__SHUTDOWN_TIMEOUT_S", "60")
    monkeypatch.setenv("NOVA_KERNEL__STOP_TIMEOUT_S", "30")
    closed: list[bool] = []
    real_close = Storage.close

    def spy_close(self: Storage, timeout: float | None = None) -> bool:
        result = real_close(self, timeout)
        closed.append(result)
        return result

    monkeypatch.setattr(Storage, "close", spy_close)
    out = io.StringIO()
    send_sigint_when_ready(out)  # first Ctrl+C: graceful shutdown, stuck in HangingStop
    send_sigint_when_ready(out, delay=0.8)  # second Ctrl+C: interrupt the shutdown
    start = time.monotonic()
    code = app.run_headless(modules=[Recorder, HangingStop], out=out, hard_exit=fake_exit)
    assert code == app.EXIT_INTERRUPTED == 130
    assert time.monotonic() - start < 10  # not the 30 s stop timeout
    assert "NOVA 2.0 interrupted." in out.getvalue()
    assert "stopped cleanly" not in out.getvalue()
    assert closed == [True]  # storage closed (and logging shut down) on this path too


def test_exit_codes_are_defined_once_and_documented_consistently() -> None:
    codes = {
        app.EXIT_OK: "0",
        app.EXIT_DEGRADED: "1",
        app.EXIT_FATAL: "2",
        app.EXIT_INTERRUPTED: "130",
    }
    assert list(codes) == [0, 1, 2, 130]
    run_help = next(a.help for a in app.build_parser()._actions if "--run" in a.option_strings)
    assert run_help is not None
    for text in ("0 = clean shutdown", "1 = problems", "2 = data folder", "130 = second Ctrl+C"):
        assert text in run_help
    doc = app.run_headless.__doc__ or ""
    for name in ("EXIT_OK", "EXIT_DEGRADED", "EXIT_FATAL", "EXIT_INTERRUPTED"):
        assert name in doc
    repo = Path(__file__).resolve().parents[2]
    readme = (repo / "README.md").read_text(encoding="utf-8")
    for code in codes.values():
        assert f"| {code} " in readme
    assert "a second Ctrl+C stops immediately" not in readme  # old, incomplete wording
    adr = (repo / "docs" / "adr" / "0004-kernel-and-modules.md").read_text(encoding="utf-8")
    for code in codes.values():
        assert f"**{code}**" in adr


@posix_only
def test_second_ctrl_c_forces_exit_130_when_a_worker_thread_is_stuck(
    nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NOVA_KERNEL__SHUTDOWN_TIMEOUT_S", "60")  # deadline never reached
    closed: list[bool] = []
    real_close = Storage.close

    def spy_close(self: Storage, timeout: float | None = None) -> bool:
        result = real_close(self, timeout)
        closed.append(result)
        return result

    monkeypatch.setattr(Storage, "close", spy_close)
    before = signal.getsignal(signal.SIGINT)
    out = io.StringIO()
    send_sigint_when_ready(out, delay=0.3)  # first Ctrl+C: waits for the stuck thread
    send_sigint_when_ready(out, delay=1.0)  # second Ctrl+C
    start = time.monotonic()
    try:
        with pytest.raises(ForcedExit) as info:
            app.run_headless(modules=[Recorder, StuckThread], out=out, hard_exit=fake_exit)
    finally:
        RELEASE.set()
    assert info.value.code == app.EXIT_INTERRUPTED == 130
    assert time.monotonic() - start < 10  # not the 60 s shutdown deadline
    assert closed[0] is True  # storage closed BEFORE the forced exit
    assert "NOVA 2.0 interrupted." in out.getvalue()
    log = (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")  # flushed + closed
    assert "FORCED EXIT: 1 worker thread(s) still running after a second Ctrl+C" in log
    assert "FORCED EXIT: storage closed; exiting with code 130" in log
    assert signal.getsignal(signal.SIGINT) is before  # Ctrl+C handling restored
    reopened = Storage.open(nova_home / "data" / "nova.db", backups_dir=nova_home / "b")
    try:
        assert reopened.get_setting("module:recorder:started") is True
        assert reopened.get_setting("module:recorder:stopped") is True  # written at stop
        assert reopened.get_setting("module:stuck_thread:before_stuck") is True
    finally:
        reopened.close()


def test_exit_watchdog_forces_exit_130_if_cleanup_never_finishes() -> None:
    fired: list[int] = []
    done = threading.Event()

    def record(code: int) -> None:  # stands in for os._exit
        fired.append(code)
        done.set()

    app._arm_exit_watchdog(0.05, cast("Callable[[int], NoReturn]", record))  # pyright: ignore[reportPrivateUsage]
    assert done.wait(5)
    assert fired == [app.EXIT_INTERRUPTED]


def test_exit_watchdog_never_delays_or_fires_once_disarmed() -> None:
    fired: list[int] = []

    def record(code: int) -> None:
        fired.append(code)

    app._arm_exit_watchdog(0.2, cast("Callable[[int], NoReturn]", record))  # pyright: ignore[reportPrivateUsage]
    watchdog = app._exit_watchdog  # pyright: ignore[reportPrivateUsage]
    assert watchdog is not None
    assert watchdog.daemon  # cannot keep the process alive
    app.disarm_exit_watchdog()
    time.sleep(0.4)
    assert fired == []
