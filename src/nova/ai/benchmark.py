"""The local AI benchmark (plan section 8): facts for the owner's choice of default model.

**No default model is chosen here or anywhere in code.** The report presents numbers and
a short, unscored quality sample; the owner decides after reading it.

One run measures one model in one NOVA process:

* ``cold``: the first load in a fresh process (the script restarts NOVA for each of the
  3 repetitions), then one generation of the short English prompt, then the unload.
  The load time runs from the request to "ready" and includes the SHA-256 check of the
  server, its DLLs and the model at start (S16); that check is also timed on its own
  afterwards, so it can be told apart.
* ``warm``: the model is loaded (not measured) and warmed with one discarded generation;
  then each prompt is generated ``reps`` times (5 by default).

Every generation uses temperature 0, a fixed seed, ``max_tokens`` 256 and no prompt
cache. Tokens per second and token counts come from the local server's own timings. While a
generation runs, the worker's and NOVA's memory and CPU are sampled, and the event
loop's lag is measured in this process (the CLI has no window, so this is the lag a busy
worker causes for NOVA's loop, not a measurement of the Qt UI).

Records are plain JSON (one file per run); :func:`build_report` turns all of them into
``bench-m8-report.md`` with the median and range (min-max) of each figure.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import statistics
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nova.ai.providers.chat_completions import local_measured_chat, local_token_count
from nova.ai.providers.local import LocalServer
from nova.ai.types import ChatMessage, Role
from nova.core.errors import NovaError
from nova.platform.processes import Spawner, verify_pinned
from nova.platform.resources import PsutilSampler, Sample

PROMPT_FILES = ("short_en", "long_en", "short_hi", "short_hinglish")
SEED = 42
MAX_TOKENS = 256
COLD_PROMPT = "short_en"
SAMPLE_INTERVAL_S = 0.2
LAG_TICK_S = 0.05

Record = dict[str, Any]


@dataclass(frozen=True, slots=True)
class BenchPrompt:
    name: str
    text: str = field(repr=False)


def load_prompts(folder: Path) -> list[BenchPrompt]:
    """The committed prompt files (``tests/fixtures/bench/<name>.txt``)."""
    prompts: list[BenchPrompt] = []
    for name in PROMPT_FILES:
        text = (folder / f"{name}.txt").read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"the benchmark prompt {name} is empty")
        prompts.append(BenchPrompt(name, text))
    return prompts


# ---------------------------------------------------------------------- measuring


class LoopLag:
    """How late this event loop wakes up while something else runs."""

    def __init__(self, tick_s: float = LAG_TICK_S) -> None:
        self._tick = tick_s
        self.lags_ms: list[float] = []

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            planned = loop.time() + self._tick
            await asyncio.sleep(self._tick)
            self.lags_ms.append(max(0.0, (loop.time() - planned) * 1000))


class ResourceTrace:
    """Samples the worker, NOVA's own process and the system while it runs."""

    def __init__(
        self,
        worker_pid: int,
        sampler: PsutilSampler | None = None,
        interval_s: float = SAMPLE_INTERVAL_S,
    ) -> None:
        self._sampler = sampler or PsutilSampler()
        self._pids = (worker_pid, os.getpid())
        self._worker = worker_pid
        self._interval = interval_s
        self.samples: list[Sample] = []

    def take(self) -> Sample:
        sample = self._sampler.sample(self._pids)
        self.samples.append(sample)
        return sample

    async def run(self) -> None:
        while True:
            await asyncio.to_thread(self.take)
            await asyncio.sleep(self._interval)

    def summary(self) -> Record:
        worker = [p for s in self.samples for p in s.processes if p.pid == self._worker]
        nova = [p for s in self.samples for p in s.processes if p.pid != self._worker]
        rss = [p.rss_mb for p in worker]
        steady = rss[len(rss) // 2 :] or rss
        totals = [sum(p.rss_mb for p in s.processes) for s in self.samples if s.processes]
        return {
            "worker_rss_peak_mb": max(rss, default=None),
            "worker_rss_steady_mb": round(statistics.median(steady)) if steady else None,
            "nova_rss_mb": max((p.rss_mb for p in nova), default=None),
            "total_rss_peak_mb": max(totals, default=None),
            "worker_cpu_percent": _mean(p.cpu_percent for p in worker[1:]),
            "system_cpu_percent": _mean(s.cpu_percent for s in self.samples[1:]),
        }


def _mean(values: Iterable[float]) -> float | None:
    found = list(values)
    return round(statistics.fmean(found), 1) if found else None


@contextlib.asynccontextmanager
async def _watching(
    spawner: Spawner, worker_pid: int
) -> AsyncGenerator[tuple[ResourceTrace, LoopLag]]:
    trace, lag = ResourceTrace(worker_pid), LoopLag()
    trace.take()  # starts the CPU measurement
    tasks = [
        spawner.spawn(trace.run(), owner="benchmark", name="resources"),
        spawner.spawn(lag.run(), owner="benchmark", name="loop-lag"),
    ]
    try:
        yield trace, lag
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        trace.take()


# ---------------------------------------------------------------------- running


@dataclass(frozen=True, slots=True)
class RunSettings:
    model_id: str
    phase: str  # "cold" or "warm"
    reps: int
    threads: int
    ctx_size: int


async def generate(
    server: LocalServer, prompt: BenchPrompt, settings: RunSettings, rep: int, spawner: Spawner
) -> Record:
    session = await server.ensure()
    messages = [ChatMessage(Role.USER, prompt.text)]
    prompt_tokens = await local_token_count(session.port, session.key, prompt.text)
    async with _watching(spawner, session.pid) as (trace, lag):
        reply = await local_measured_chat(
            session.port, session.key, messages, max_tokens=MAX_TOKENS, seed=SEED
        )
    check_reply(reply.text, reply.reasoning_chars, prompt.name)
    timings = reply.timings
    return {
        "model": settings.model_id,
        "phase": settings.phase,
        "prompt": prompt.name,
        "rep": rep,
        "threads": settings.threads,
        "ctx_size": settings.ctx_size,
        "prompt_tokens": prompt_tokens,
        "first_token_s": _round(reply.first_token_s),
        "total_s": _round(reply.total_s),
        "predicted_n": timings.get("predicted_n"),
        "tokens_per_s": _round(timings.get("predicted_per_second")),
        "prompt_tokens_per_s": _round(timings.get("prompt_per_second")),
        "loop_lag_max_ms": _round(max(lag.lags_ms, default=0.0)),
        "loop_lag_mean_ms": _round(_mean(lag.lags_ms)),
        **trace.summary(),
        "reasoning_chars": reply.reasoning_chars,
        "reply": reply.text,
    }


class BenchmarkCheckError(NovaError):
    """A reply that would make the measurements misleading: the run stops."""


REASONING_MARKERS = ("<think>", "</think>")  # Qwen3's thinking tags


def check_reply(text: str, reasoning_chars: int, prompt_name: str) -> None:
    """Thinking must be off and every reply must have visible text; otherwise the
    timings measure hidden reasoning instead of answers. The messages never quote the
    reply or the reasoning: only counts and the prompt name."""
    if reasoning_chars:
        raise BenchmarkCheckError(
            f"The model sent {reasoning_chars} characters of hidden reasoning for "
            f"{prompt_name}; thinking must be off, so these timings would be misleading"
        )
    lowered = text.lower()
    if any(marker in lowered for marker in REASONING_MARKERS):
        raise BenchmarkCheckError(
            f"The reply for {prompt_name} contains a thinking marker (<think>); "
            "thinking must be off, so these timings would be misleading"
        )
    if not text.strip():
        raise BenchmarkCheckError(f"The model gave an empty reply for {prompt_name}")


def _round(value: float | None, digits: int = 3) -> float | None:
    return None if value is None else round(value, digits)


async def unload(server: LocalServer, sampler: PsutilSampler | None = None) -> Record:
    reader = sampler or PsutilSampler()
    before = reader.sample(()).available_ram_mb
    began = time.perf_counter()
    await server.stop("benchmark")
    stopped = time.perf_counter() - began
    await asyncio.sleep(1.0)  # let Windows return the memory before reading it
    after = reader.sample(()).available_ram_mb
    return {"unload_s": _round(stopped), "ram_released_mb": after - before}


async def run_benchmark(
    server: LocalServer,
    prompts: Sequence[BenchPrompt],
    settings: RunSettings,
    *,
    spawner: Spawner,
    clock: Callable[[], float] = time.perf_counter,
) -> list[Record]:
    """One run (cold or warm) of one model. Returns its records."""
    records: list[Record] = []
    if settings.phase == "cold":
        began = clock()
        await server.ensure()
        load_s = clock() - began
        cold = next(p for p in prompts if p.name == COLD_PROMPT)
        record = await generate(server, cold, settings, 1, spawner)
        record["load_s"] = _round(load_s)
        record.update(await unload(server))
        files = server.files
        began = clock()
        await asyncio.to_thread(verify_pinned, (files.server, *files.support, files.model))
        record["hash_check_s"] = _round(clock() - began)
        records.append(record)
        return records
    if settings.phase != "warm":
        raise ValueError("the phase must be cold or warm")
    await server.ensure()
    await generate(server, prompts[0], settings, 0, spawner)  # warm-up, discarded
    for prompt in prompts:
        for rep in range(1, settings.reps + 1):
            records.append(await generate(server, prompt, settings, rep, spawner))
    records[-1].update(await unload(server))
    return records


# ---------------------------------------------------------------------- report

FIGURES = (
    ("load_s", "Load time (s)"),
    ("hash_check_s", "SHA-256 check at start (s)"),
    ("first_token_s", "First-token latency (s)"),
    ("tokens_per_s", "Generation (tokens/s)"),
    ("prompt_tokens_per_s", "Prompt processing (tokens/s)"),
    ("worker_rss_peak_mb", "Worker RAM peak (MB)"),
    ("worker_rss_steady_mb", "Worker RAM steady (MB)"),
    ("total_rss_peak_mb", "Worker + NOVA RAM peak (MB)"),
    ("worker_cpu_percent", "Worker CPU (%)"),
    ("system_cpu_percent", "System CPU (%)"),
    ("loop_lag_max_ms", "Event-loop lag, max (ms)"),
    ("unload_s", "Unload time (s)"),
    ("ram_released_mb", "RAM released on unload (MB)"),
)


def median_and_range(values: Sequence[float]) -> str:
    if not values:
        return "n/a"
    low, high = min(values), max(values)
    mid = statistics.median(values)
    return f"{_fmt(mid)} ({_fmt(low)}-{_fmt(high)}, n={len(values)})"


def _fmt(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 100 else f"{value:.2f}"


def build_report(records: Sequence[Record], conditions: Mapping[str, Any]) -> str:
    lines = [
        "# M8 local AI benchmark report",
        "",
        "**No default model is set by NOVA or by this report.** The owner chooses after "
        "reading it. Figures are median (min-max, n = repetitions).",
        "",
        "## Conditions",
        "",
        "| Condition | Value |",
        "|---|---|",
    ]
    for key, value in conditions.items():
        lines.append(f"| {key} | {_cell(value)} |")
    groups: dict[tuple[Any, ...], list[Record]] = {}
    for record in records:
        key = (
            record["model"],
            record["phase"],
            record["prompt"],
            record["threads"],
            record["ctx_size"],
        )
        groups.setdefault(key, []).append(record)
    lines += ["", "## Results", ""]
    for (model, phase, prompt, threads, ctx), group in sorted(groups.items()):
        tokens = sorted({r["prompt_tokens"] for r in group if r.get("prompt_tokens")})
        lines += [
            f"### {model}, {phase}, {prompt} (threads {threads}, ctx {ctx})",
            "",
            f"Prompt tokens (model's tokenizer): {', '.join(map(str, tokens)) or 'n/a'}",
            "",
            "| Figure | Median (min-max, n) |",
            "|---|---|",
        ]
        for name, label in FIGURES:
            values = [float(r[name]) for r in group if isinstance(r.get(name), int | float)]
            if values:
                lines.append(f"| {label} | {median_and_range(values)} |")
        lines.append("")
    lines += ["## Quality sample (not scored)", ""]
    seen: set[tuple[str, str]] = set()
    for record in records:
        key = (record["model"], record["prompt"])
        if record["phase"] != "warm" or record["rep"] != 1 or key in seen:
            continue
        seen.add(key)
        lines += [
            f"**{record['model']}, {record['prompt']}**",
            "",
            "```text",
            record["reply"],
            "```",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"


def _cell(value: object) -> str:
    text = ", ".join(map(str, value)) if isinstance(value, list | tuple) else str(value)  # pyright: ignore[reportUnknownArgumentType]
    return text.replace("|", "/").replace("\n", " ")
