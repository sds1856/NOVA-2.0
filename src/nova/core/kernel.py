"""The NOVA kernel: owns the task supervisor, event bus, service registry and modules.

Start: supervisor (+ loop-lag watchdog) -> event bus -> registry -> modules in
dependency order -> connectivity bridge (the monitor itself only runs if targets are
configured) -> ``kernel.started``.

Shutdown (bounded by ``[kernel] shutdown_timeout_s``, idempotent):

1. publish ``kernel.stopping``
2. stop modules in reverse order (each hook has its own timeout)
3. drain queued events (briefly)
4. stop the connectivity monitor
5. close the bus and cancel every remaining task; tasks that refuse are reported
6. wait for busy worker threads until the deadline; threads still alive are reported

The kernel never calls ``os._exit``. If a worker thread is confirmed stuck, the summary
says so and the bootstrap (``nova.app``) decides; see ADR-0004.

Signals: SIGINT (Ctrl+C), SIGTERM and, on Windows, SIGBREAK (Ctrl+Break) request a
graceful shutdown. After the first Ctrl+C, a second one interrupts immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import FrameType

from nova.core.config import NovaSettings
from nova.core.connectivity import ConnectivityMonitor, ConnectivityState
from nova.core.errors import KernelError, NovaError
from nova.core.events import KERNEL_SOURCE, BusStats, EventBus
from nova.core.health import HealthReport, ServiceState
from nova.core.module import Module
from nova.core.module_manager import ModuleManager, ModuleStatus, StopReport
from nova.core.registry import ServiceRegistry
from nova.core.storage import Storage
from nova.core.tasks import CancellationReport, SupervisorStats, TaskSupervisor, ThreadReport

logger = logging.getLogger("nova.core.kernel")

DRAIN_LIMIT_S = 2.0
MIN_STEP_S = 0.05


@dataclass(frozen=True, slots=True)
class ShutdownSummary:
    reason: str
    duration_s: float
    modules: StopReport
    drained: bool
    connectivity_stopped: bool
    tasks: CancellationReport
    threads: ThreadReport
    events_dropped: int
    deadline_exceeded: bool

    @property
    def clean(self) -> bool:
        return (
            self.modules.ok
            and self.drained
            and self.connectivity_stopped
            and self.tasks.ok
            and self.threads.ok
            and not self.deadline_exceeded
        )

    def lines(self) -> list[str]:
        result = [
            f"Shutdown ({self.reason}) {'clean' if self.clean else 'WITH PROBLEMS'} "
            f"in {self.duration_s:.2f}s; modules stopped: {len(self.modules.stopped)}; "
            f"events dropped: {self.events_dropped}"
        ]
        result += [f"  problem: {p}" for p in self.modules.problems]
        if not self.drained:
            result.append("  problem: queued events were not all handled before the deadline")
        if not self.connectivity_stopped:
            result.append("  problem: the connectivity monitor did not stop in time")
        result += [f"  task refused to stop: {t}" for t in self.tasks.refused]
        result += [f"  task error while stopping: {e}" for e in self.tasks.errors]
        result += [f"  worker thread still running: {t}" for t in self.threads.stuck]
        if self.deadline_exceeded:
            result.append("  problem: the shutdown deadline was reached")
        return result


@dataclass(frozen=True, slots=True)
class KernelDiagnostics:
    running: bool
    modules: tuple[ModuleStatus, ...]
    bus: BusStats
    supervisor: SupervisorStats
    warnings: tuple[str, ...]


class Kernel:
    def __init__(
        self,
        *,
        settings: NovaSettings,
        storage: Storage,
        connectivity: ConnectivityMonitor,
        health: HealthReport,
        modules: Sequence[type[Module]] = (),
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._storage = storage
        self._connectivity = connectivity
        self._health = health
        self._module_classes = tuple(modules)
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutdown_event: asyncio.Event | None = None
        self._shutdown_reason = ""
        self._started = False
        self._stop_lock = asyncio.Lock()
        self._summary: ShutdownSummary | None = None
        self._unsubscribe_connectivity: Callable[[], None] | None = None
        k = settings.kernel
        self.supervisor = TaskSupervisor(max_workers=k.worker_threads, clock=clock)
        self.bus = EventBus(
            self.supervisor,
            queue_size=k.event_queue_size,
            handler_timeout_s=k.handler_timeout_s,
            failure_limit=k.handler_failure_limit,
        )
        self.registry = ServiceRegistry()
        self.modules = ModuleManager(
            self._module_classes,
            settings=k,
            module_config=settings.modules,
            storage=storage,
            bus=self.bus,
            registry=self.registry,
            supervisor=self.supervisor,
            clock=clock,
        )
        self.supervisor.on_failure = self.modules.on_task_failure

    # ------------------------------------------------------------------ state

    @property
    def running(self) -> bool:
        return self._started and self._summary is None

    @property
    def summary(self) -> ShutdownSummary | None:
        return self._summary

    @property
    def shutdown_requested(self) -> bool:
        """True once a shutdown was requested (by a signal, the UI or ``stop()``)."""
        return bool(self._shutdown_reason) or self._summary is not None

    def _bind_loop(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise KernelError("The kernel is already bound to another event loop")
        if self._shutdown_event is None:
            self._shutdown_event = asyncio.Event()
        return self._shutdown_event

    # ------------------------------------------------------------------ start

    async def start(self) -> None:
        if self._started:
            raise KernelError("The kernel was already started")
        self._bind_loop()
        self._started = True
        k = self._settings.kernel
        self.supervisor.start_watchdog(k.loop_lag_warning_ms / 1000)
        self.bus.publish("kernel.starting", source=KERNEL_SOURCE)
        await self.modules.start_all()
        # After modules, so their subscriptions see the first connectivity change.
        self._unsubscribe_connectivity = self._connectivity.subscribe(self._on_connectivity)
        self._connectivity.start()  # no-op (and no traffic) without configured targets
        self._update_health()
        running = sum(1 for s in self.modules.statuses() if s.state.value == "RUNNING")
        self.bus.publish("kernel.started", {"modules_running": running}, source=KERNEL_SOURCE)
        logger.info("Kernel started; modules: %s", self.modules.summary()[1])

    def _on_connectivity(self, state: ConnectivityState) -> None:
        if not self.bus.closed:
            self.bus.publish("connectivity.changed", {"state": state.value}, source=KERNEL_SOURCE)

    def _update_health(self) -> None:
        if self._summary is None:
            self._health.set("kernel", ServiceState.OK, "running")
        elif self._summary.clean:
            self._health.set("kernel", ServiceState.OK, "stopped cleanly")
        else:
            self._health.set(
                "kernel",
                ServiceState.DEGRADED,
                "stopped with problems",
                tuple(self._summary.lines()[1:]),
            )
        healthy, text = self.modules.summary()
        self._health.set("modules", ServiceState.OK if healthy else ServiceState.DEGRADED, text)

    # ------------------------------------------------------------------ shutdown

    def request_shutdown(self, reason: str = "requested") -> None:
        """Ask the kernel to shut down. Safe from any thread and from signal handlers.

        Does no logging and takes no locks itself: the event loop logs the request.
        """
        if not self._shutdown_reason:
            self._shutdown_reason = reason
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError):  # loop closing
            loop.call_soon_threadsafe(self._on_shutdown_request, reason)

    def _on_shutdown_request(self, reason: str) -> None:
        event = self._shutdown_event
        if event is None or event.is_set():
            return
        logger.info("Shutdown requested (%s)", reason)
        event.set()

    async def run_until_shutdown(self) -> ShutdownSummary:
        event = self._bind_loop()
        if self._shutdown_reason:
            event.set()
        await event.wait()
        return await self.stop(self._shutdown_reason or "requested")

    async def stop(self, reason: str = "stop") -> ShutdownSummary:
        async with self._stop_lock:
            if self._summary is not None:
                return self._summary
            self._summary = await self._shutdown(reason)
        self._update_health()
        log = logger.info if self._summary.clean else logger.warning
        for line in self._summary.lines():
            log("%s", line)
        return self._summary

    def _remaining(self, deadline: float) -> float:
        return max(deadline - self._clock(), 0.0)

    async def _shutdown(self, reason: str) -> ShutdownSummary:
        start = self._clock()
        deadline = start + self._settings.kernel.shutdown_timeout_s
        logger.info("Kernel stopping (%s)", reason)
        with contextlib.suppress(NovaError):
            self.bus.publish("kernel.stopping", {"reason": reason}, source=KERNEL_SOURCE)

        modules = await self.modules.stop_all(deadline)
        drained = await self.bus.drain(min(self._remaining(deadline), DRAIN_LIMIT_S))

        if self._unsubscribe_connectivity is not None:
            self._unsubscribe_connectivity()
        connectivity_stopped = True
        try:
            async with asyncio.timeout(max(self._remaining(deadline), MIN_STEP_S)):
                await self._connectivity.stop()
        except TimeoutError:
            connectivity_stopped = False

        await self.bus.close(timeout=min(max(self._remaining(deadline), MIN_STEP_S), 1.0))
        tasks = await self.supervisor.cancel_all(max(self._remaining(deadline), MIN_STEP_S))
        threads = await self.supervisor.wait_for_threads(deadline)
        end = self._clock()
        return ShutdownSummary(
            reason=reason,
            duration_s=end - start,
            modules=modules,
            drained=drained,
            connectivity_stopped=connectivity_stopped,
            tasks=tasks,  # includes any module task that refused earlier
            threads=threads,
            events_dropped=self.bus.stats().dropped,
            # ">=": wait_for_threads() returns exactly at the deadline, and Windows' coarse
            # monotonic clock (~15.6 ms ticks) often reads exactly the deadline value.
            deadline_exceeded=end >= deadline,
        )

    # ------------------------------------------------------------------ signals

    def install_signal_handlers(self) -> Callable[[], None]:
        """Route Ctrl+C / SIGTERM / Ctrl+Break to a graceful shutdown. Main thread only.

        Returns a function that restores the previous handlers.
        """
        self._bind_loop()
        wanted = [signal.SIGINT, signal.SIGTERM]
        sigbreak = getattr(signal, "SIGBREAK", None)  # Windows only
        if sigbreak is not None:
            wanted.append(sigbreak)
        previous: dict[int, object] = {}

        def handler(signum: int, frame: FrameType | None) -> None:
            # Runs between two bytecodes of whatever the main thread was doing, possibly
            # while it holds a lock (e.g. inside logging). So: no logging and no locks
            # here; only hand the work to the event loop.
            if signum == signal.SIGINT:
                # A second Ctrl+C interrupts immediately (KeyboardInterrupt; `nova --run`
                # then ends the process in bounded time with exit code 130).
                signal.signal(signal.SIGINT, signal.default_int_handler)
            self.request_shutdown(f"signal {signal.Signals(signum).name}")

        for sig in wanted:
            previous[sig] = signal.signal(sig, handler)

        def restore() -> None:
            for sig, old in previous.items():
                with contextlib.suppress(ValueError, TypeError, OSError):
                    signal.signal(sig, old)  # pyright: ignore[reportArgumentType]

        return restore

    # ------------------------------------------------------------------ diagnostics

    def diagnostics(self) -> KernelDiagnostics:
        return KernelDiagnostics(
            running=self.running,
            modules=tuple(self.modules.statuses()),
            bus=self.bus.stats(),
            supervisor=self.supervisor.stats(),
            warnings=tuple(self.modules.warnings),
        )

    def busy_threads_blocking_exit(self) -> list[str]:
        """Worker threads that are alive right now and would keep Python from exiting.

        Every busy worker counts, daemon or not: ``concurrent.futures`` joins all executor
        threads at interpreter exit without a timeout. (Workers started from a daemon
        thread, such as the GUI's kernel thread, inherit the daemon flag.)
        """
        return [str(t) for t in self.supervisor.busy_threads()]
