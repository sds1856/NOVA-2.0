"""The resource governor (M8.3): slots, pressure thresholds with a fake sampler, and no
sampling while idle."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Iterable

import pytest

from nova.core.config import ResourcesSettings
from nova.core.tasks import TaskSupervisor
from nova.platform.resources import (
    CALM_SAMPLES,
    SUSTAINED_SAMPLES,
    PsutilSampler,
    ResourceGovernor,
    ResourceStatus,
    Sample,
    SlotKind,
    SlotRefusedError,
)

SETTINGS = ResourcesSettings()  # min_free_ram_mb 2048, pressure_cpu_percent 85, max_queued 4


class FakeSampler:
    def __init__(self, cpu: float = 10.0, free_mb: int = 8000, cores: int = 8) -> None:
        self.cpu = cpu
        self.free_mb = free_mb
        self.cores = cores
        self.calls: list[tuple[int, ...]] = []

    def sample(self, pids: Iterable[int]) -> Sample:
        self.calls.append(tuple(sorted(pids)))
        return Sample(self.cpu, self.free_mb, 16000)

    def cpu_cores(self) -> int:
        return self.cores


def calm(cpu: float = 10.0, free_mb: int = 8000) -> Sample:
    return Sample(cpu, free_mb, 16000)


async def wait_until(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


# ---------------------------------------------------------------------------- pressure


class TestPressure:
    def test_starts_calm_and_idle(self) -> None:
        status = ResourceGovernor(SETTINGS, FakeSampler()).status()
        assert not status.pressure
        assert not status.sampling
        assert status.last is None
        assert status.summary().startswith("idle:")

    def test_low_memory_is_pressure_at_once(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        status = gov.observe(calm(free_mb=2047))
        assert status.pressure
        assert status.reasons == ("free memory 2047 MB is below 2048 MB",)
        assert "optional features paused" in status.summary()

    def test_memory_exactly_at_the_threshold_is_not_pressure(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        assert not gov.observe(calm(free_mb=2048)).pressure

    def test_cpu_must_stay_high_for_several_readings(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        for _ in range(SUSTAINED_SAMPLES - 1):
            assert not gov.observe(calm(cpu=85)).pressure
        status = gov.observe(calm(cpu=99))
        assert status.pressure
        assert "CPU at or above 85 %" in status.reasons[0]

    def test_a_cpu_dip_restarts_the_count(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        for _ in range(SUSTAINED_SAMPLES - 1):
            gov.observe(calm(cpu=95))
        gov.observe(calm(cpu=84.9))
        for _ in range(SUSTAINED_SAMPLES - 1):
            assert not gov.observe(calm(cpu=95)).pressure

    def test_pressure_ends_only_after_calm_readings(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        gov.observe(calm(free_mb=100))
        for _ in range(CALM_SAMPLES - 1):
            assert gov.observe(calm()).pressure
        assert not gov.observe(calm()).pressure

    def test_a_high_reading_while_recovering_restarts_the_calm_count(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        gov.observe(calm(free_mb=100))
        for _ in range(CALM_SAMPLES - 1):
            gov.observe(calm())
        gov.observe(calm(cpu=90))  # not sustained, but not calm either
        for _ in range(CALM_SAMPLES - 1):
            assert gov.observe(calm()).pressure
        assert not gov.observe(calm()).pressure

    def test_thresholds_come_from_config(self) -> None:
        settings = ResourcesSettings(min_free_ram_mb=4096, pressure_cpu_percent=50)
        gov = ResourceGovernor(settings, FakeSampler())
        assert gov.observe(calm(free_mb=4000)).pressure
        gov2 = ResourceGovernor(settings, FakeSampler())
        statuses = [gov2.observe(calm(cpu=50)) for _ in range(SUSTAINED_SAMPLES)]
        assert statuses[-1].pressure

    def test_listeners_hear_every_change_and_a_failing_one_is_contained(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        seen: list[ResourceStatus] = []

        def broken(_: ResourceStatus) -> None:
            raise RuntimeError("listener bug")

        gov.add_listener(broken)
        gov.add_listener(seen.append)
        gov.observe(calm(free_mb=10))
        assert seen
        assert seen[-1].pressure

    def test_memory_hint(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        assert gov.memory_hint(5120) is None  # no reading: no guess
        gov.observe(calm(free_mb=4096))
        assert gov.memory_hint(4096) is None
        assert gov.memory_hint(5120) == (
            "this model needs about 5.0 GB of memory; only 4.0 GB is free"
        )

    def test_llm_threads_are_capped_at_the_cores(self) -> None:
        assert ResourceGovernor(SETTINGS, FakeSampler(cores=2)).llm_threads() == 2
        assert ResourceGovernor(SETTINGS, FakeSampler(cores=16)).llm_threads() == 4
        big = ResourcesSettings(llm_threads=12)
        assert ResourceGovernor(big, FakeSampler(cores=16)).llm_threads() == 12


# ---------------------------------------------------------------------------- sampling


class TestSamplingOnlyWhileAWorkerRuns:
    async def test_idle_governor_runs_no_task_and_reads_nothing(self) -> None:
        sampler = FakeSampler()
        supervisor = TaskSupervisor()
        gov = ResourceGovernor(SETTINGS, sampler, interval_s=0.001)
        gov.bind(supervisor)
        await asyncio.sleep(0.05)
        async with gov.slot(SlotKind.LLM, "chat"):  # a cloud or queued job is no worker
            await asyncio.sleep(0.02)
        assert sampler.calls == []
        assert gov.samples_taken == 0
        assert supervisor.tasks(owner="resources") == []
        assert not gov.sampling

    async def test_sampling_runs_while_a_worker_runs_and_stops_after(self) -> None:
        sampler = FakeSampler()
        supervisor = TaskSupervisor()
        gov = ResourceGovernor(SETTINGS, sampler, interval_s=0.001)
        gov.bind(supervisor)
        gov.worker_started(4321)
        assert gov.sampling
        await wait_until(lambda: len(sampler.calls) >= 3)
        assert set(sampler.calls) == {(4321,)}
        assert "watching 1 local AI worker" in gov.status().summary()

        gov.worker_stopped(4321)
        await asyncio.sleep(0.02)
        assert not gov.sampling
        count = len(sampler.calls)
        await asyncio.sleep(0.05)
        assert len(sampler.calls) == count  # nothing read once the worker is gone
        assert supervisor.tasks(owner="resources") == []
        assert gov.status().last is None

    async def test_two_workers_share_one_task(self) -> None:
        sampler = FakeSampler()
        supervisor = TaskSupervisor()
        gov = ResourceGovernor(SETTINGS, sampler, interval_s=0.001)
        gov.bind(supervisor)
        gov.worker_started(10)
        gov.worker_started(11)
        assert len(supervisor.tasks(owner="resources")) == 1
        await wait_until(lambda: (10, 11) in sampler.calls)
        gov.worker_stopped(10)
        assert gov.sampling  # one worker still runs
        gov.worker_stopped(11)
        await asyncio.sleep(0.01)
        assert not gov.sampling

    async def test_stopping_the_last_worker_clears_pressure(self) -> None:
        sampler = FakeSampler(free_mb=100)
        gov = ResourceGovernor(SETTINGS, sampler, interval_s=0.001)
        gov.bind(TaskSupervisor())
        gov.worker_started(7)
        await wait_until(lambda: gov.pressure)
        gov.worker_stopped(7)
        assert not gov.pressure
        assert gov.status().summary().startswith("idle:")

    async def test_a_failing_reading_is_logged_and_sampling_continues(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class Flaky(FakeSampler):
            def sample(self, pids: Iterable[int]) -> Sample:
                result = super().sample(pids)
                if len(self.calls) == 1:
                    raise OSError("counter unavailable")
                return result

        sampler = Flaky()
        gov = ResourceGovernor(SETTINGS, sampler, interval_s=0.001)
        gov.bind(TaskSupervisor())
        gov.worker_started(7)
        await wait_until(lambda: gov.samples_taken >= 2)
        gov.worker_stopped(7)
        assert "Reading CPU and memory failed" in caplog.text

    def test_watching_needs_a_sampler_and_a_supervisor(self) -> None:
        with pytest.raises(RuntimeError, match="not ready"):
            ResourceGovernor(SETTINGS, FakeSampler()).worker_started(1)
        gov = ResourceGovernor(SETTINGS, None)
        gov.bind(TaskSupervisor())
        with pytest.raises(RuntimeError, match="not ready"):
            gov.worker_started(1)
        with pytest.raises(ValueError, match="process id"):
            ResourceGovernor(SETTINGS, FakeSampler()).worker_started(0)


class TestPsutilSampler:
    def test_creating_it_reads_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import psutil

        calls: list[str] = []

        def counting(interval: float | None = None) -> float:
            calls.append("cpu")
            return 0.0

        monkeypatch.setattr(psutil, "cpu_percent", counting)
        PsutilSampler()
        assert calls == []

    def test_reads_the_system_and_this_process(self) -> None:
        sampler = PsutilSampler()
        sample = sampler.sample([os.getpid()])
        assert 0.0 <= sample.cpu_percent <= 100.0
        assert 0 < sample.available_ram_mb <= sample.total_ram_mb
        assert [p.pid for p in sample.processes] == [os.getpid()]
        assert sample.processes[0].rss_mb > 0
        assert sampler.cpu_cores() >= 1

    def test_an_ended_process_is_left_out(self) -> None:
        sampler = PsutilSampler()
        sample = sampler.sample([2**22 + 12345])  # beyond any real pid
        assert sample.processes == ()


# ---------------------------------------------------------------------------- slots


class TestSlots:
    async def test_one_job_at_a_time_in_order(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        order: list[str] = []
        release = asyncio.Event()

        async def job(name: str, wait: bool = False) -> None:
            async with gov.slot(SlotKind.LLM, name):
                order.append(f"{name}+")
                if wait:
                    await release.wait()
                order.append(f"{name}-")

        first = asyncio.create_task(job("a", wait=True))
        await asyncio.sleep(0)
        rest = [asyncio.create_task(job(n)) for n in ("b", "c")]
        await asyncio.sleep(0.01)
        status = gov.status()
        assert status.busy == (SlotKind.LLM,)
        assert status.queued == 2
        release.set()
        await asyncio.gather(first, *rest)
        assert order == ["a+", "a-", "b+", "b-", "c+", "c-"]
        assert gov.status().busy == ()
        assert gov.status().queued == 0

    async def test_kinds_do_not_block_each_other(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        async with gov.slot(SlotKind.LLM, "chat"), gov.slot(SlotKind.STT, "dictation"):
            assert set(gov.status().busy) == {SlotKind.LLM, SlotKind.STT}

    async def test_a_full_queue_is_refused_politely(self) -> None:
        gov = ResourceGovernor(ResourcesSettings(max_queued=1), FakeSampler())
        hold = asyncio.Event()

        async def job(name: str) -> None:
            async with gov.slot(SlotKind.LLM, name):
                await hold.wait()

        tasks = [asyncio.create_task(job("a")), asyncio.create_task(job("b"))]
        await asyncio.sleep(0.01)
        with pytest.raises(SlotRefusedError) as refused:
            async with gov.slot(SlotKind.LLM, "c"):
                pytest.fail("must not run")
        assert refused.value.message == (
            "NOVA is busy: the local AI model is in use and 1 request is already waiting. "
            "Please try again when it has finished."
        )
        hold.set()
        await asyncio.gather(*tasks)

    async def test_max_queued_zero_refuses_whenever_busy(self) -> None:
        gov = ResourceGovernor(ResourcesSettings(max_queued=0), FakeSampler())
        async with gov.slot(SlotKind.OCR, "screen"):
            with pytest.raises(SlotRefusedError, match="text recognition is in use"):
                async with gov.slot(SlotKind.OCR, "again"):
                    pass
        async with gov.slot(SlotKind.OCR, "free again"):
            pass

    async def test_a_cancelled_waiter_leaves_the_queue(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        hold = asyncio.Event()
        ran: list[str] = []

        async def job(name: str) -> None:
            async with gov.slot(SlotKind.LLM, name):
                ran.append(name)
                await hold.wait()

        a = asyncio.create_task(job("a"))
        await asyncio.sleep(0)
        b = asyncio.create_task(job("b"))
        c = asyncio.create_task(job("c"))
        await asyncio.sleep(0.01)
        b.cancel()
        await asyncio.sleep(0.01)
        assert gov.status().queued == 1
        hold.set()
        await asyncio.gather(a, c)
        assert b.cancelled()
        assert ran == ["a", "c"]
        assert gov.status().busy == ()

    async def test_cancelled_just_as_the_slot_is_handed_over(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        hold = asyncio.Event()
        waiting: list[asyncio.Task[None]] = []

        async def holder() -> None:
            async with gov.slot(SlotKind.LLM, "a"):
                await hold.wait()
            # The slot was just handed to b's waiting future; b has not resumed yet.
            waiting[0].cancel()

        async def wanted() -> None:
            async with gov.slot(SlotKind.LLM, "b"):
                pytest.fail("a cancelled job must not run")

        a = asyncio.create_task(holder())
        await asyncio.sleep(0)
        waiting.append(asyncio.create_task(wanted()))
        await asyncio.sleep(0.01)
        assert gov.status().queued == 1
        hold.set()
        await a
        with pytest.raises(asyncio.CancelledError):
            await waiting[0]
        assert gov.status().busy == ()  # the slot was given back, not leaked
        async with gov.slot(SlotKind.LLM, "c"):
            pass

    async def test_the_slot_is_released_when_the_job_fails(self) -> None:
        gov = ResourceGovernor(SETTINGS, FakeSampler())
        with pytest.raises(ZeroDivisionError):
            async with gov.slot(SlotKind.LLM, "a"):
                _ = 1 / 0
        assert gov.status().busy == ()
