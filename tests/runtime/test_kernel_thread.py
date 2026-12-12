"""The kernel on its own thread: bounded start/stop, ticks on that thread, phases."""

from __future__ import annotations

import asyncio
import threading
import time

from nova import app
from nova.core.module import ModuleContext
from nova.runtime.kernel_thread import KernelThread
from nova.ui.contracts import Phase
from tests.fixtures.modules import Recorder, make_module

GATE = threading.Event()


async def wait_for_gate(ctx: ModuleContext) -> None:
    while not GATE.is_set():
        await asyncio.sleep(0.01)


def test_start_ticks_on_the_kernel_thread_and_stops_cleanly(
    services: app.CoreServices,
) -> None:
    kernel = app.create_kernel(services, [Recorder])
    ticks: list[tuple[str, Phase]] = []
    host = KernelThread(kernel, tick_interval_s=0.02)
    host.on_tick = lambda: ticks.append((threading.current_thread().name, host.phase))
    assert host.start(wait_s=10)
    assert host.phase is Phase.RUNNING
    time.sleep(0.1)
    host.request_stop("test")
    summary = host.join(10)
    assert summary is not None
    assert summary.clean
    assert host.phase is Phase.STOPPED
    assert host.done
    assert len(ticks) >= 3  # periodic, not just once
    assert {name for name, _ in ticks} == {"nova-kernel"}
    assert ticks[-1][1] is Phase.STOPPED  # final snapshot after the loop closed
    assert services.storage.get_setting("module:recorder:stopped") is True


def test_phase_is_stopping_while_the_kernel_shuts_down(services: app.CoreServices) -> None:
    GATE.clear()
    slow = make_module("slow", stop=wait_for_gate)
    host = KernelThread(app.create_kernel(services, [slow]))
    assert host.start(wait_s=10)
    host.request_stop("test")
    deadline = time.monotonic() + 5
    while host.phase is not Phase.STOPPING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert host.phase is Phase.STOPPING
    assert host.join(0.2) is None  # still stopping: the bounded wait returns None
    GATE.set()
    summary = host.join(10)
    assert summary is not None
    assert host.phase is Phase.STOPPED


def test_join_ends_early_when_interrupted(services: app.CoreServices) -> None:
    GATE.clear()
    slow = make_module("slow", stop=wait_for_gate)
    host = KernelThread(app.create_kernel(services, [slow]))
    assert host.start(wait_s=10)
    host.request_stop("test")
    start = time.monotonic()
    assert host.join(30, interrupted=lambda: True) is None
    assert time.monotonic() - start < 1
    GATE.set()
    assert host.join(10) is not None


def test_a_kernel_that_cannot_start_is_reported_as_failed(
    services: app.CoreServices,
) -> None:
    kernel = app.create_kernel(services, [])

    async def broken_start() -> None:
        raise RuntimeError("boom")

    kernel.start = broken_start  # type: ignore[method-assign]
    phases: list[Phase] = []
    host = KernelThread(kernel)
    host.on_tick = lambda: phases.append(host.phase)
    assert host.start(wait_s=10) is False
    assert host.join(10) is None or host.done
    assert host.phase is Phase.FAILED
    assert phases[-1] is Phase.FAILED  # the UI learns about it


def test_a_stuck_worker_started_from_the_kernel_thread_still_counts_as_blocking(
    services: app.CoreServices,
) -> None:
    # Workers created from the daemon kernel thread inherit daemon=True, but
    # concurrent.futures joins them at exit anyway: they must be reported as blocking.
    from tests.fixtures.modules import RELEASE, StuckThread

    kernel = app.create_kernel(services, [StuckThread])
    host = KernelThread(kernel)
    assert host.start(wait_s=10)
    deadline = time.monotonic() + 5
    while not kernel.busy_threads_blocking_exit() and time.monotonic() < deadline:
        time.sleep(0.01)
    stuck = kernel.busy_threads_blocking_exit()
    assert len(stuck) == 1
    assert "stuck_thread.never_returns" in stuck[0]
    RELEASE.set()
    host.request_stop("test")
    assert host.join(10) is not None
