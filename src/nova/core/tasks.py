"""Supervised asyncio tasks and worker threads (see ADR-0004).

Every background task in the kernel and in modules is started through
:class:`TaskSupervisor`, so NOVA always knows what is running, who owns it, and can stop
it within a deadline:

* ``spawn()`` names each task ``nova.<owner>.<name>`` and reports failures (logged, counted,
  and passed to an optional hook so the module manager can apply its restart policy).
* ``cancel_owner()`` / ``cancel_all()`` cancel and wait at most ``timeout`` seconds. A task
  that ignores cancellation is never waited on forever: it is reported as *refused* with
  its owner, age and the source line it is stuck at.
* ``run_blocking()`` runs blocking work on a small bounded thread pool. Python cannot kill a
  thread, so ``wait_for_threads()`` waits until a deadline and then reports the calls whose
  threads are confirmed still alive. Only those can stop the process from exiting; the
  bootstrap decides what to do about them (see ``nova.app``).
* A watchdog measures event-loop lag and warns when something blocks the loop.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import time
from collections.abc import Callable, Coroutine, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from nova.core.errors import KernelError

logger = logging.getLogger("nova.core.tasks")

T = TypeVar("T")
FailureHook = Callable[[str, str, BaseException], None]
Clock = Callable[[], float]

MIN_WAIT_S = 0.01
THREAD_POLL_S = 0.02


@dataclass(frozen=True, slots=True)
class StuckTask:
    name: str
    owner: str
    age_s: float
    location: str

    def __str__(self) -> str:
        return f"{self.name} (owner {self.owner}, running {self.age_s:.1f}s, at {self.location})"


@dataclass(frozen=True, slots=True)
class CancellationReport:
    stopped: int = 0
    refused: tuple[StuckTask, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.refused

    def merge(self, other: CancellationReport) -> CancellationReport:
        return CancellationReport(
            self.stopped + other.stopped,
            self.refused + other.refused,
            self.errors + other.errors,
        )


@dataclass(frozen=True, slots=True)
class StuckThread:
    thread_name: str
    owner: str
    call_name: str
    age_s: float
    daemon: bool

    def __str__(self) -> str:
        return (
            f"thread {self.thread_name} running {self.owner}.{self.call_name} for {self.age_s:.1f}s"
        )


@dataclass(frozen=True, slots=True)
class ThreadReport:
    stuck: tuple[StuckThread, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.stuck

    @property
    def blocks_exit(self) -> bool:
        """True if a worker thread is still alive: Python would wait for it at exit.

        Daemon or not: ``concurrent.futures`` joins every executor thread at exit.
        """
        return bool(self.stuck)


@dataclass(frozen=True, slots=True)
class SupervisorStats:
    active_tasks: int
    task_failures: int
    busy_threads: int
    max_workers: int
    max_loop_lag_ms: float
    loop_lag_warnings: int


@dataclass(frozen=True, slots=True)
class _TaskInfo:
    owner: str
    name: str
    started: float


@dataclass(frozen=True, slots=True)
class _BusyCall:
    owner: str
    name: str
    started: float
    thread: threading.Thread


def task_location(task: asyncio.Task[Any]) -> str:
    """Where a suspended task is waiting: ``file.py:line in function`` (innermost frame)."""
    try:
        frames = task.get_stack()
    except Exception:  # pragma: no cover - defensive
        return "unknown"
    if not frames:
        return "unknown"
    code = frames[-1].f_code
    return f"{Path(code.co_filename).name}:{frames[-1].f_lineno} in {code.co_name}"


class TaskSupervisor:
    def __init__(
        self,
        *,
        max_workers: int = 4,
        clock: Clock = time.monotonic,
        on_failure: FailureHook | None = None,
    ) -> None:
        self._max_workers = max_workers
        self._clock = clock
        self.on_failure = on_failure
        self._tasks: dict[asyncio.Task[Any], _TaskInfo] = {}
        self._closing = False
        self._executor: ThreadPoolExecutor | None = None
        self._busy: dict[int, _BusyCall] = {}
        self._busy_lock = threading.Lock()
        self._call_ids = itertools.count()
        self._failures = 0
        self._max_lag_s = 0.0
        self._lag_warnings = 0

    # ------------------------------------------------------------------ tasks

    @property
    def closing(self) -> bool:
        return self._closing

    def spawn(self, coro: Coroutine[Any, Any, T], *, owner: str, name: str) -> asyncio.Task[T]:
        """Start a supervised task on the running loop."""
        if self._closing:
            coro.close()
            raise KernelError(f"Cannot start task '{owner}.{name}'", detail="NOVA is shutting down")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            raise
        task = loop.create_task(coro, name=f"nova.{owner}.{name}")
        self._tasks[task] = _TaskInfo(owner, name, self._clock())
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        info = self._tasks.pop(task, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        self._failures += 1
        logger.error("Task %s failed", task.get_name(), exc_info=exc)
        if self.on_failure is not None and info is not None:
            try:
                self.on_failure(info.owner, info.name, exc)
            except Exception:
                logger.exception("The task failure handler itself failed")

    def tasks(self, owner: str | None = None) -> list[asyncio.Task[Any]]:
        return [t for t, i in self._tasks.items() if owner is None or i.owner == owner]

    async def cancel_owner(self, owner: str, timeout: float) -> CancellationReport:
        return await self._cancel(self.tasks(owner), timeout)

    async def cancel_all(self, timeout: float) -> CancellationReport:
        """Refuse new work, then cancel every supervised task (bounded by ``timeout``)."""
        self._closing = True
        return await self._cancel(self.tasks(), timeout)

    async def _cancel(
        self, tasks: Iterable[asyncio.Task[Any]], timeout: float
    ) -> CancellationReport:
        current = asyncio.current_task()
        targets = [t for t in tasks if t is not current and not t.done()]
        if not targets:
            return CancellationReport()
        infos = {t: self._tasks.get(t) for t in targets}
        for task in targets:
            task.cancel()
        done, pending = await asyncio.wait(targets, timeout=max(timeout, MIN_WAIT_S))
        stopped = 0
        errors: list[str] = []
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                errors.append(f"{task.get_name()}: {type(task.exception()).__name__}")
            else:
                stopped += 1
        now = self._clock()
        refused: list[StuckTask] = []
        for task in sorted(pending, key=lambda t: t.get_name()):
            info = infos.get(task)
            stuck = StuckTask(
                task.get_name(),
                info.owner if info else "?",
                now - info.started if info else 0.0,
                task_location(task),
            )
            logger.error("Task refused to stop: %s", stuck)
            refused.append(stuck)
        return CancellationReport(stopped, tuple(refused), tuple(errors))

    # ------------------------------------------------------------------ threads

    async def run_blocking(self, func: Callable[..., T], /, *args: Any, owner: str, name: str) -> T:
        """Run blocking work on the bounded worker pool without blocking the event loop."""
        if self._closing:
            raise KernelError(
                f"Cannot start blocking call '{owner}.{name}'", detail="NOVA is shutting down"
            )
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix="nova-worker"
            )
        call_id = next(self._call_ids)

        def call() -> T:
            with self._busy_lock:
                self._busy[call_id] = _BusyCall(
                    owner, name, self._clock(), threading.current_thread()
                )
            try:
                return func(*args)
            finally:
                with self._busy_lock:
                    self._busy.pop(call_id, None)

        return await asyncio.get_running_loop().run_in_executor(self._executor, call)

    def busy_threads(self) -> list[StuckThread]:
        now = self._clock()
        with self._busy_lock:
            calls = list(self._busy.values())
        return [
            StuckThread(c.thread.name, c.owner, c.name, now - c.started, c.thread.daemon)
            for c in calls
            if c.thread.is_alive()
        ]

    async def wait_for_threads(self, deadline: float) -> ThreadReport:
        """Stop the pool and wait (until ``deadline`` on this clock) for busy worker threads.

        Queued calls that have not started are cancelled. Returns the calls whose threads
        are confirmed still alive at the deadline.
        """
        self._closing = True
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
        while self.busy_threads() and self._clock() < deadline:
            await asyncio.sleep(THREAD_POLL_S)
        stuck = tuple(self.busy_threads())
        for thread in stuck:
            logger.error("Worker thread did not finish before the deadline: %s", thread)
        return ThreadReport(stuck)

    # ------------------------------------------------------------------ watchdog

    def start_watchdog(self, threshold_s: float, interval_s: float = 0.25) -> asyncio.Task[None]:
        return self.spawn(self._watch(threshold_s, interval_s), owner="kernel", name="watchdog")

    async def _watch(self, threshold_s: float, interval_s: float) -> None:
        while True:
            start = time.monotonic()
            await asyncio.sleep(interval_s)
            self.record_lag(time.monotonic() - start - interval_s, threshold_s)

    def record_lag(self, lag_s: float, threshold_s: float) -> None:
        self._max_lag_s = max(self._max_lag_s, lag_s)
        if lag_s > threshold_s:
            self._lag_warnings += 1
            logger.warning(
                "The event loop was blocked for %.0f ms; slow work belongs in run_blocking()",
                lag_s * 1000,
            )

    def stats(self) -> SupervisorStats:
        with self._busy_lock:
            busy = len(self._busy)
        return SupervisorStats(
            active_tasks=len(self._tasks),
            task_failures=self._failures,
            busy_threads=busy,
            max_workers=self._max_workers,
            max_loop_lag_ms=round(self._max_lag_s * 1000, 1),
            loop_lag_warnings=self._lag_warnings,
        )
