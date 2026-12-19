"""Local AI through NOVA's own ``llama-server`` (M8.5; plan findings C1 and C2).

:class:`LocalServer` runs one supervised ``llama-server`` worker (ADR-0011) on demand:

* **Started only when needed**, by the first local request, and stopped again after
  ``idle_unload_s`` without requests (``0``: kept until NOVA stops).
* **Command line** from a fixed allow-list (:data:`LLAMA_SERVER_OPTIONS`):
  ``--host 127.0.0.1``, a port chosen at random, a fresh per-session key, the pinned
  model file, the thread count and context size, one slot, ``--reasoning off`` (no
  hidden "thinking" text: it used up the whole reply in the M8.5 tests), and
  ``--offline``, ``--no-webui`` and ``--no-slots``. Download options never pass the
  command builder.
* **Pinned files**: the server, its DLLs and the model are hash-checked by the
  supervisor at every start, so a changed file is refused (S16).
* **Per-session key** (C2): made here in memory with :mod:`secrets` for each start,
  never stored, and gone when the server stops, so an old key is useless (S24). The key
  is also on the worker's command line, which other programs running as the same
  Windows user can read; same-user programs are outside NOVA's protection (plan
  section 10).
* **Port ownership** (S23): a request is sent only while the port's listeners are
  exactly NOVA's worker. If another program holds the port, nothing is sent, the worker
  is stopped and a new one is started on another port.
* **No automatic restart with the same key**: the supervisor does not restart this
  worker. After a crash, the next request starts a fresh one (new port, new key),
  at most ``max_starts`` times within ``start_window_s``.

:class:`LocalProvider` is the :class:`~nova.ai.provider.AIProvider` for the router: it
asks the server for a running session and sends the chat through the
chat-completions adapter with a local endpoint (peer-checked, no proxy).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field

from nova.ai.errors import AIError, ProviderUnavailableError
from nova.ai.provider import AIProvider
from nova.ai.providers.chat_completions import (
    ChatCompletionsProvider,
    Endpoint,
    NetworkBackend,
    local_health,
    local_url,
)
from nova.ai.types import (
    Capabilities,
    ChatChunk,
    ChatMessage,
    ChatOptions,
    ProviderHealth,
    ProviderKind,
)
from nova.core.audit import AuditLog
from nova.core.errors import NovaError
from nova.platform.loopback import LoopbackCheckError, free_loopback_port, listener_pids
from nova.platform.processes import (
    Heartbeat,
    PinnedFile,
    ProcessSupervisor,
    Spawner,
    WorkerError,
    WorkerSpec,
    WorkerState,
    build_command,
)

log = logging.getLogger("nova.ai.providers.local")

WORKER_NAME = "llama-server"
LOCAL_PROVIDER_ID = "local"
PORT_ATTEMPTS = 3  # starts on fresh ports when another program holds the chosen one

LLAMA_SERVER_OPTIONS = frozenset(
    {
        "--host",
        "--port",
        "--api-key",
        "--model",
        "--threads",
        "--ctx-size",
        "--parallel",
        "--alias",
        "--reasoning",
        "--offline",
        "--no-webui",
        "--no-slots",
    }
)


class LocalServerError(NovaError):
    """The local AI server cannot be used right now. The message is safe to show."""


class SessionKey:
    """The per-start API key of one ``llama-server`` run. Never stored or shown."""

    __slots__ = ("_token",)

    def __init__(self) -> None:
        self._token = secrets.token_urlsafe(32)

    def reveal_for_request(self) -> str:
        return self._token

    def __repr__(self) -> str:
        return "SessionKey(<hidden>)"

    __str__ = __repr__

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("a session key cannot be copied out of NOVA")


@dataclass(frozen=True, slots=True)
class LocalModelFiles:
    """The pinned files of one local setup: the server, its DLLs and the model."""

    server: PinnedFile
    model: PinnedFile
    model_name: str  # shown in labels, e.g. "Qwen3-1.7B (Q4_K_M)"
    support: tuple[PinnedFile, ...] = ()


@dataclass(frozen=True, slots=True)
class LocalServerSettings:
    threads: int = 4
    ctx_size: int = 4096
    memory_limit_mb: int | None = None
    idle_unload_s: float = 600.0  # 0: never unloaded while NOVA runs
    start_timeout_s: float = 180.0  # loading a model from a slow disk takes a while
    max_starts: int = 3
    start_window_s: float = 300.0
    idle_check_s: float = 15.0

    def __post_init__(self) -> None:
        if not 1 <= self.threads <= 64 or not 512 <= self.ctx_size <= 131_072:
            raise ValueError("invalid thread count or context size")
        if self.idle_unload_s < 0 or self.start_timeout_s <= 0 or self.max_starts < 1:
            raise ValueError("invalid local server timing")


@dataclass(frozen=True, slots=True)
class LocalLaunch:
    """Everything one start needs; turned into a :class:`WorkerSpec`."""

    port: int
    key: SessionKey = field(repr=False)
    files: LocalModelFiles
    settings: LocalServerSettings
    heartbeat: Heartbeat | None = None


@dataclass(frozen=True, slots=True)
class LocalSession:
    """One running server: where it listens and the key it accepts."""

    port: int
    key: SessionKey = field(repr=False)
    pid: int
    generation: int


def llama_server_options(launch: LocalLaunch) -> list[tuple[str, str | None]]:
    settings = launch.settings
    return [
        ("--host", "127.0.0.1"),
        ("--port", str(launch.port)),
        ("--api-key", launch.key.reveal_for_request()),
        ("--model", str(launch.files.model.path)),
        ("--alias", launch.files.model_name),
        ("--threads", str(settings.threads)),
        ("--ctx-size", str(settings.ctx_size)),
        ("--parallel", "1"),
        ("--reasoning", "off"),  # hidden thinking: slow on a CPU, and never shown
        ("--offline", None),
        ("--no-webui", None),
        ("--no-slots", None),
    ]


def llama_server_spec(launch: LocalLaunch) -> WorkerSpec:
    local_url(launch.port)  # a port outside 1024-65535 is never used
    return WorkerSpec(
        WORKER_NAME,
        launch.files.server,
        build_command(LLAMA_SERVER_OPTIONS, llama_server_options(launch)),
        support_files=(*launch.files.support, launch.files.model),
        memory_limit_mb=launch.settings.memory_limit_mb,
        restart_limit=0,  # a restart would reuse the key and port: LocalServer starts anew
        heartbeat=launch.heartbeat,
    )


SpecFactory = Callable[[LocalLaunch], WorkerSpec]
HealthProbe = Callable[[int], Awaitable[int | None]]


class LocalServer:
    """Owns the ``llama-server`` worker. Lives on the kernel's event loop."""

    def __init__(
        self,
        supervisor: ProcessSupervisor,
        files: LocalModelFiles,
        settings: LocalServerSettings | None = None,
        *,
        spawner: Spawner,
        audit: AuditLog | None = None,
        spec_factory: SpecFactory = llama_server_spec,
        port_picker: Callable[[], int] = free_loopback_port,
        listeners: Callable[[int], set[int | None]] = listener_pids,
        health: HealthProbe | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_s: float = 0.25,
    ) -> None:
        self._supervisor = supervisor
        self._files = files
        self._settings = settings or LocalServerSettings()
        self._spawner = spawner
        self._audit = audit
        self._spec_factory = spec_factory
        self._pick = port_picker
        self._listeners = listeners
        self._health: HealthProbe = health or (lambda port: local_health(port))
        self._clock = clock
        self._poll = poll_s
        self._lock = asyncio.Lock()
        self._session: LocalSession | None = None
        self._generation = 0
        self._in_flight = 0
        self._last_used = clock()
        self._starts: deque[float] = deque()
        self._idle_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def files(self) -> LocalModelFiles:
        return self._files

    @property
    def settings(self) -> LocalServerSettings:
        return self._settings

    @property
    def session(self) -> LocalSession | None:
        return self._session

    def is_running(self) -> bool:
        session = self._session
        return session is not None and self._worker_running(session)

    # ------------------------------------------------------------------ use

    @contextlib.asynccontextmanager
    async def request(self) -> AsyncGenerator[LocalSession]:
        """A checked, running session for one request (counted as in use)."""
        session = await self.ensure()
        self._in_flight += 1
        try:
            yield session
        finally:
            self._in_flight -= 1
            self._last_used = self._clock()

    async def ensure(self) -> LocalSession:
        """Start the server if needed and check that its port is still its own."""
        async with self._lock:
            if self._closed:
                raise LocalServerError("NOVA is stopping")
            current = self._session
            if current is not None:
                if self._worker_running(current):
                    if await self._owns_port(current):
                        self._last_used = self._clock()
                        return current
                    self._record("local.port_owner_changed", "refused")
                    log.error("Another program listens on the local AI port; nothing was sent")
                await self._stop_worker()
            for _ in range(PORT_ATTEMPTS):
                session = await self._start()
                if session is not None:
                    return session
            raise LocalServerError(
                "Other programs kept taking the local AI server's port, so NOVA did not use it"
            )

    async def stop(self, reason: str = "requested") -> None:
        async with self._lock:
            if self._session is not None or self._supervisor.status(WORKER_NAME) is not None:
                await self._stop_worker()
                self._record("local.stop", reason)

    async def aclose(self) -> None:
        self._closed = True
        task, self._idle_task = self._idle_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.stop("nova_stopping")

    # ------------------------------------------------------------------ start

    async def _start(self) -> LocalSession | None:
        now = self._clock()
        window = self._settings.start_window_s
        while self._starts and now - self._starts[0] > window:
            self._starts.popleft()
        if len(self._starts) >= self._settings.max_starts:
            raise LocalServerError(
                f"The local AI server was started {len(self._starts)} times in the last "
                f"{round(window / 60)} minutes; NOVA will not start it again for now"
            )
        self._starts.append(now)
        port = self._pick()
        key = SessionKey()
        launch = LocalLaunch(port, key, self._files, self._settings, self._heartbeat(port))
        try:
            status = await self._supervisor.start(self._spec_factory(launch))
        except WorkerError as exc:
            self._record("local.start", "failed")
            raise LocalServerError(f"The local AI server could not start: {exc.message}") from exc
        pid = status.pid
        if pid is None:
            raise LocalServerError("The local AI server could not start")
        deadline = self._clock() + self._settings.start_timeout_s
        while True:
            owners = await self._read_listeners(port)
            if owners and owners != {pid}:
                await self._stop_worker()
                self._record("local.port_taken", "restarting")
                log.warning("Another program holds the chosen local AI port; trying another")
                return None
            current = self._supervisor.status(WORKER_NAME)
            if current is None or current.state is not WorkerState.RUNNING or current.pid != pid:
                reason = current.reason if current is not None else ""
                await self._stop_worker()
                self._record("local.start", "exited")
                raise LocalServerError(
                    "The local AI server stopped while loading the model"
                    + (f" ({reason})" if reason else "")
                    + ". A llama-server build that does not accept NOVA's options, such as"
                    " --reasoning off, stops this way: use the release in NOVA's catalogue"
                )
            if owners == {pid} and await self._health(port) == 200:
                break
            if self._clock() >= deadline:
                await self._stop_worker()
                self._record("local.start", "timeout")
                raise LocalServerError(
                    "The local AI server did not become ready within "
                    f"{round(self._settings.start_timeout_s)} seconds"
                )
            await asyncio.sleep(self._poll)
        self._generation += 1
        session = LocalSession(port, key, pid, self._generation)
        self._session = session
        self._last_used = self._clock()
        self._record("local.start", "ready")
        log.info("Local AI server ready (pid %d, model %s)", pid, self._files.model_name)
        self._watch_idle()
        return session

    def _heartbeat(self, port: int) -> Heartbeat:
        async def beat() -> bool:
            return await self._health(port) in (200, 503)  # 503: still loading the model

        return beat

    # ------------------------------------------------------------------ checks

    def _worker_running(self, session: LocalSession) -> bool:
        status = self._supervisor.status(WORKER_NAME)
        return (
            status is not None and status.state is WorkerState.RUNNING and status.pid == session.pid
        )

    async def _read_listeners(self, port: int) -> set[int | None]:
        try:
            return await asyncio.to_thread(self._listeners, port)
        except LoopbackCheckError as exc:
            await self._stop_worker()
            self._record("local.port_check", "failed")
            raise LocalServerError(
                "NOVA could not check which program owns the local AI port, so it did not "
                "use the local server"
            ) from exc

    async def _owns_port(self, session: LocalSession) -> bool:
        return await self._read_listeners(session.port) == {session.pid}

    async def _stop_worker(self) -> None:
        self._session = None
        with contextlib.suppress(WorkerError):
            await self._supervisor.stop(WORKER_NAME)

    # ------------------------------------------------------------------ idle unload

    def _watch_idle(self) -> None:
        if self._settings.idle_unload_s <= 0 or self._idle_task is not None:
            return
        self._idle_task = self._spawner.spawn(
            self._idle_loop(), owner="local_ai", name="idle-unload"
        )

    async def _idle_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._settings.idle_check_s)
                if self._session is None or self._in_flight:
                    continue
                if self._clock() - self._last_used < self._settings.idle_unload_s:
                    continue
                async with self._lock:
                    await self._unload_if_idle()
        finally:
            self._idle_task = None

    async def _unload_if_idle(self) -> None:
        idle = self._clock() - self._last_used >= self._settings.idle_unload_s
        if self._session is not None and not self._in_flight and idle:
            await self._stop_worker()
            self._record("local.unload", "idle")
            log.info("Local AI server unloaded after being idle")

    def _record(self, action: str, outcome: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit.record(
                actor="system", action=action, target=WORKER_NAME, decision="n-a", outcome=outcome
            )
        except NovaError as exc:
            log.error("Audit entry for %s was not written: %s", action, exc.message)


class LocalProvider(AIProvider):
    """The local model as an AI provider ("Local AI · <model>")."""

    def __init__(
        self,
        server: LocalServer,
        *,
        provider_id: str = LOCAL_PROVIDER_ID,
        display_name: str = "Local AI",
        read_timeout_s: float = 120.0,
        network_backend: NetworkBackend | None = None,  # tests only
    ) -> None:
        super().__init__(
            provider_id,
            display_name=display_name,
            kind=ProviderKind.LOCAL,
            capabilities=Capabilities(max_context_tokens=server.settings.ctx_size),
        )
        self._server = server
        self._read_timeout_s = read_timeout_s
        self._network_backend = network_backend

    @property
    def model(self) -> str:
        return self._server.files.model_name

    def _adapter(self, session: LocalSession) -> ChatCompletionsProvider:
        key = session.key
        return ChatCompletionsProvider(
            self.id,
            display_name=self.display_name,
            endpoint=Endpoint(
                local_url(session.port),
                self.model,
                kind=ProviderKind.LOCAL,
                max_context_tokens=self._server.settings.ctx_size,
            ),
            key=lambda: key,
            connect_timeout_s=5.0,
            read_timeout_s=self._read_timeout_s,
            network_backend=self._network_backend,
        )

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        if not messages:
            raise ValueError("A chat needs at least one message")
        try:
            async with self._server.request() as session:
                async for chunk in self._adapter(session).chat(messages, options):
                    yield chunk
        except AIError:
            raise
        except LocalServerError as exc:
            raise ProviderUnavailableError(exc.message, provider_id=self.id) from None

    async def health_check(self) -> ProviderHealth:
        """Never starts the server: running means available, otherwise unknown."""
        return ProviderHealth.AVAILABLE if self._server.is_running() else ProviderHealth.UNKNOWN

    async def list_models(self) -> tuple[str, ...]:
        return (self.model,)

    async def aclose(self) -> None:
        await self._server.aclose()
