"""TaskSupervisor: naming, failure reporting, bounded cancellation, worker threads."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator

import pytest

from nova.core.errors import KernelError
from nova.core.tasks import CancellationReport, TaskSupervisor, ThreadReport


async def refuse_until(release: asyncio.Event) -> None:
    """Ignores cancellation until the test releases it (so teardown never hangs)."""
    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


@pytest.fixture
def release_threads() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()  # always let blocked worker threads finish


async def test_spawn_names_and_tracks_tasks() -> None:
    sup = TaskSupervisor()
    task = sup.spawn(asyncio.sleep(10), owner="demo", name="ticker")
    assert task.get_name() == "nova.demo.ticker"
    assert sup.tasks("demo") == [task]
    assert sup.tasks("other") == []
    report = await sup.cancel_owner("demo", timeout=1)
    assert report == CancellationReport(stopped=1)
    assert sup.tasks() == []


async def test_failures_are_logged_counted_and_reported(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[tuple[str, str, str]] = []
    sup = TaskSupervisor(on_failure=lambda o, n, e: seen.append((o, n, str(e))))

    async def boom() -> None:
        raise RuntimeError("bad thing")

    task = sup.spawn(boom(), owner="demo", name="boom")
    with caplog.at_level(logging.ERROR):
        await asyncio.wait([task])
        await asyncio.sleep(0)
    assert seen == [("demo", "boom", "bad thing")]
    assert sup.stats().task_failures == 1
    assert "Task nova.demo.boom failed" in caplog.text


async def test_failing_failure_hook_is_contained(caplog: pytest.LogCaptureFixture) -> None:
    def hook(owner: str, name: str, exc: BaseException) -> None:
        raise ValueError("hook broke")

    sup = TaskSupervisor(on_failure=hook)

    async def boom() -> None:
        raise RuntimeError("x")

    await asyncio.wait([sup.spawn(boom(), owner="d", name="b")])
    await asyncio.sleep(0)
    assert "failure handler itself failed" in caplog.text


async def test_cancelled_and_successful_tasks_are_not_failures() -> None:
    sup = TaskSupervisor()

    async def ok() -> int:
        return 1

    task = sup.spawn(ok(), owner="d", name="ok")
    assert await task == 1
    await sup.cancel_all(timeout=1)
    assert sup.stats().task_failures == 0


async def test_refusing_task_is_reported_and_cancel_is_bounded() -> None:
    sup = TaskSupervisor()
    release = asyncio.Event()
    sup.spawn(refuse_until(release), owner="stubborn", name="loop")
    sup.spawn(asyncio.sleep(10), owner="polite", name="sleep")
    await asyncio.sleep(0)

    start = time.monotonic()
    report = await sup.cancel_all(timeout=0.2)
    elapsed = time.monotonic() - start
    assert elapsed < 1.0
    assert report.stopped == 1
    assert not report.ok
    (stuck,) = report.refused
    assert stuck.name == "nova.stubborn.loop"
    assert stuck.owner == "stubborn"
    assert "test_tasks.py" in stuck.location
    assert "refuse_until" in stuck.location
    assert "nova.stubborn.loop" in str(stuck)
    release.set()
    await asyncio.sleep(0.01)


async def test_task_raising_during_cancel_is_an_error_not_refused() -> None:
    sup = TaskSupervisor()

    async def bad_cleanup() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None

    sup.spawn(bad_cleanup(), owner="d", name="bad")
    await asyncio.sleep(0)
    report = await sup.cancel_all(timeout=1)
    assert report.ok
    assert report.errors == ("nova.d.bad: RuntimeError",)


async def test_cancel_owner_leaves_other_owners_running() -> None:
    sup = TaskSupervisor()
    a = sup.spawn(asyncio.sleep(10), owner="a", name="t")
    b = sup.spawn(asyncio.sleep(10), owner="b", name="t")
    await sup.cancel_owner("a", timeout=1)
    assert a.cancelled()
    assert not b.done()
    await sup.cancel_all(timeout=1)


async def test_no_new_work_after_shutdown_starts() -> None:
    sup = TaskSupervisor()
    await sup.cancel_all(timeout=0.1)
    assert sup.closing
    coro = asyncio.sleep(1)
    with pytest.raises(KernelError, match="shutting down"):
        sup.spawn(coro, owner="d", name="late")
    assert coro.cr_frame is None  # closed: no "never awaited" warning
    with pytest.raises(KernelError):
        await sup.run_blocking(time.sleep, 0, owner="d", name="late")


def test_spawn_without_running_loop_closes_the_coroutine() -> None:
    sup = TaskSupervisor()
    coro = asyncio.sleep(0)
    with pytest.raises(RuntimeError):
        sup.spawn(coro, owner="d", name="x")
    assert coro.cr_frame is None


def test_merge_reports() -> None:
    a = CancellationReport(1, (), ("e1",))
    b = CancellationReport(2, (), ("e2",))
    assert a.merge(b) == CancellationReport(3, (), ("e1", "e2"))


# ---------------------------------------------------------------- worker threads


async def test_run_blocking_returns_result_on_a_worker_thread() -> None:
    sup = TaskSupervisor(max_workers=2)
    name = await sup.run_blocking(lambda: threading.current_thread().name, owner="d", name="n")
    assert name.startswith("nova-worker")
    assert sup.busy_threads() == []
    report = await sup.wait_for_threads(time.monotonic() + 1)
    assert report == ThreadReport()


async def test_run_blocking_propagates_errors() -> None:
    sup = TaskSupervisor()

    def fail() -> None:
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        await sup.run_blocking(fail, owner="d", name="f")
    assert sup.busy_threads() == []
    await sup.wait_for_threads(time.monotonic() + 1)


async def test_stuck_thread_is_confirmed_alive_after_deadline(
    release_threads: threading.Event,
) -> None:
    sup = TaskSupervisor(max_workers=1)
    call = asyncio.ensure_future(sup.run_blocking(release_threads.wait, owner="slow", name="wait"))
    await asyncio.sleep(0.05)
    assert [t.call_name for t in sup.busy_threads()] == ["wait"]
    call.cancel()  # cancelling the awaiting task cannot stop the thread

    start = time.monotonic()
    report = await sup.wait_for_threads(time.monotonic() + 0.2)
    assert time.monotonic() - start < 1.0
    assert not report.ok
    assert report.blocks_exit  # pool threads are non-daemon: Python would wait for them
    (stuck,) = report.stuck
    assert stuck.owner == "slow"
    assert "slow.wait" in str(stuck)

    release_threads.set()
    report = await sup.wait_for_threads(time.monotonic() + 2)
    assert report.ok


async def test_thread_finishing_before_deadline_is_not_stuck(
    release_threads: threading.Event,
) -> None:
    sup = TaskSupervisor()
    call = asyncio.ensure_future(sup.run_blocking(time.sleep, 0.1, owner="d", name="nap"))
    await asyncio.sleep(0.02)
    report = await sup.wait_for_threads(time.monotonic() + 2)
    assert report.ok
    await call


async def test_queued_calls_are_cancelled_at_shutdown(release_threads: threading.Event) -> None:
    sup = TaskSupervisor(max_workers=1)
    ran: list[str] = []
    first = asyncio.ensure_future(sup.run_blocking(release_threads.wait, owner="d", name="a"))
    second = asyncio.ensure_future(
        sup.run_blocking(lambda: ran.append("second"), owner="d", name="b")
    )
    await asyncio.sleep(0.05)
    await sup.wait_for_threads(time.monotonic() + 0.05)
    release_threads.set()
    await first
    with pytest.raises(asyncio.CancelledError):
        await second
    assert ran == []


# ---------------------------------------------------------------- watchdog


async def test_watchdog_records_loop_lag(caplog: pytest.LogCaptureFixture) -> None:
    sup = TaskSupervisor()
    sup.start_watchdog(threshold_s=0.05, interval_s=0.01)
    await asyncio.sleep(0.02)
    time.sleep(0.15)  # deliberately block the event loop
    await asyncio.sleep(0.05)
    stats = sup.stats()
    assert stats.max_loop_lag_ms >= 100
    assert stats.loop_lag_warnings >= 1
    assert "event loop was blocked" in caplog.text
    await sup.cancel_all(timeout=1)


def test_record_lag_below_threshold_is_silent() -> None:
    sup = TaskSupervisor()
    sup.record_lag(0.01, 0.5)
    assert sup.stats().loop_lag_warnings == 0
    assert sup.stats().max_loop_lag_ms == 10.0
