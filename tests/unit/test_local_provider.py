"""The local AI server lifecycle (M8.5; security tests S23 and S24, and S16 at start).

The worker is a scripted stand-in for llama-server (``tests/fixtures/fake_llama_server.py``)
started by NOVA's real Process Supervisor as a real child process on 127.0.0.1. No model
is downloaded and nothing leaves this PC.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pickle
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import psutil
import pytest

from nova.ai.errors import NoProviderAvailableError, ProviderUnavailableError
from nova.ai.providers.chat_completions import ChatCompletionsProvider, local_measured_chat
from nova.ai.providers.local import (
    LLAMA_SERVER_OPTIONS,
    WORKER_NAME,
    LocalLaunch,
    LocalModelFiles,
    LocalProvider,
    LocalServer,
    LocalServerError,
    LocalServerSettings,
    SessionKey,
    llama_server_options,
    llama_server_spec,
)
from nova.ai.providers.presets import PRESETS
from nova.ai.router import AIRouter, ProviderState
from nova.ai.types import ChatMessage, ChatOptions, ProviderHealth, ProviderKind, Role
from nova.core.audit import AuditLog
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor
from nova.platform.loopback import LoopbackCheckError, free_loopback_port, listener_pids
from nova.platform.processes import (
    CommandRefusedError,
    PinnedFile,
    ProcessSupervisor,
    WorkerSpec,
    WorkerState,
    build_command,
    file_sha256,
)

WINDOWS = sys.platform == "win32"
FAKE = Path(__file__).resolve().parents[1] / "fixtures" / "fake_llama_server.py"
RUNNER = f"import runpy; runpy.run_path({str(FAKE)!r}, run_name='__main__')"
ALIAS = "Fake-Qwen"


def real_python() -> Path:
    if WINDOWS:
        candidate = Path(sys.base_prefix) / "python.exe"
        if candidate.is_file():
            return candidate
    return Path(sys.executable).resolve()


PYTHON = real_python()
PYTHON_PIN = PinnedFile(PYTHON, file_sha256(PYTHON))


def fake_spec(launch: LocalLaunch, *, drop: frozenset[str] = frozenset()) -> WorkerSpec:
    """The real option list, run by Python with the fake server script in front."""
    options = [o for o in llama_server_options(launch) if o[0] not in drop]
    command = build_command(
        LLAMA_SERVER_OPTIONS | {"-I", "-c"}, [("-I", None), ("-c", RUNNER), *options]
    )
    return WorkerSpec(
        WORKER_NAME,
        launch.files.server,
        command,
        support_files=(launch.files.model,),
        restart_limit=0,
        heartbeat=launch.heartbeat,
        heartbeat_interval_s=0.5,
    )


def model_file(tmp_path: Path, **script: object) -> PinnedFile:
    path = tmp_path / "fake-model.gguf"
    path.write_text(json.dumps({"max_life_s": 60, **script}), encoding="utf-8")
    return PinnedFile(path, file_sha256(path))


def files_for(model: PinnedFile) -> LocalModelFiles:
    return LocalModelFiles(server=PYTHON_PIN, model=model, model_name=ALIAS)


def audit_log() -> AuditLog:
    return AuditLog(Storage.in_memory(), UnavailableSecretStore("tests"))


def actions(audit: AuditLog) -> list[tuple[str, str]]:
    return [(e.action, e.outcome) for e in audit.entries() if e.action.startswith("local.")]


@pytest.fixture
def tasks() -> TaskSupervisor:
    return TaskSupervisor()


class Rig:
    def __init__(self, tasks: TaskSupervisor, tmp_path: Path) -> None:
        self.tasks = tasks
        self.tmp_path = tmp_path
        self.audit = audit_log()
        self.supervisor = ProcessSupervisor(tasks, audit=self.audit, poll_interval_s=0.02)
        self.servers: list[LocalServer] = []

    def server(
        self,
        settings: LocalServerSettings | None = None,
        *,
        model: PinnedFile | None = None,
        **kw: object,
    ) -> LocalServer:
        server = LocalServer(
            self.supervisor,
            files_for(model or model_file(self.tmp_path)),
            settings or LocalServerSettings(start_timeout_s=20, idle_unload_s=0),
            spawner=self.tasks,
            audit=self.audit,
            spec_factory=fake_spec,
            poll_s=0.05,
            **kw,  # type: ignore[arg-type]
        )
        self.servers.append(server)
        return server

    async def close(self) -> None:
        for server in self.servers:
            await server.aclose()
        await self.supervisor.stop_all(timeout_s=5)


@pytest.fixture
async def rig(tasks: TaskSupervisor, tmp_path: Path) -> object:
    made = Rig(tasks, tmp_path)
    yield made
    await made.close()


async def ask(provider: LocalProvider, text: str = "hello") -> str:
    reply = ""
    async for chunk in provider.chat([ChatMessage(Role.USER, text)], ChatOptions()):
        reply += chunk.text
    return reply


async def get_models(port: int, key: str | None) -> int:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    async with httpx.AsyncClient(trust_env=False) as client:
        resp = await client.get(f"http://127.0.0.1:{port}/v1/models", headers=headers)
    return resp.status_code


async def wait_until(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------- command and key


class TestCommandAndKey:
    def launch(self, tmp_path: Path, port: int = 40123) -> LocalLaunch:
        return LocalLaunch(
            port, SessionKey(), files_for(model_file(tmp_path)), LocalServerSettings()
        )

    def test_the_real_command_line(self, tmp_path: Path) -> None:
        launch = self.launch(tmp_path)
        spec = llama_server_spec(launch)
        args = spec.command.arguments()
        assert args[:4] == ["--host", "127.0.0.1", "--port", "40123"]
        assert args[args.index("--api-key") + 1] == launch.key.reveal_for_request()
        assert args[args.index("--threads") + 1] == "4"
        assert args[args.index("--ctx-size") + 1] == "4096"
        assert args[args.index("--parallel") + 1] == "1"
        for flag in ("--offline", "--no-webui", "--no-slots"):
            assert flag in args
        assert args[args.index("--reasoning") + 1] == "off"  # no hidden thinking
        assert "--connect" not in args  # llama.cpp's peer-to-peer tunnel: never
        assert spec.restart_limit == 0  # never restarted with the same key and port
        assert launch.files.model in spec.support_files  # hash-checked at every start
        assert launch.key.reveal_for_request() not in spec.command.describe()

    @pytest.mark.parametrize(
        "extra",
        [
            ("-hf", "Qwen/Qwen3-1.7B-GGUF"),
            ("--hf-repo", "Qwen/Qwen3-1.7B-GGUF"),
            ("--model-url", "https://example.invalid/m.gguf"),
            ("--connect", None),
            ("--host", "0.0.0.0"),  # noqa: S104 - refused below by the value check
        ],
    )
    def test_the_allow_list_has_no_download_or_tunnel_options(
        self, extra: tuple[str, str | None]
    ) -> None:
        assert "--connect" not in LLAMA_SERVER_OPTIONS
        if extra[0] == "--host":
            # The allow-list lets --host through; NOVA itself always writes 127.0.0.1.
            assert llama_server_options(self.launch(Path.cwd()))[0] == ("--host", "127.0.0.1")
            return
        with pytest.raises(CommandRefusedError):
            build_command(LLAMA_SERVER_OPTIONS, [extra])

    @pytest.mark.parametrize("port", [0, 80, 1023, 65536])
    def test_a_bad_port_is_never_used(self, tmp_path: Path, port: int) -> None:
        with pytest.raises(ValueError, match="local endpoint"):
            llama_server_spec(self.launch(tmp_path, port))

    def test_the_session_key_is_hidden_and_fresh(self) -> None:
        first, second = SessionKey(), SessionKey()
        assert first.reveal_for_request() != second.reveal_for_request()
        assert len(first.reveal_for_request()) >= 40
        assert first.reveal_for_request() not in repr(first)
        assert first.reveal_for_request() not in str(first)
        with pytest.raises(TypeError):
            pickle.dumps(first)


# ---------------------------------------------------------------- lifecycle


class TestThinkingOff:
    """The fake server thinks unless started with ``--reasoning off``, like
    llama-server with Qwen3, so these tests show that NOVA's launch applies it."""

    async def measure(self, server: LocalServer) -> tuple[str, int]:
        session = await server.ensure()
        reply = await local_measured_chat(
            session.port, session.key, [ChatMessage(Role.USER, "hi")], max_tokens=8, seed=1
        )
        return reply.text, reply.reasoning_chars

    async def test_nova_starts_the_server_with_thinking_off(self, rig: Rig) -> None:
        text, reasoning = await self.measure(rig.server())
        assert text == f"Local reply to 1 message(s) from {ALIAS}"
        assert reasoning == 0

    async def test_without_the_option_the_model_only_thinks(self, rig: Rig) -> None:
        def without_reasoning_off(launch: LocalLaunch) -> WorkerSpec:
            return fake_spec(launch, drop=frozenset({"--reasoning"}))

        server = LocalServer(
            rig.supervisor,
            files_for(model_file(rig.tmp_path)),
            LocalServerSettings(start_timeout_s=20, idle_unload_s=0),
            spawner=rig.tasks,
            spec_factory=without_reasoning_off,
            poll_s=0.05,
        )
        rig.servers.append(server)
        text, reasoning = await self.measure(server)
        assert text == ""  # what NOVA would show: nothing
        assert reasoning > 0

    async def test_a_build_that_rejects_the_option_fails_clearly(self, rig: Rig) -> None:
        server = rig.server(model=model_file(rig.tmp_path, unknown_options="--reasoning"))
        with pytest.raises(ProviderUnavailableError, match="--reasoning off"):
            await ask(LocalProvider(server))


class TestLifecycle:
    async def test_the_first_request_starts_the_server_and_gets_a_reply(self, rig: Rig) -> None:
        server = rig.server()
        provider = LocalProvider(server)
        assert provider.kind is ProviderKind.LOCAL
        assert await provider.health_check() is ProviderHealth.UNKNOWN  # did not start it
        assert not server.is_running()
        assert await ask(provider) == f"Local reply to 1 message(s) from {ALIAS}"
        assert server.is_running()
        assert await provider.health_check() is ProviderHealth.AVAILABLE
        assert await provider.list_models() == (ALIAS,)
        session = server.session
        assert session is not None
        assert listener_pids(session.port) == {session.pid}
        assert await ask(provider, "again") == f"Local reply to 1 message(s) from {ALIAS}"
        assert server.session is session  # the same run serves later requests
        assert actions(rig.audit) == [("local.start", "ready")]

    async def test_s24_the_server_refuses_requests_without_the_session_key(self, rig: Rig) -> None:
        server = rig.server()
        first = await server.ensure()
        assert await get_models(first.port, None) == 401
        assert await get_models(first.port, "a-guessed-key") == 401
        assert await get_models(first.port, first.key.reveal_for_request()) == 200

    async def test_s24_the_key_changes_on_every_start_and_an_old_key_is_refused(
        self, rig: Rig
    ) -> None:
        server = rig.server()
        first = await server.ensure()
        old_key = first.key.reveal_for_request()
        await server.stop()
        assert not psutil.pid_exists(first.pid) or psutil.Process(first.pid).status() in (
            psutil.STATUS_ZOMBIE,
            psutil.STATUS_DEAD,
        )
        second = await server.ensure()
        new_key = second.key.reveal_for_request()
        assert new_key != old_key
        assert second.generation == first.generation + 1
        assert await get_models(second.port, old_key) == 401
        assert await get_models(second.port, new_key) == 200

    async def test_loading_waits_for_the_model(self, rig: Rig) -> None:
        server = rig.server(model=model_file(rig.tmp_path, load_delay_s=1.0))
        began = asyncio.get_running_loop().time()
        await server.ensure()
        assert asyncio.get_running_loop().time() - began >= 0.9

    async def test_a_server_that_never_gets_ready_is_stopped(self, rig: Rig) -> None:
        server = rig.server(
            LocalServerSettings(start_timeout_s=1, idle_unload_s=0),
            model=model_file(rig.tmp_path, load_delay_s=30),
        )
        with pytest.raises(LocalServerError, match="did not become ready within 1 seconds"):
            await server.ensure()
        assert rig.supervisor.status(WORKER_NAME).state is WorkerState.STOPPED  # type: ignore[union-attr]
        assert ("local.start", "timeout") in actions(rig.audit)

    async def test_a_server_that_exits_while_loading_is_reported(self, rig: Rig) -> None:
        server = rig.server(model=model_file(rig.tmp_path, exit_at_start=3))
        provider = LocalProvider(server)
        with pytest.raises(ProviderUnavailableError, match="stopped while loading the model"):
            await ask(provider)

    async def test_starts_are_limited(self, rig: Rig) -> None:
        server = rig.server(
            LocalServerSettings(start_timeout_s=20, idle_unload_s=0, max_starts=2),
            model=model_file(rig.tmp_path, exit_at_start=3),
        )
        for _ in range(2):
            with pytest.raises(LocalServerError, match="stopped while loading"):
                await server.ensure()
        with pytest.raises(LocalServerError, match="started 2 times in the last 5 minutes"):
            await server.ensure()

    async def test_s16_a_changed_model_file_is_refused_at_start(self, rig: Rig) -> None:
        model = model_file(rig.tmp_path)
        model.path.write_text(json.dumps({"changed": True}), encoding="utf-8")
        server = rig.server(model=model)
        with pytest.raises(LocalServerError, match="could not start"):
            await server.ensure()
        assert ("worker.refused", "hash_or_file") in [
            (e.action, e.outcome) for e in rig.audit.entries()
        ]

    async def test_after_a_crash_the_next_request_starts_a_fresh_server(self, rig: Rig) -> None:
        server = rig.server()
        provider = LocalProvider(server)
        await ask(provider)
        first = server.session
        assert first is not None
        psutil.Process(first.pid).kill()
        await wait_until(
            lambda: rig.supervisor.status(WORKER_NAME).state is WorkerState.FAILED  # type: ignore[union-attr]
        )
        assert not server.is_running()
        assert await ask(provider) == f"Local reply to 1 message(s) from {ALIAS}"
        second = server.session
        assert second is not None
        assert second.pid != first.pid
        assert second.key.reveal_for_request() != first.key.reveal_for_request()

    async def test_idle_unload_and_reload(self, rig: Rig) -> None:
        server = rig.server(
            LocalServerSettings(start_timeout_s=20, idle_unload_s=0.3, idle_check_s=0.05)
        )
        provider = LocalProvider(server)
        await ask(provider)
        pid = server.session.pid  # type: ignore[union-attr]
        await wait_until(lambda: ("local.unload", "idle") in actions(rig.audit))
        assert not server.is_running()
        await wait_until(lambda: not psutil.pid_exists(pid) or _gone(pid))
        assert await ask(provider) == f"Local reply to 1 message(s) from {ALIAS}"

    async def test_a_request_in_progress_is_never_unloaded(self, rig: Rig) -> None:
        server = rig.server(
            LocalServerSettings(start_timeout_s=20, idle_unload_s=0.2, idle_check_s=0.05)
        )
        async with server.request():
            await asyncio.sleep(0.6)
            assert server.is_running()
        await wait_until(lambda: ("local.unload", "idle") in actions(rig.audit))

    async def test_aclose_stops_the_server_and_its_watcher(
        self, rig: Rig, tasks: TaskSupervisor
    ) -> None:
        server = rig.server(LocalServerSettings(start_timeout_s=20, idle_unload_s=60))
        session = await server.ensure()
        assert tasks.tasks(owner="local_ai")
        await server.aclose()
        assert not server.is_running()
        assert tasks.tasks(owner="local_ai") == []
        await wait_until(lambda: not psutil.pid_exists(session.pid) or _gone(session.pid))
        with pytest.raises(LocalServerError, match="NOVA is stopping"):
            await server.ensure()

    async def test_the_key_never_reaches_logs_or_the_audit_log(
        self, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        server = rig.server()
        provider = LocalProvider(server)
        await ask(provider)
        key = server.session.key.reveal_for_request()  # type: ignore[union-attr]
        assert key not in caplog.text
        assert key not in repr(server.session)
        for entry in rig.audit.entries():
            assert key not in repr(entry)


def _gone(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        return True


# ---------------------------------------------------------------- S23: port ownership


class Impostor:
    """Another local program listening on a port; records whatever reaches it."""

    def __init__(self) -> None:
        self.received = bytearray()
        self.connections = 0
        self.server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            self.connections += 1
            self.received += await reader.read(65536)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
            writer.close()

        self.server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


def ports(*first: int) -> Callable[[], int]:
    queue: Iterator[int] = iter(first)

    def pick() -> int:
        return next(queue, None) or free_loopback_port()

    return pick


class TestPortOwnership:
    async def test_s23_a_port_held_by_another_program_is_never_used(self, rig: Rig) -> None:
        impostor = Impostor()
        await impostor.start()
        try:
            server = rig.server(port_picker=ports(impostor.port))
            provider = LocalProvider(server)
            assert await ask(provider, "private words") == (
                f"Local reply to 1 message(s) from {ALIAS}"
            )
            session = server.session
            assert session is not None
            assert session.port != impostor.port  # restarted on a new port
            assert impostor.connections == 0  # not even the keyless health probe
            assert not impostor.received
            assert ("local.port_taken", "restarting") in actions(rig.audit)
        finally:
            await impostor.close()

    async def test_s23_a_second_listener_after_start_stops_requests_and_moves_ports(
        self, rig: Rig
    ) -> None:
        extra: set[int | None] = set()

        def listeners(port: int) -> set[int | None]:
            return listener_pids(port) | extra

        server = rig.server(listeners=listeners)
        provider = LocalProvider(server)
        await ask(provider)
        first = server.session
        assert first is not None
        extra.add(None)  # an unidentified program now also listens there
        moved = False

        def listeners_after(port: int) -> set[int | None]:
            nonlocal moved
            if port != first.port:
                moved = True
                return listener_pids(port)
            return listener_pids(port) | extra

        server._listeners = listeners_after  # type: ignore[attr-defined]
        assert await ask(provider) == f"Local reply to 1 message(s) from {ALIAS}"
        assert moved
        second = server.session
        assert second is not None
        assert second.port != first.port
        assert second.key.reveal_for_request() != first.key.reveal_for_request()
        assert ("local.port_owner_changed", "refused") in actions(rig.audit)

    async def test_s23_ports_that_stay_taken_are_given_up(self, rig: Rig) -> None:
        def someone_else(port: int) -> set[int | None]:
            return {None}  # an unidentified program, on every port

        server = rig.server(listeners=someone_else)
        provider = LocalProvider(server)
        with pytest.raises(ProviderUnavailableError, match="kept taking the local AI"):
            await ask(provider)
        assert [a for a in actions(rig.audit) if a[0] == "local.port_taken"] == [
            ("local.port_taken", "restarting")
        ] * 3

    async def test_s23_an_unreadable_listener_table_means_no_request(self, rig: Rig) -> None:
        def unreadable(port: int) -> set[int | None]:
            raise LoopbackCheckError("no rights")

        server = rig.server(listeners=unreadable)
        provider = LocalProvider(server)
        with pytest.raises(ProviderUnavailableError, match="could not check which program"):
            await ask(provider)
        assert not server.is_running()


# ---------------------------------------------------------------- S26: local only


class TestLocalOnly:
    """S26: with ``privacy.local_only`` on, the router uses the local server and never
    contacts a cloud service, not even when the local server fails."""

    def cloud(self) -> tuple[ChatCompletionsProvider, list[httpx.Request]]:
        sent: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(500)

        found = PRESETS["groq"]
        provider = ChatCompletionsProvider(
            "groq",
            display_name=found.display_name,
            endpoint=found.endpoint,
            key=lambda: SessionKey(),
            transport=httpx.MockTransport(record),
        )
        return provider, sent

    async def routed(self, router: AIRouter) -> tuple[str, set[str]]:
        text, ids = "", set[str]()
        async for chunk in router.chat([ChatMessage(Role.USER, "hello")]):
            text += chunk.text
            ids.add(chunk.provider_id)
        return text, ids

    async def test_local_answers_and_cloud_is_never_contacted(self, rig: Rig) -> None:
        cloud, sent = self.cloud()
        router = AIRouter([cloud, LocalProvider(rig.server())], local_only=True)
        states = {s.provider_id: s.state for s in router.status()}
        assert states == {"groq": ProviderState.LOCAL_ONLY, "local": ProviderState.READY}
        text, ids = await self.routed(router)
        assert text == f"Local reply to 1 message(s) from {ALIAS}"
        assert ids == {"local"}
        assert sent == []

    async def test_a_failing_local_server_does_not_fall_back_to_cloud(self, rig: Rig) -> None:
        cloud, sent = self.cloud()
        server = rig.server(model=model_file(rig.tmp_path, exit_at_start=3))
        router = AIRouter([LocalProvider(server), cloud], local_only=True)
        with pytest.raises(NoProviderAvailableError) as caught:
            await self.routed(router)
        assert "stopped while loading the model" in caught.value.reasons["local"]
        assert caught.value.reasons["groq"] == "Cloud AI is turned off (local only)"
        assert sent == []

    async def test_with_only_cloud_services_it_says_so(self) -> None:
        cloud, sent = self.cloud()
        router = AIRouter([cloud], local_only=True)
        with pytest.raises(NoProviderAvailableError) as caught:
            await self.routed(router)
        assert caught.value.reasons == {"groq": "Cloud AI is turned off (local only)"}
        assert sent == []
