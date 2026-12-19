"""The local AI benchmark and its console commands (M8.5, plan section 8).

The server is the scripted fake llama-server (a real child process on 127.0.0.1); its
timings are fixed, so the figures here test the plumbing, never real performance.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from nova.ai.benchmark import (
    PROMPT_FILES,
    BenchmarkCheckError,
    RunSettings,
    build_report,
    check_reply,
    load_prompts,
    median_and_range,
    run_benchmark,
)
from nova.ai.providers.local import LocalModelFiles, LocalServer, LocalServerSettings
from nova.core.audit import AuditLog
from nova.core.consent import ConsentRequest, Duration, PermissionBroker
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor
from nova.local_cli import (
    BenchOptions,
    ConsolePromptBridge,
    bench_folder_problem,
    benchmark_local,
    benchmark_report,
    download_model,
)
from nova.platform.models import ModelManager, parse_entry
from nova.platform.processes import ProcessSupervisor
from tests.unit.test_local_provider import ALIAS, fake_spec, files_for, model_file

PROMPTS = Path(__file__).resolve().parents[1] / "fixtures" / "bench"


def server_for(
    supervisor: ProcessSupervisor, tasks: TaskSupervisor, files: LocalModelFiles
) -> LocalServer:
    return LocalServer(
        supervisor,
        files,
        LocalServerSettings(start_timeout_s=20, idle_unload_s=0),
        spawner=tasks,
        spec_factory=fake_spec,
        poll_s=0.05,
    )


# ---------------------------------------------------------------- prompts


def test_the_committed_prompts() -> None:
    prompts = load_prompts(PROMPTS)
    assert [p.name for p in prompts] == list(PROMPT_FILES)
    by_name = {p.name: p.text for p in prompts}
    assert any("\u0900" <= ch <= "\u097f" for ch in by_name["short_hi"])  # Devanagari
    assert by_name["short_hinglish"].isascii()  # romanized Hindi
    assert len(by_name["long_en"].split()) > 6 * len(by_name["short_en"].split())


def test_an_empty_prompt_is_refused(tmp_path: Path) -> None:
    for name in PROMPT_FILES:
        (tmp_path / f"{name}.txt").write_text("text", encoding="utf-8")
    (tmp_path / "short_hi.txt").write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="short_hi is empty"):
        load_prompts(tmp_path)


# ---------------------------------------------------------------- runs


async def run(phase: str, tmp_path: Path, reps: int = 2, **script: object) -> list[dict[str, Any]]:
    tasks = TaskSupervisor()
    supervisor = ProcessSupervisor(tasks, poll_interval_s=0.02)
    server = server_for(supervisor, tasks, files_for(model_file(tmp_path, **script)))
    settings = RunSettings(ALIAS, phase, reps, 4, 4096)
    try:
        return await run_benchmark(server, load_prompts(PROMPTS), settings, spawner=tasks)
    finally:
        await server.aclose()
        await supervisor.stop_all(timeout_s=5)
        await tasks.cancel_all(timeout=5)


async def test_a_warm_run_measures_every_prompt(tmp_path: Path) -> None:
    records = await run("warm", tmp_path)
    assert [(r["prompt"], r["rep"]) for r in records] == [
        (name, rep) for name in PROMPT_FILES for rep in (1, 2)
    ]
    first = records[0]
    assert first["phase"] == "warm"
    assert first["threads"] == 4
    assert first["ctx_size"] == 4096
    assert first["tokens_per_s"] == 200.0  # llama-server's own timing, from the last event
    assert first["predicted_n"] == 2
    assert first["prompt_tokens"] == len(load_prompts(PROMPTS)[0].text.encode())
    assert first["first_token_s"] is not None
    assert first["total_s"] >= first["first_token_s"]
    assert first["worker_rss_peak_mb"] is not None
    assert first["loop_lag_max_ms"] is not None
    assert first["reply"] == f"Local reply to 1 message(s) from {ALIAS}"
    assert first["reasoning_chars"] == 0  # --reasoning off reached the server
    assert "unload_s" in records[-1]
    assert "ram_released_mb" in records[-1]
    assert "load_s" not in first  # a warm run does not measure loading


async def test_a_cold_run_measures_loading_and_unloading(tmp_path: Path) -> None:
    records = await run("cold", tmp_path)
    assert len(records) == 1
    record = records[0]
    assert record["prompt"] == "short_en"
    for name in ("load_s", "hash_check_s", "unload_s", "ram_released_mb", "first_token_s"):
        assert record[name] is not None, name
    assert record["load_s"] > 0


async def test_an_unknown_phase_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cold or warm"):
        await run("lukewarm", tmp_path)


# ---------------------------------------------------------------- reply checks


class TestReplyChecks:
    @pytest.mark.parametrize(
        "text",
        [
            "Plan: Monday dentist at 10.",
            "I think a short walk each day helps.",  # the word "think" is normal text
            "Mujhe lagta hai, think positive!",
            "Tags like <thinking> or <thought> are not Qwen3's marker.",
            "मुझे लगता है कि पुदीना अच्छा रहेगा।",
        ],
    )
    def test_normal_answers_pass(self, text: str) -> None:
        check_reply(text, 0, "short_en")

    @pytest.mark.parametrize(
        "text",
        ["<think>\nsecret plan\n</think>\n\nAnswer", "Answer</think>", "<THINK>x"],
    )
    def test_thinking_markers_fail_without_quoting_the_reply(self, text: str) -> None:
        with pytest.raises(BenchmarkCheckError, match="thinking marker") as caught:
            check_reply(text, 0, "short_en")
        assert "secret plan" not in str(caught.value)
        assert "Answer" not in str(caught.value)

    def test_hidden_reasoning_fails_and_is_only_counted(self) -> None:
        with pytest.raises(BenchmarkCheckError, match="14 characters of hidden reasoning"):
            check_reply("Answer", 14, "long_en")

    @pytest.mark.parametrize("text", ["", "   \n\t"])
    def test_an_empty_reply_fails(self, text: str) -> None:
        with pytest.raises(BenchmarkCheckError, match="empty reply for short_hi"):
            check_reply(text, 0, "short_hi")

    async def test_a_run_with_thinking_tags_stops(self, tmp_path: Path) -> None:
        with pytest.raises(BenchmarkCheckError, match="thinking marker"):
            await run("warm", tmp_path, think_tags=True)


# ---------------------------------------------------------------- report


def test_median_and_range() -> None:
    assert median_and_range([3.0, 1.0, 2.0]) == "2.00 (1.00-3.00, n=3)"
    assert median_and_range([1200.0, 1000.0]) == "1100 (1000-1200, n=2)"
    assert median_and_range([]) == "n/a"


def _record(model: str, prompt: str, rep: int, tps: float, **extra: Any) -> dict[str, Any]:
    return {
        "model": model,
        "phase": "warm",
        "prompt": prompt,
        "rep": rep,
        "threads": 4,
        "ctx_size": 4096,
        "prompt_tokens": 210,
        "tokens_per_s": tps,
        "first_token_s": 0.5,
        "reply": f"{model} answer {rep}",
        **extra,
    }


def test_the_report_gives_medians_ranges_and_no_default() -> None:
    records = [
        _record("qwen3-1.7b", "short_en", 1, 20.0),
        _record("qwen3-1.7b", "short_en", 2, 22.0),
        _record("qwen3-1.7b", "short_en", 3, 30.0),
        _record("qwen3-4b", "short_en", 1, 9.0),
        {**_record("qwen3-4b", "short_en", 1, 8.0), "phase": "cold", "load_s": 4.2},
    ]
    report = build_report(records, {"CPU": "Test CPU | 8 cores", "Power plan": "Balanced"})
    assert "**No default model is set by NOVA or by this report.**" in report
    assert "| CPU | Test CPU / 8 cores |" in report  # a pipe cannot break the table
    assert "### qwen3-1.7b, warm, short_en (threads 4, ctx 4096)" in report
    assert "| Generation (tokens/s) | 22.00 (20.00-30.00, n=3) |" in report
    assert "### qwen3-4b, cold, short_en" in report
    assert "| Load time (s) | 4.20 (4.20-4.20, n=1) |" in report
    assert "Prompt tokens (model's tokenizer): 210" in report
    assert "## Quality sample (not scored)" in report
    assert "qwen3-1.7b answer 1" in report
    assert "qwen3-1.7b answer 2" not in report  # one sample per model and prompt


# ---------------------------------------------------------------- console commands


@pytest.mark.parametrize(
    "home",
    ["", "C:/Users/me/AppData/Local/NOVA", "C:/nova-verify/bench-m8-old", "/srv/NOVA"],
)
def test_the_benchmark_refuses_the_real_nova_folder(home: str) -> None:
    environ = {"NOVA_HOME": home} if home else {}
    problem = bench_folder_problem(environ)
    assert problem is not None
    assert "never uses your real NOVA data" in problem


def test_the_benchmark_folder_is_accepted() -> None:
    assert bench_folder_problem({"NOVA_HOME": "C:\\nova-verify\\bench-m8"}) is None
    assert bench_folder_problem({"NOVA_HOME": "/srv/x/BENCH-M8"}) is None


def services(home: Path) -> Any:
    storage = Storage.in_memory()
    signer = UnavailableSecretStore("tests")
    audit = AuditLog(storage, signer)
    return SimpleNamespace(
        paths=SimpleNamespace(home=home),
        storage=storage,
        audit=audit,
        consent=PermissionBroker(storage, signer, audit),
    )


def test_benchmark_local_appends_records(tmp_path: Path) -> None:
    home = tmp_path / "bench-m8"
    home.mkdir()
    out = home / "bench-fake.json"
    options = BenchOptions(ALIAS, "warm", 4, 4096, 1, PROMPTS, out)
    stream = io.StringIO()
    files = files_for(model_file(tmp_path))
    for _ in range(2):
        code = benchmark_local(
            services(home),
            options,
            environ={"NOVA_HOME": str(home)},
            out=stream,
            files=files,
            server_factory=server_for,
        )
        assert code == 0, stream.getvalue()
    records = json.loads(out.read_text(encoding="utf-8"))
    assert len(records) == 2 * len(PROMPT_FILES)
    assert benchmark_report(home, out=stream) == 0
    report = (home / "bench-m8-report.md").read_text(encoding="utf-8")
    assert f"### {ALIAS}, warm, short_hi (threads 4, ctx 4096)" in report


def test_a_failed_check_stops_the_run_and_records_nothing(tmp_path: Path) -> None:
    home = tmp_path / "bench-m8"
    home.mkdir()
    out = home / "bench-fake.json"
    options = BenchOptions(ALIAS, "warm", 4, 4096, 1, PROMPTS, out)
    stream = io.StringIO()
    code = benchmark_local(
        services(home),
        options,
        environ={"NOVA_HOME": str(home)},
        out=stream,
        files=files_for(model_file(tmp_path, think_tags=True)),
        server_factory=server_for,
    )
    assert code != 0
    assert "The benchmark stopped" in stream.getvalue()
    assert "thinking marker" in stream.getvalue()
    assert "hmm" not in stream.getvalue()  # the reasoning text is never shown
    assert not out.exists()


def test_benchmark_local_refuses_outside_the_bench_folder(tmp_path: Path) -> None:
    stream = io.StringIO()
    options = BenchOptions(ALIAS, "warm", 4, 4096, 1, PROMPTS, tmp_path / "x.json")
    code = benchmark_local(services(tmp_path), options, environ={}, out=stream)
    assert code == 1
    assert "never uses your real NOVA data" in stream.getvalue()
    assert not (tmp_path / "x.json").exists()


def test_benchmark_local_explains_missing_installs(tmp_path: Path) -> None:
    home = tmp_path / "bench-m8"
    home.mkdir()
    stream = io.StringIO()
    options = BenchOptions("no-such-model", "warm", 4, 4096, 1, PROMPTS, home / "x.json")
    code = benchmark_local(services(home), options, environ={"NOVA_HOME": str(home)}, out=stream)
    assert code == 1
    assert "The benchmark cannot start" in stream.getvalue()


def test_benchmark_report_needs_records(tmp_path: Path) -> None:
    stream = io.StringIO()
    assert benchmark_report(tmp_path, out=stream) == 1
    assert "No benchmark records" in stream.getvalue()


def test_a_folder_with_a_failed_run_gets_no_report(tmp_path: Path) -> None:
    (tmp_path / "bench-m.json").write_text(json.dumps([_record("m", "short_en", 1, 9.0)]))
    (tmp_path / "INCOMPLETE.txt").write_text("Stopped: the run 'm warm' failed.")
    stream = io.StringIO()
    assert benchmark_report(tmp_path, out=stream) == 1
    assert "INCOMPLETE.txt" in stream.getvalue()
    assert not (tmp_path / "bench-m8-report.md").exists()


# ---------------------------------------------------------------- bench-m8.ps1

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "bench-m8.ps1"
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")

# Runs the script's own Invoke-Run function with NOVA replaced by a stub that returns
# the given exit code (Start-Sleep is stubbed too), then says whether it carried on.
HARNESS = r"""
param([string]$Script, [int]$Code, [string]$Results)
$ErrorActionPreference = "Stop"
$tokens = $null; $errors = $null
$parser = [System.Management.Automation.Language.Parser]
$ast = $parser::ParseFile($Script, [ref]$tokens, [ref]$errors)
$fnType = [System.Management.Automation.Language.FunctionDefinitionAst]
$isRun = { param($n) $n -is $fnType -and $n.Name -eq "Invoke-Run" }
$fn = $ast.FindAll($isRun, $true) | Select-Object -First 1
function Invoke-Nova([string[]]$Arguments) { return $Code }
function Start-Sleep { param($Seconds) }
$results = $Results
. ([scriptblock]::Create($fn.Extent.Text))
Invoke-Run "qwen3-4b-q4km" "warm" 4 4096 5
Write-Host "CONTINUED"
exit 0
"""


@pytest.mark.skipif(POWERSHELL is None, reason="needs PowerShell (pwsh or powershell)")
@pytest.mark.parametrize(("code", "stops"), [(1, True), (0, False)])
def test_the_bench_script_stops_at_the_first_failed_run(
    tmp_path: Path, code: int, stops: bool
) -> None:
    harness = tmp_path / "harness.ps1"
    harness.write_text(HARNESS, encoding="utf-8")
    results = tmp_path / "results"
    results.mkdir()
    done = subprocess.run(  # noqa: S603 - PowerShell running the repository's own script
        [
            str(POWERSHELL),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
            "-Script",
            str(SCRIPT),
            "-Code",
            str(code),
            "-Results",
            str(results),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    marker = results / "INCOMPLETE.txt"
    if stops:
        assert done.returncode == 1, done.stdout + done.stderr
        assert "CONTINUED" not in done.stdout
        assert marker.exists()
        assert "qwen3-4b-q4km warm threads 4 ctx 4096" in marker.read_text(encoding="utf-8-sig")
    else:
        assert done.returncode == 0, done.stdout + done.stderr
        assert "CONTINUED" in done.stdout
        assert not marker.exists()


def test_the_bench_script_makes_no_report_after_a_failure() -> None:
    text = SCRIPT.read_text(encoding="ascii")
    report_at = text.index("Step 5: report")
    runs_at = text.index("function Invoke-Run")
    assert runs_at < report_at
    run_fn = text[runs_at : text.index("Start-Sleep -Seconds 10", runs_at)]
    assert "exit 1" in run_fn
    assert "INCOMPLETE.txt" in run_fn
    assert 'Download of $id did not complete; stopping."; exit 1' in text
    assert "results-$stamp" in text  # a new folder each session: nothing overwritten


# ---------------------------------------------------------------- downloads from the console

DATA = b"model bytes " * 1000
URL = "https://models.example/files/m.gguf"


def manager_for(svc: Any, home: Path) -> ModelManager:
    import hashlib

    entry = parse_entry(
        {
            "id": "m-q4",
            "kind": "llm",
            "name": "m.gguf",
            "revision": "r1",
            "licence": "Apache-2.0",
            "licence_url": "https://models.example/LICENSE",
            "verified": "2026-12-19",
            "verified_by": "test",
            "size": len(DATA),
            "sha256": hashlib.sha256(DATA).hexdigest(),
            "url": URL,
            "hosts": ["models.example"],
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=DATA)

    return ModelManager(
        home=home,
        storage=svc.storage,
        audit=svc.audit,
        consent=svc.consent,
        catalogue={entry.id: entry},
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(("typed", "code"), [("yes", 0), ("y", 1), ("YES please", 1), ("", 1)])
def test_a_console_download_needs_a_typed_yes(tmp_path: Path, typed: str, code: int) -> None:
    svc = services(tmp_path)
    stream = io.StringIO()
    result = download_model(
        svc,
        "m-q4",
        out=stream,
        read=lambda prompt: typed,
        interactive=True,
        manager=manager_for(svc, tmp_path),
    )
    assert result == code, stream.getvalue()
    assert "Apache-2.0" in stream.getvalue()  # the licence was shown before asking
    installed = (tmp_path / "models" / "llm" / "m.gguf").exists()
    assert installed is (code == 0)


def test_a_console_download_never_runs_unattended(tmp_path: Path) -> None:
    svc = services(tmp_path)
    stream = io.StringIO()
    asked: list[str] = []
    result = download_model(
        svc,
        "m-q4",
        out=stream,
        read=lambda prompt: asked.append(prompt) or "yes",  # type: ignore[func-returns-value]
        interactive=False,
        manager=manager_for(svc, tmp_path),
    )
    assert result == 1
    assert asked == []
    assert "never run unattended" in stream.getvalue()
    assert ("download.refused", "unattended") in [
        (e.action, e.outcome) for e in svc.audit.entries()
    ]


async def test_the_console_bridge_treats_end_of_input_as_no(tmp_path: Path) -> None:
    def closed(prompt: str) -> str:
        raise EOFError

    bridge = ConsolePromptBridge(io.StringIO(), closed)
    request = ConsentRequest(
        permission="network.host",
        scope="models.example download m-q4 x",
        reason="Download m.gguf",
        requester="models",
    )
    assert await bridge.ask(request, (Duration.ONCE,)) is None
    assert await bridge.ask(request, (Duration.SESSION,)) is None  # only once is offered
