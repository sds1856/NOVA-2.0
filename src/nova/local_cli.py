"""Console commands for local AI (M8.5): model downloads and the benchmark.

* ``nova --download-model <id>``: one catalogue file, approved by typing ``yes`` after
  reading its licence, size, host and hash. Refused when no one is at the console
  (downloads never run unattended).
* ``nova --benchmark-local <model id>``: one benchmark run (plan section 8), only in a
  separate NOVA folder named ``bench-m8`` (``NOVA_HOME=C:\\nova-verify\\bench-m8``), never
  in the real NOVA data. Records are appended to a JSON file.
* ``nova --benchmark-report <folder>``: ``bench-m8-report.md`` from those records.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from nova.ai.benchmark import Record, RunSettings, build_report, load_prompts, run_benchmark
from nova.ai.providers.local import LocalModelFiles, LocalServer, LocalServerSettings
from nova.core.consent import ConsentRequest, Duration, PromptAnswer
from nova.core.errors import NovaError
from nova.core.paths import HOME_ENV_VAR
from nova.core.tasks import TaskSupervisor
from nova.platform.models import CatalogueEntry, ModelManager, load_catalogue
from nova.platform.processes import PinnedFile, ProcessSupervisor
from nova.runtime.loop import run_event_loop

BENCH_FOLDER_NAME = "bench-m8"
REPORT_NAME = "bench-m8-report.md"
CONDITIONS_NAME = "conditions.json"
INCOMPLETE_NAME = "INCOMPLETE.txt"  # written by bench-m8.ps1 when a run fails
SERVER_EXE = "llama-server.exe"

EXIT_OK = 0
EXIT_FAILED = 1


class ConsolePromptBridge:
    """Shows a consent request in the console; only a typed ``yes`` approves, once."""

    def __init__(self, out: TextIO, read: Callable[[str], str] = input) -> None:
        self._out = out
        self._read = read

    async def ask(
        self, request: ConsentRequest, durations: tuple[Duration, ...]
    ) -> PromptAnswer | None:
        if Duration.ONCE not in durations:
            return None
        print(f"\n{request.reason}\n\n{request.preview}\n", file=self._out)
        print("Type yes to allow this one download; anything else refuses it.", file=self._out)
        try:
            answer = await asyncio.to_thread(self._read, "> ")
        except EOFError:
            return None
        return PromptAnswer(answer.strip() == "yes", Duration.ONCE)


def _manager(services: Any, catalogue: Mapping[str, CatalogueEntry] | None = None) -> ModelManager:
    return ModelManager(
        home=services.paths.home,
        storage=services.storage,
        audit=services.audit,
        consent=services.consent,
        catalogue=load_catalogue() if catalogue is None else catalogue,
    )


def download_model(
    services: Any,
    entry_id: str,
    *,
    out: TextIO,
    read: Callable[[str], str] = input,
    interactive: bool | None = None,
    manager: ModelManager | None = None,
) -> int:
    attended = sys.stdin.isatty() if interactive is None else interactive
    models = manager or _manager(services)
    services.consent.set_bridge(ConsolePromptBridge(out, read) if attended else None)

    def progress(done: int, total: int) -> None:
        print(f"\r{done * 100 // max(total, 1)} %", end="", file=out, flush=True)

    async def fetch() -> int:
        try:
            installed = await models.download(entry_id, unattended=not attended, progress=progress)
        except NovaError as exc:
            print(f"\nNot downloaded: {exc.message}", file=out)
            return EXIT_FAILED
        print(f"\nInstalled {installed.entry.name} (size and SHA-256 verified).", file=out)
        return EXIT_OK

    return run_event_loop(fetch)


# ---------------------------------------------------------------------- benchmark


@dataclass(frozen=True, slots=True)
class BenchOptions:
    model_id: str
    phase: str
    threads: int
    ctx_size: int
    reps: int
    prompts: Path
    output: Path


def bench_folder_problem(environ: Mapping[str, str]) -> str | None:
    """Why the benchmark may not run here (None: it may)."""
    home = environ.get(HOME_ENV_VAR, "")
    last = home.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not home or last.lower() != BENCH_FOLDER_NAME:
        return (
            f"The benchmark runs only in a separate NOVA folder named {BENCH_FOLDER_NAME} "
            rf"(set {HOME_ENV_VAR}=C:\nova-verify\{BENCH_FOLDER_NAME}); it never uses your "
            "real NOVA data. scripts/bench-m8.ps1 sets this up."
        )
    return None


def local_files(manager: ModelManager, model_id: str) -> LocalModelFiles:
    """The installed server and model, as pins the supervisor checks at start."""
    model = manager.entry(model_id)
    if model.kind != "llm":
        raise NovaError("That catalogue entry is not a language model")
    servers = [
        e
        for e in manager.entries()
        if e.kind == "binary" and any(m.name == SERVER_EXE for m in e.unpack)
    ]
    installed = {i.entry.id for i in manager.installed()}
    ready = [e for e in servers if e.id in installed]
    if len(ready) != 1:
        raise NovaError(
            "Install the local AI server first: nova --download-model "
            + (servers[0].id if servers else "<server id>")
        )
    if model.id not in installed:
        raise NovaError(f"Install the model first: nova --download-model {model.id}")
    pins = manager.unpacked_files(ready[0].id)
    server = next(PinnedFile(path, sha) for path, sha in pins if path.name == SERVER_EXE)
    support = tuple(PinnedFile(path, sha) for path, sha in pins if path.name != SERVER_EXE)
    return LocalModelFiles(
        server=server,
        model=PinnedFile(manager.destination(model), model.sha256),
        model_name=model.id,
        support=support,
    )


def append_records(output: Path, records: list[Record]) -> None:
    existing: list[Record] = []
    if output.exists():
        existing = json.loads(output.read_text(encoding="utf-8"))
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(json.dumps(existing + records, indent=1), encoding="utf-8")
    os.replace(temporary, output)


def benchmark_local(
    services: Any,
    options: BenchOptions,
    *,
    environ: Mapping[str, str],
    out: TextIO,
    files: LocalModelFiles | None = None,
    server_factory: Callable[[ProcessSupervisor, TaskSupervisor, LocalModelFiles], LocalServer]
    | None = None,
) -> int:
    problem = bench_folder_problem(environ)
    if problem:
        print(problem, file=out)
        return EXIT_FAILED
    try:
        chosen = files or local_files(_manager(services), options.model_id)
        prompts = load_prompts(options.prompts)
    except (NovaError, OSError, ValueError) as exc:
        print(f"The benchmark cannot start: {exc}", file=out)
        return EXIT_FAILED

    async def measure() -> list[Record]:
        tasks = TaskSupervisor()
        supervisor = ProcessSupervisor(tasks, audit=services.audit)
        settings = LocalServerSettings(
            threads=options.threads,
            ctx_size=options.ctx_size,
            idle_unload_s=0,
            start_timeout_s=900,
        )
        server = (
            server_factory(supervisor, tasks, chosen)
            if server_factory is not None
            else LocalServer(supervisor, chosen, settings, spawner=tasks, audit=services.audit)
        )
        run = RunSettings(
            options.model_id, options.phase, options.reps, options.threads, options.ctx_size
        )
        try:
            return await run_benchmark(server, prompts, run, spawner=tasks)
        finally:
            await server.aclose()
            await supervisor.stop_all()
            await tasks.cancel_all(timeout=5)

    try:
        records = run_event_loop(measure)
    except NovaError as exc:
        print(f"The benchmark stopped: {exc.message}", file=out)
        return EXIT_FAILED
    append_records(options.output, records)
    print(f"{len(records)} measurement(s) added to {options.output}", file=out)
    return EXIT_OK


def benchmark_report(folder: Path, *, out: TextIO) -> int:
    if (folder / INCOMPLETE_NAME).exists():
        print(
            f"{folder} holds {INCOMPLETE_NAME}: a benchmark run failed there, so no report "
            "is made from its incomplete results",
            file=out,
        )
        return EXIT_FAILED
    records: list[Record] = []
    for path in sorted(folder.glob("bench-*.json")):
        records.extend(json.loads(path.read_text(encoding="utf-8")))
    if not records:
        print(f"No benchmark records (bench-*.json) in {folder}", file=out)
        return EXIT_FAILED
    conditions_file = folder / CONDITIONS_NAME
    conditions: dict[str, Any] = {}
    if conditions_file.exists():
        conditions = json.loads(conditions_file.read_text(encoding="utf-8-sig"))
    conditions.update(_catalogue_conditions({str(r["model"]) for r in records}))
    report = folder / REPORT_NAME
    report.write_text(build_report(records, conditions), encoding="utf-8")
    print(f"Report written: {report}", file=out)
    return EXIT_OK


def _catalogue_conditions(model_ids: set[str]) -> dict[str, str]:
    catalogue = load_catalogue()
    found: dict[str, str] = {}
    for entry in catalogue.values():
        if entry.kind == "binary" and any(m.name == SERVER_EXE for m in entry.unpack):
            exe = next(m for m in entry.unpack if m.name == SERVER_EXE)
            found["llama.cpp"] = f"{entry.revision}; {SERVER_EXE} SHA-256 {exe.sha256}"
        if entry.id in model_ids:
            found[f"Model {entry.id}"] = (
                f"{entry.url} (revision {entry.revision}); SHA-256 {entry.sha256}; "
                f"licence {entry.licence}"
            )
    return found
