"""The resource governor (F3, M8.3): inference slots and memory and CPU pressure.

**Sampling only while a worker is active.** CPU and memory are read (through psutil,
BSD-3-Clause) every :data:`SAMPLE_INTERVAL_S` seconds, and only while at least one local AI
worker process is registered with :meth:`ResourceGovernor.worker_started`. With no worker,
no task runs and nothing is read, so an idle NOVA spends no CPU here. Readings stay in
memory: they are never stored, logged as a series or sent anywhere.

**Slots.** At most one job of each kind (an LLM generation, a speech-to-text job, an OCR
job) runs at a time. Further requests wait in order, up to ``[resources] max_queued``;
one more is refused with :class:`SlotRefusedError`, a polite message the user can act on.

**Pressure.** Free memory below ``min_free_ram_mb``, or CPU at or above
``pressure_cpu_percent`` for :data:`SUSTAINED_SAMPLES` readings in a row, puts NOVA under
pressure. It ends only after :data:`CALM_SAMPLES` calm readings in a row, so the state
does not flicker. Optional features listen for it and pause; the status panel shows it.

The governor lives on the kernel's event loop: call it from that loop only.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections import deque
from collections.abc import AsyncGenerator, Callable, Coroutine, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

import psutil

from nova.core.config import ResourcesSettings
from nova.core.errors import NovaError

logger = logging.getLogger(__name__)

SAMPLE_INTERVAL_S = 2.0
SUSTAINED_SAMPLES = 3  # CPU readings in a row at or above the threshold: pressure
CALM_SAMPLES = 3  # calm readings in a row before pressure ends
_MB = 1024 * 1024


class SlotKind(StrEnum):
    LLM = "llm"
    STT = "stt"
    OCR = "ocr"


SLOT_LABELS = {
    SlotKind.LLM: "the local AI model",
    SlotKind.STT: "speech recognition",
    SlotKind.OCR: "text recognition",
}


class SlotRefusedError(NovaError):
    """Too many requests are already waiting for a slot."""


@dataclass(frozen=True, slots=True)
class ProcessSample:
    pid: int
    cpu_percent: float
    rss_mb: int


@dataclass(frozen=True, slots=True)
class Sample:
    cpu_percent: float  # whole system, 0-100
    available_ram_mb: int
    total_ram_mb: int
    processes: tuple[ProcessSample, ...] = ()


class Sampler(Protocol):
    def sample(self, pids: Iterable[int]) -> Sample: ...

    def cpu_cores(self) -> int: ...


class Spawner(Protocol):
    """The kernel's task supervisor (``nova.core.tasks.TaskSupervisor``)."""

    def spawn(
        self, coro: Coroutine[Any, Any, None], *, owner: str, name: str
    ) -> asyncio.Task[None]: ...


class PsutilSampler:
    """Reads the system and the given processes. A process that has ended, or that
    cannot be read, is left out of the sample."""

    def __init__(self) -> None:
        self._procs: dict[int, psutil.Process] = {}
        self._started = False  # nothing is read until the first sample

    def sample(self, pids: Iterable[int]) -> Sample:
        if not self._started:
            psutil.cpu_percent(interval=None)  # the first call only starts the measurement
            self._started = True
        wanted = set(pids)
        for pid in list(self._procs):
            if pid not in wanted:
                del self._procs[pid]
        processes: list[ProcessSample] = []
        for pid in sorted(wanted):
            try:
                proc = self._procs.get(pid)
                if proc is None:
                    proc = self._procs[pid] = psutil.Process(pid)
                    proc.cpu_percent(interval=None)
                with proc.oneshot():
                    processes.append(
                        ProcessSample(
                            pid, proc.cpu_percent(interval=None), proc.memory_info().rss // _MB
                        )
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                self._procs.pop(pid, None)
        memory = psutil.virtual_memory()
        return Sample(
            cpu_percent=psutil.cpu_percent(interval=None),
            available_ram_mb=memory.available // _MB,
            total_ram_mb=memory.total // _MB,
            processes=tuple(processes),
        )

    def cpu_cores(self) -> int:
        return psutil.cpu_count(logical=False) or os.cpu_count() or 1


@dataclass(frozen=True, slots=True)
class ResourceStatus:
    sampling: bool
    pressure: bool
    reasons: tuple[str, ...]
    workers: int
    last: Sample | None
    busy: tuple[SlotKind, ...]
    queued: int

    def summary(self) -> str:
        if self.pressure:
            return "under pressure: " + "; ".join(self.reasons) + "; optional features paused"
        if not self.sampling:
            return "idle: CPU and memory are read only while a local AI worker runs"
        last = self.last
        reading = (
            f"CPU {last.cpu_percent:.0f} %, {last.available_ram_mb} MB free"
            if last is not None
            else "first reading pending"
        )
        noun = "worker" if self.workers == 1 else "workers"
        return f"watching {self.workers} local AI {noun}: {reading}"


StatusListener = Callable[[ResourceStatus], None]


@dataclass(slots=True)
class _Slot:
    holder: str | None = None
    waiters: deque[tuple[asyncio.Future[None], str]] | None = None

    def queue(self) -> deque[tuple[asyncio.Future[None], str]]:
        if self.waiters is None:
            self.waiters = deque()
        return self.waiters


class ResourceGovernor:
    def __init__(
        self,
        settings: ResourcesSettings,
        sampler: Sampler | None = None,
        *,
        interval_s: float = SAMPLE_INTERVAL_S,
    ) -> None:
        self._settings = settings
        self._sampler = sampler
        self._interval_s = interval_s
        self._spawner: Spawner | None = None
        self._workers: set[int] = set()
        self._task: asyncio.Task[None] | None = None
        self._slots = {kind: _Slot() for kind in SlotKind}
        self._last: Sample | None = None
        self._pressure = False
        self._reasons: tuple[str, ...] = ()
        self._cpu_high = 0
        self._calm = 0
        self._listeners: list[StatusListener] = []
        self._samples_taken = 0

    # ------------------------------------------------------------------ wiring

    def bind(self, spawner: Spawner) -> None:
        """Give the governor the kernel's task supervisor, which runs the sampling task."""
        self._spawner = spawner

    def add_listener(self, listener: StatusListener) -> None:
        self._listeners.append(listener)

    @property
    def settings(self) -> ResourcesSettings:
        return self._settings

    @property
    def samples_taken(self) -> int:
        return self._samples_taken

    @property
    def sampling(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def pressure(self) -> bool:
        return self._pressure

    def status(self) -> ResourceStatus:
        busy = tuple(kind for kind, slot in self._slots.items() if slot.holder is not None)
        queued = sum(len(slot.waiters or ()) for slot in self._slots.values())
        return ResourceStatus(
            sampling=self.sampling,
            pressure=self._pressure,
            reasons=self._reasons,
            workers=len(self._workers),
            last=self._last,
            busy=busy,
            queued=queued,
        )

    def llm_threads(self) -> int:
        """``[resources] llm_threads``, capped at the number of CPU cores."""
        cores = self._sampler.cpu_cores() if self._sampler is not None else os.cpu_count() or 1
        return max(1, min(self._settings.llm_threads, cores))

    # ------------------------------------------------------------------ workers

    def worker_started(self, pid: int) -> None:
        """A local AI worker process is running: sampling starts (if it had not)."""
        if pid <= 0:
            raise ValueError("a worker needs a real process id")
        if self._sampler is None or self._spawner is None:
            raise RuntimeError("the resource governor is not ready to watch workers")
        self._workers.add(pid)
        if not self.sampling:
            self._task = self._spawner.spawn(self._run(), owner="resources", name="sample")
            self._notify()

    def worker_stopped(self, pid: int) -> None:
        """The worker has ended. With no worker left, sampling stops and the pressure
        state is cleared: nothing is known about it until a worker runs again."""
        self._workers.discard(pid)
        if self._workers:
            return
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
        self._last = None
        self._cpu_high = self._calm = 0
        self._set_pressure(False, ())

    async def _run(self) -> None:
        sampler = self._sampler
        if sampler is None:  # checked in worker_started
            return
        while self._workers:
            try:
                sample = sampler.sample(self._workers)
            except Exception:
                logger.exception("Reading CPU and memory failed; trying again later")
            else:
                self.observe(sample)
            await asyncio.sleep(self._interval_s)

    # ------------------------------------------------------------------ pressure

    def observe(self, sample: Sample) -> ResourceStatus:
        """Take one reading into account and return the new status."""
        self._samples_taken += 1
        self._last = sample
        settings = self._settings
        low_ram = sample.available_ram_mb < settings.min_free_ram_mb
        high_cpu = sample.cpu_percent >= settings.pressure_cpu_percent
        self._cpu_high = self._cpu_high + 1 if high_cpu else 0
        reasons: list[str] = []
        if low_ram:
            reasons.append(
                f"free memory {sample.available_ram_mb} MB is below {settings.min_free_ram_mb} MB"
            )
        if self._cpu_high >= SUSTAINED_SAMPLES:
            reasons.append(
                f"CPU at or above {settings.pressure_cpu_percent} % for "
                f"{self._cpu_high} readings in a row"
            )
        if reasons:
            self._calm = 0
            self._set_pressure(True, tuple(reasons))
        elif self._pressure:
            self._calm = 0 if high_cpu else self._calm + 1
            if self._calm >= CALM_SAMPLES:
                self._set_pressure(False, ())
            else:
                self._notify()
        else:
            self._notify()
        return self.status()

    def memory_hint(self, needed_mb: int) -> str | None:
        """For the Brain's model choice: a warning when a model needing ``needed_mb``
        would not fit in free memory, or None. Uses the latest reading only; with no
        worker running there is none, and the answer is None."""
        last = self._last
        if last is None or needed_mb <= last.available_ram_mb:
            return None
        return (
            f"this model needs about {_gb(needed_mb)} of memory; "
            f"only {_gb(last.available_ram_mb)} is free"
        )

    def _set_pressure(self, pressure: bool, reasons: tuple[str, ...]) -> None:
        changed = pressure != self._pressure
        self._pressure, self._reasons = pressure, reasons
        if changed:
            if pressure:
                logger.warning("Resources under pressure: %s", "; ".join(reasons))
            else:
                logger.info("Resource pressure has ended")
        self._notify()

    def _notify(self) -> None:
        status = self.status()
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception:
                logger.exception("A resource status listener failed")

    # ------------------------------------------------------------------ slots

    @contextlib.asynccontextmanager
    async def slot(self, kind: SlotKind, label: str) -> AsyncGenerator[None]:
        """Hold the one slot of ``kind`` for the body. Waits in order while it is busy;
        raises :class:`SlotRefusedError` when ``max_queued`` requests are already waiting."""
        await self._acquire(kind, label)
        try:
            yield
        finally:
            self._release(kind)

    async def _acquire(self, kind: SlotKind, label: str) -> None:
        slot = self._slots[kind]
        waiters = slot.queue()
        if slot.holder is None and not waiters:
            slot.holder = label
            self._notify()
            return
        limit = self._settings.max_queued
        if len(waiters) >= limit:
            noun = "request is" if limit == 1 else "requests are"
            raise SlotRefusedError(
                f"NOVA is busy: {SLOT_LABELS[kind]} is in use and {len(waiters)} {noun} "
                "already waiting. Please try again when it has finished."
                if limit
                else f"NOVA is busy: {SLOT_LABELS[kind]} is in use. Please try again when "
                "it has finished.",
                detail=f"{kind.value} slot full",
            )
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiters.append((future, label))
        self._notify()
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self._release(kind)  # the slot was handed over just as the wait ended
            else:
                with contextlib.suppress(ValueError):
                    waiters.remove((future, label))
                self._notify()
            raise

    def _release(self, kind: SlotKind) -> None:
        slot = self._slots[kind]
        waiters = slot.queue()
        while waiters:
            future, label = waiters.popleft()
            if not future.done():
                slot.holder = label
                future.set_result(None)
                self._notify()
                return
        slot.holder = None
        self._notify()


def _gb(mb: int) -> str:
    return f"{mb / 1024:.1f} GB"
