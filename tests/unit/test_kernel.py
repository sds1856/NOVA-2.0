"""Kernel: startup, events, health, bounded idempotent shutdown, signals."""

from __future__ import annotations

import asyncio
import signal
import threading
import time
from collections.abc import AsyncIterator, Sequence

import pytest

from nova.core.config import NovaSettings
from nova.core.connectivity import ConnectivityMonitor, Target
from nova.core.errors import KernelError
from nova.core.events import Event
from nova.core.health import HealthReport, ServiceState
from nova.core.kernel import Kernel
from nova.core.module import Module, ModuleContext, ModuleState
from nova.core.storage import Storage
from tests.fixtures.modules import RELEASE, hang, make_module, refuse_cancellation

FAST = NovaSettings.model_validate(
    {"kernel": {"start_timeout_s": 0.3, "stop_timeout_s": 0.3, "shutdown_timeout_s": 2}}
)


class Rig:
    def __init__(self) -> None:
        self.storage = Storage.in_memory()
        self.health = HealthReport()
        self.kernels: list[Kernel] = []

    def kernel(
        self,
        modules: Sequence[type[Module]] = (),
        *,
        settings: NovaSettings = FAST,
        connectivity: ConnectivityMonitor | None = None,
    ) -> Kernel:
        k = Kernel(
            settings=settings,
            storage=self.storage,
            connectivity=connectivity or ConnectivityMonitor(),
            health=self.health,
            modules=modules,
        )
        self.kernels.append(k)
        return k


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    r = Rig()
    yield r
    for k in r.kernels:
        if k.running:
            await k.stop("test teardown")
    RELEASE.set()
    await asyncio.sleep(0.1)
    r.storage.close()


async def test_start_and_stop_with_events(rig: Rig) -> None:
    seen: list[str] = []

    async def listen(ctx: ModuleContext) -> None:
        ctx.bus.subscribe("kernel.*", lambda e: seen.append(e.topic))

    kernel = rig.kernel([make_module("listener", setup=listen)])
    await kernel.start()
    assert kernel.running
    assert rig.health.get("kernel").state is ServiceState.OK  # type: ignore[union-attr]
    assert rig.health.get("modules").reason == "1 running"  # type: ignore[union-attr]
    await asyncio.sleep(0.05)
    assert seen == ["kernel.started"]  # subscribed during setup, after kernel.starting

    summary = await kernel.stop("test")
    assert summary.clean, summary.lines()
    assert summary.modules.stopped == ("listener",)
    assert not kernel.running
    assert "kernel.stopping" in seen
    assert rig.health.get("kernel").reason == "stopped cleanly"  # type: ignore[union-attr]
    assert "clean" in summary.lines()[0]


async def test_no_modules(rig: Rig) -> None:
    kernel = rig.kernel()
    await kernel.start()
    summary = await kernel.stop()
    assert summary.clean
    assert "no modules installed" in rig.health.get("modules").reason  # type: ignore[union-attr]


async def test_start_twice_refused(rig: Rig) -> None:
    kernel = rig.kernel()
    await kernel.start()
    with pytest.raises(KernelError, match="already started"):
        await kernel.start()


async def test_stop_is_idempotent_and_concurrency_safe(rig: Rig) -> None:
    log: list[str] = []
    kernel = rig.kernel([make_module("once", log=log)])
    await kernel.start()
    first, second = await asyncio.gather(kernel.stop("a"), kernel.stop("b"))
    assert first is second
    assert await kernel.stop("c") is first
    assert log.count("once.stop") == 1


async def test_request_shutdown_from_another_thread(rig: Rig) -> None:
    kernel = rig.kernel()
    await kernel.start()
    threading.Timer(0.05, kernel.request_shutdown, args=("from thread",)).start()
    summary = await asyncio.wait_for(kernel.run_until_shutdown(), 2)
    assert summary.reason == "from thread"


async def test_shutdown_requested_before_waiting(rig: Rig) -> None:
    kernel = rig.kernel()
    kernel.request_shutdown("early")  # before start: remembered
    await kernel.start()
    summary = await asyncio.wait_for(kernel.run_until_shutdown(), 2)
    assert summary.reason == "early"


async def test_failed_module_degrades_health(rig: Rig) -> None:
    kernel = rig.kernel([make_module("spy", permissions=("secrets",))])
    await kernel.start()
    modules = rig.health.get("modules")
    assert modules is not None
    assert modules.state is ServiceState.DEGRADED
    assert kernel.diagnostics().modules[0].state is ModuleState.FAILED


async def test_shutdown_is_bounded_and_reports_everything(rig: Rig) -> None:
    async def spawn_refuser(ctx: ModuleContext) -> None:
        ctx.spawn(refuse_cancellation(), "stubborn")

    async def start_stuck(ctx: ModuleContext) -> None:
        async def block() -> None:
            await ctx.run_blocking(RELEASE.wait, name="never_returns")

        ctx.spawn(block(), "blocker")

    kernel = rig.kernel(
        [
            make_module("hangs", stop=hang),
            make_module("refuser", start=spawn_refuser),
            make_module("stuck", start=start_stuck),
        ]
    )
    await kernel.start()
    await asyncio.sleep(0.05)
    begin = time.monotonic()
    summary = await kernel.stop("test")
    elapsed = time.monotonic() - begin
    assert elapsed < 2 + 0.5  # shutdown_timeout_s=2 plus a small margin
    assert not summary.clean
    assert summary.deadline_exceeded
    assert "hangs: stop() did not finish within 0.3s" in summary.modules.problems
    assert any(t.name == "nova.refuser.stubborn" for t in summary.tasks.refused)
    assert summary.threads.blocks_exit
    assert "stuck.never_returns" in str(summary.threads.stuck[0])
    assert kernel.busy_threads_blocking_exit()
    text = "\n".join(summary.lines())
    assert "WITH PROBLEMS" in text
    assert "worker thread still running" in text
    assert rig.health.get("kernel").state is ServiceState.DEGRADED  # type: ignore[union-attr]
    RELEASE.set()
    for _ in range(100):
        if not kernel.busy_threads_blocking_exit():
            break
        await asyncio.sleep(0.01)
    assert kernel.busy_threads_blocking_exit() == []


async def test_connectivity_bridge(rig: Rig) -> None:
    results = [True]

    async def probe(target: Target, timeout: float) -> bool:
        return results[-1]

    monitor = ConnectivityMonitor([Target("127.0.0.1", 9)], interval_s=3600, probe=probe)
    got: list[Event] = []

    async def listen(ctx: ModuleContext) -> None:
        ctx.bus.subscribe("connectivity.changed", got.append)

    kernel = rig.kernel([make_module("watcher", setup=listen)], connectivity=monitor)
    await kernel.start()
    assert monitor.running
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.01)
    assert got[0].payload == {"state": "ONLINE"}
    assert got[0].source == "kernel"
    summary = await kernel.stop()
    assert summary.connectivity_stopped
    assert not monitor.running


async def test_no_targets_means_no_monitor_task(rig: Rig) -> None:
    monitor = ConnectivityMonitor()
    kernel = rig.kernel(connectivity=monitor)
    await kernel.start()
    assert not monitor.running
    await kernel.stop()


async def test_signal_requests_shutdown_and_second_ctrl_c_interrupts(rig: Rig) -> None:
    kernel = rig.kernel()
    await kernel.start()
    before = signal.getsignal(signal.SIGINT)
    restore = kernel.install_signal_handlers()
    try:
        signal.raise_signal(signal.SIGINT)
        summary = await asyncio.wait_for(kernel.run_until_shutdown(), 2)
        assert summary.reason == "signal SIGINT"
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        restore()
    assert signal.getsignal(signal.SIGINT) is before


async def test_sigterm_requests_shutdown(rig: Rig) -> None:
    kernel = rig.kernel()
    await kernel.start()
    restore = kernel.install_signal_handlers()
    try:
        signal.raise_signal(signal.SIGTERM)
        summary = await asyncio.wait_for(kernel.run_until_shutdown(), 2)
        assert summary.reason == "signal SIGTERM"
    finally:
        restore()


async def test_diagnostics(rig: Rig) -> None:
    kernel = rig.kernel([make_module("keeper", permissions=("storage.own",))])
    await kernel.start()
    diag = kernel.diagnostics()
    assert diag.running
    assert diag.modules[0].name == "keeper"
    assert diag.supervisor.max_workers == 4
    assert diag.bus.published >= 2
    assert diag.warnings == ()


async def test_deadline_reached_with_a_coarse_clock(rig: Rig) -> None:
    """Regression (seen on Windows CI): with a coarse clock the thread wait ends exactly
    AT the deadline. That must still count as reached, or the forced exit is skipped and
    the process hangs at exit waiting for the stuck thread."""

    def coarse_clock() -> float:
        step = 0.25
        return int(time.monotonic() / step) * step

    async def start_stuck(ctx: ModuleContext) -> None:
        async def block() -> None:
            await ctx.run_blocking(RELEASE.wait, name="never_returns")

        ctx.spawn(block(), "blocker")

    settings = NovaSettings.model_validate(
        {"kernel": {"start_timeout_s": 0.5, "stop_timeout_s": 0.25, "shutdown_timeout_s": 1}}
    )
    kernel = Kernel(
        settings=settings,
        storage=rig.storage,
        connectivity=ConnectivityMonitor(),
        health=rig.health,
        modules=[make_module("stuck", start=start_stuck)],
        clock=coarse_clock,
    )
    rig.kernels.append(kernel)
    await kernel.start()
    await asyncio.sleep(0.05)
    summary = await kernel.stop("test")
    assert summary.threads.blocks_exit
    assert summary.deadline_exceeded
    assert "  problem: the shutdown deadline was reached" in summary.lines()
