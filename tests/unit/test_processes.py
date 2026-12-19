"""The Process Supervisor (M8.4, F5): command builder (S20), pinned files (S16), Job
Objects, restarts, heartbeats and bounded shutdown.

The worker in these tests is the Python interpreter itself (the real file, not a venv
launcher), pinned by its SHA-256 like any worker binary.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from nova.core.audit import AuditLog
from nova.core.config import ResourcesSettings
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor
from nova.platform.processes import (
    Command,
    CommandRefusedError,
    PinnedFile,
    ProcessSupervisor,
    WorkerError,
    WorkerSpec,
    WorkerState,
    build_command,
    file_sha256,
    powershell_error_text,
    verify_pinned,
    worker_environment,
)
from nova.platform.resources import ResourceGovernor, Sample

WINDOWS = sys.platform == "win32"
PY_OPTIONS = frozenset({"-I", "-c"})


def real_python() -> Path:
    if WINDOWS:
        candidate = Path(sys.base_prefix) / "python.exe"
        if candidate.is_file():
            return candidate
    return Path(sys.executable).resolve()


PYTHON = real_python()
PYTHON_SHA = file_sha256(PYTHON)


def code(source: str) -> Command:
    return build_command(PY_OPTIONS, [("-I", None), ("-c", source)])


def spec(source: str, name: str = "test-worker", **kw: object) -> WorkerSpec:
    return WorkerSpec(name, PinnedFile(PYTHON, PYTHON_SHA), code(source), **kw)  # type: ignore[arg-type]


SLEEP = "import time; time.sleep(60)"


async def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


def audit_log() -> tuple[AuditLog, Storage]:
    storage = Storage.in_memory()
    return AuditLog(storage, UnavailableSecretStore("tests")), storage


def actions(audit: AuditLog) -> list[tuple[str, str]]:
    return [(e.action, e.outcome) for e in audit.entries()]


@pytest.fixture
def tasks() -> TaskSupervisor:
    return TaskSupervisor()


# ---------------------------------------------------------------------------- S20


class TestCommandBuilder:
    @pytest.mark.parametrize(
        "option", ["-hf", "-hfr", "-hff", "--hf-repo", "--hf-file", "--hf-token", "--HF-repo"]
    )
    def test_hugging_face_options_are_refused(self, option: str) -> None:
        with pytest.raises(CommandRefusedError, match="download options"):
            build_command({option}, [(option, "org/model")])

    @pytest.mark.parametrize("option", ["--model-url", "-mu", "--url", "--docker-repo", "-dr"])
    def test_url_options_are_refused_even_if_allow_listed(self, option: str) -> None:
        with pytest.raises(CommandRefusedError, match="download options"):
            build_command({option}, [(option, "x")])

    @pytest.mark.parametrize(
        "value",
        [
            "https://example.org/model.gguf",
            "HTTP://example.org",
            "file:///C:/x",
            "C:\\models\\x?u=https://e.org",
            "\\\\server\\share\\model.gguf",
            "//server/share",
            "@args.txt",
            "line\nbreak",
            "nul\x00",
        ],
    )
    def test_url_unc_and_odd_values_are_refused(self, value: str) -> None:
        with pytest.raises(CommandRefusedError):
            build_command({"--model"}, [("--model", value)])

    @pytest.mark.parametrize("option", ["model.gguf", "---x", "-", "--a b", "/c"])
    def test_positional_or_malformed_arguments_are_refused(self, option: str) -> None:
        with pytest.raises(CommandRefusedError, match="malformed"):
            build_command({option}, [(option, None)])

    def test_options_outside_the_allow_list_are_refused(self) -> None:
        with pytest.raises(CommandRefusedError, match="allow-list"):
            build_command({"--port"}, [("--threads", "4")])

    def test_a_valid_command_and_its_description_hide_values(self) -> None:
        cmd = build_command(
            {"--host", "--port", "--api-key"},
            [("--host", "127.0.0.1"), ("--port", "8080"), ("--api-key", "sk-secret-value")],
        )
        assert cmd.arguments() == [
            "--host",
            "127.0.0.1",
            "--port",
            "8080",
            "--api-key",
            "sk-secret-value",
        ]
        assert cmd.describe() == "--host --port --api-key"
        assert "sk-secret" not in cmd.describe()

    def test_the_refusal_never_echoes_the_value(self) -> None:
        with pytest.raises(CommandRefusedError) as refused:
            build_command({"--model"}, [("--model", "https://secret-host.example/x")])
        assert "secret-host" not in str(refused.value)


# ---------------------------------------------------------------------------- S16


class TestPinnedFiles:
    def test_pinned_file_validation(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="absolute"):
            PinnedFile(Path("relative.exe"), "0" * 64)
        with pytest.raises(ValueError, match="64 lowercase"):
            PinnedFile(tmp_path / "x", "ABC")

    def test_matching_files_pass(self, tmp_path: Path) -> None:
        f = tmp_path / "w.bin"
        f.write_bytes(b"worker")
        verify_pinned([PinnedFile(f, file_sha256(f))])

    def test_a_changed_file_is_refused(self, tmp_path: Path) -> None:
        f = tmp_path / "w.bin"
        f.write_bytes(b"worker")
        pin = PinnedFile(f, file_sha256(f))
        f.write_bytes(b"worker, modified")
        with pytest.raises(WorkerError, match="has changed"):
            verify_pinned([pin])

    def test_a_missing_file_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(WorkerError, match="missing"):
            verify_pinned([PinnedFile(tmp_path / "gone.bin", "0" * 64)])

    def test_a_link_is_refused_even_with_the_right_hash(self, tmp_path: Path) -> None:
        real = tmp_path / "real.bin"
        real.write_bytes(b"worker")
        link = tmp_path / "link.bin"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("this account cannot create symbolic links")
        with pytest.raises(WorkerError, match="is a link"):
            verify_pinned([PinnedFile(link, file_sha256(real))])

    def test_a_folder_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(WorkerError, match="not a regular file"):
            verify_pinned([PinnedFile(tmp_path, "0" * 64)])


def test_worker_environment_drops_proxies_and_nova_settings() -> None:
    env = worker_environment(
        {
            "SYSTEMROOT": "C:\\Windows",
            "TEMP": "C:\\t",
            "HTTP_PROXY": "http://proxy:8080",
            "HTTPS_PROXY": "x",
            "NO_PROXY": "y",
            "NOVA_HOME": "C:\\n",
            "PATH": "C:\\bin",
            "USERPROFILE": "C:\\Users\\me",
        }
    )
    assert env == {"SYSTEMROOT": "C:\\Windows", "TEMP": "C:\\t"}


# ---------------------------------------------------------------------------- supervisor


class TestSupervisor:
    async def test_start_and_stop_a_worker(self, tasks: TaskSupervisor) -> None:
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.02)
        status = await sup.start(spec(SLEEP))
        assert status.state is WorkerState.RUNNING
        assert status.pid is not None
        assert psutil.pid_exists(status.pid)
        assert sup.running_pids() == {"test-worker": status.pid}
        if WINDOWS:
            assert status.job.startswith("Job Object: kill on close")
            prio = psutil.Process(status.pid).nice()
            assert prio == psutil.BELOW_NORMAL_PRIORITY_CLASS  # type: ignore[attr-defined]
        else:
            assert "no Job Object" in status.job
        await sup.stop("test-worker", timeout_s=5)
        assert sup.status("test-worker").state is WorkerState.STOPPED  # type: ignore[union-attr]
        await wait_until(lambda: not _alive(status.pid))
        assert actions(audit) == [("worker.start", "started"), ("worker.stop", "stopped")]
        assert tasks.tasks(owner="processes") == []

    async def test_a_second_start_of_a_running_worker_is_refused(
        self, tasks: TaskSupervisor
    ) -> None:
        sup = ProcessSupervisor(tasks, poll_interval_s=0.02)
        await sup.start(spec(SLEEP))
        try:
            with pytest.raises(WorkerError, match="already running"):
                await sup.start(spec(SLEEP))
        finally:
            await sup.stop_all()

    async def test_a_wrong_hash_never_starts_a_process(
        self, tasks: TaskSupervisor, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nova.platform.processes as processes

        launched: list[object] = []
        monkeypatch.setattr(processes, "_launch_process", launched.append)
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit)
        bad = WorkerSpec("bad", PinnedFile(PYTHON, "0" * 64), code(SLEEP))
        with pytest.raises(WorkerError, match="has changed"):
            await sup.start(bad)
        assert launched == []
        assert sup.status("bad").state is WorkerState.FAILED  # type: ignore[union-attr]
        assert actions(audit) == [("worker.refused", "hash_or_file")]

    async def test_worker_inherits_no_proxy_settings(
        self, tasks: TaskSupervisor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
        monkeypatch.setenv("NOVA_HOME", str(tmp_path))
        out = tmp_path / "env.json"
        source = f"import json, os; open({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))"
        sup = ProcessSupervisor(tasks, poll_interval_s=0.02)
        await sup.start(spec(source, restart_limit=0))
        await wait_until(out.exists)
        await wait_until(lambda: out.stat().st_size > 0)
        await sup.stop_all()
        env = json.loads(out.read_text(encoding="utf-8"))
        assert "HTTPS_PROXY" not in env
        assert "NOVA_HOME" not in env

    async def test_crashes_are_restarted_within_the_budget_then_failed(
        self, tasks: TaskSupervisor
    ) -> None:
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.02, restart_backoff_s=0.01)
        await sup.start(spec("import sys; sys.exit(3)", restart_limit=2))
        await wait_until(lambda: sup.status("test-worker").state is WorkerState.FAILED)  # type: ignore[union-attr]
        status = sup.status("test-worker")
        assert status is not None
        assert status.restarts == 2
        assert "exited unexpectedly (code 3)" in status.reason
        assert "stopped after 3 crashes" in status.reason
        assert actions(audit)[-1] == ("worker.failed", "restart_budget_spent")
        assert [a for a in actions(audit) if a[0] == "worker.restart"] == [
            ("worker.restart", "restarted")
        ] * 2

    async def test_a_restart_re_checks_the_pinned_files(
        self, tasks: TaskSupervisor, tmp_path: Path
    ) -> None:
        dll = tmp_path / "support.dll"
        dll.write_bytes(b"v1")
        pinned_dll = PinnedFile(dll, file_sha256(dll))
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.02, restart_backoff_s=0.01)
        worker = WorkerSpec(
            "w",
            PinnedFile(PYTHON, PYTHON_SHA),
            code("import time; time.sleep(0.3)"),
            support_files=(pinned_dll,),
        )
        await sup.start(worker)
        dll.write_bytes(b"v2, swapped while running")
        await wait_until(lambda: sup.status("w").state is WorkerState.FAILED)  # type: ignore[union-attr]
        assert "restart failed" in sup.status("w").reason  # type: ignore[union-attr]
        assert ("worker.refused", "hash_or_file") in actions(audit)

    async def test_failing_heartbeats_count_as_a_crash(self, tasks: TaskSupervisor) -> None:
        beats: list[bool] = []

        async def heartbeat() -> bool:
            beats.append(False)
            return False

        sup = ProcessSupervisor(tasks, poll_interval_s=0.01, restart_backoff_s=0.01)
        await sup.start(
            spec(
                SLEEP,
                heartbeat=heartbeat,
                heartbeat_interval_s=0.02,
                heartbeat_failures=2,
                restart_limit=0,
            )
        )
        await wait_until(lambda: sup.status("test-worker").state is WorkerState.FAILED)  # type: ignore[union-attr]
        assert "missed heartbeats" in sup.status("test-worker").reason  # type: ignore[union-attr]
        assert len(beats) >= 2

    @pytest.mark.skipif(WINDOWS, reason="Windows has no catchable terminate signal")
    async def test_a_worker_that_ignores_stop_is_killed_at_the_deadline(
        self, tasks: TaskSupervisor
    ) -> None:
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.02)
        source = (
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        )
        status = await sup.start(spec(source))
        await asyncio.sleep(0.3)  # let it install the handler
        began = time.monotonic()
        await sup.stop("test-worker", timeout_s=0.3)
        assert time.monotonic() - began < 2
        await wait_until(lambda: not _alive(status.pid))
        assert actions(audit)[-1] == ("worker.stop", "killed")

    async def test_kill_and_block_until_the_user_allows(self, tasks: TaskSupervisor) -> None:
        audit, _ = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.02)
        status = await sup.start(spec(SLEEP))
        sup.kill("test-worker", "made a network connection", block=True)
        await wait_until(lambda: not _alive(status.pid))
        blocked = sup.status("test-worker")
        assert blocked is not None
        assert blocked.state is WorkerState.BLOCKED
        with pytest.raises(WorkerError, match="network connection"):
            await sup.start(spec(SLEEP))
        sup.unblock("test-worker")
        await sup.start(spec(SLEEP))
        await sup.stop_all()
        assert ("worker.unblock", "allowed") in actions(audit)

    async def test_the_governor_samples_only_while_the_worker_runs(
        self, tasks: TaskSupervisor
    ) -> None:
        class Sampler:
            calls = 0

            def sample(self, pids: object) -> Sample:
                Sampler.calls += 1
                return Sample(5.0, 8000, 16000)

            def cpu_cores(self) -> int:
                return 4

        governor = ResourceGovernor(ResourcesSettings(), Sampler(), interval_s=0.01)
        governor.bind(tasks)
        sup = ProcessSupervisor(tasks, governor=governor, poll_interval_s=0.02)
        await sup.start(spec(SLEEP))
        assert governor.sampling
        await wait_until(lambda: Sampler.calls > 0)
        await sup.stop_all()
        assert not governor.sampling

    async def test_stop_all_respects_one_deadline(self, tasks: TaskSupervisor) -> None:
        sup = ProcessSupervisor(tasks, poll_interval_s=0.02)
        pids = [(await sup.start(spec(SLEEP, name=f"w{i}"))).pid for i in range(3)]
        began = time.monotonic()
        await sup.stop_all(timeout_s=2)
        assert time.monotonic() - began < 4
        for pid in pids:
            await wait_until(lambda pid=pid: not _alive(pid))

    async def test_worker_specs_validate_names(self) -> None:
        with pytest.raises(ValueError, match="invalid worker name"):
            spec(SLEEP, name="Bad Name")


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


# ---------------------------------------------------------------------------- Job Objects


@pytest.mark.skipif(not WINDOWS, reason="Job Objects exist only on Windows")
class TestJobObjects:
    async def test_the_worker_is_inside_its_job_and_dies_when_it_closes(
        self, tasks: TaskSupervisor
    ) -> None:
        from nova.platform.jobobject import JobObject

        sup = ProcessSupervisor(tasks, poll_interval_s=0.02)
        status = await sup.start(spec(SLEEP))
        worker = sup._workers["test-worker"]  # pyright: ignore[reportPrivateUsage]
        job = worker.job
        assert isinstance(job, JobObject)
        assert status.pid is not None
        assert job.contains(status.pid)
        job.close()  # KILL_ON_JOB_CLOSE: Windows ends the worker
        await wait_until(lambda: not _alive(status.pid), timeout=5)
        await sup.stop_all()

    async def test_the_memory_limit_is_enforced(self, tasks: TaskSupervisor) -> None:
        sup = ProcessSupervisor(tasks, poll_interval_s=0.02, restart_backoff_s=0.01)
        await sup.start(
            spec(
                "b = bytearray(400 * 1024 * 1024); import time; time.sleep(60)",
                memory_limit_mb=128,
                restart_limit=0,
            )
        )
        await wait_until(
            lambda: sup.status("test-worker").state is WorkerState.FAILED,  # type: ignore[union-attr]
            timeout=15,
        )
        assert "exited unexpectedly" in sup.status("test-worker").reason  # type: ignore[union-attr]

    def test_a_job_can_be_created_with_a_cpu_cap(self) -> None:
        from nova.platform.jobobject import JobObject

        job = JobObject(memory_limit_mb=256, cpu_rate_percent=50)
        try:
            assert job.cpu_rate_applied  # Windows 8 and later
        finally:
            job.close()
        assert job.closed


@pytest.mark.skipif(WINDOWS, reason="checks the non-Windows message")
def test_job_objects_are_refused_outside_windows() -> None:
    from nova.platform.jobobject import JobObject, JobObjectError

    with pytest.raises(JobObjectError, match="only on Windows"):
        JobObject(memory_limit_mb=None, cpu_rate_percent=None)


def test_powershell_error_text_reads_clixml() -> None:
    clixml = (
        b"#< CLIXML\r\n"
        b'<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
        b'<S S="Error">No rule &amp; no luck_x000D__x000A_</S>'
        b'<S S="Error">second line_x000D__x000A_</S></Objs>'
    )
    assert powershell_error_text(clixml) == "No rule & no luck"
    assert powershell_error_text(b"plain error\r\nmore") == "plain error"
    assert powershell_error_text(b"") == ""
