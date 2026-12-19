"""One adapter for every cloud service that speaks the common "chat completions" HTTP API
(see ADR-0008). The services differ only in data: base URL, default model and a few
rules, which live in :mod:`nova.ai.providers.presets`.

What the adapter guarantees:

* **No key, no traffic.** Without a saved API key it raises ``AuthFailedError`` before
  opening any connection. The key is read from Windows Credential Manager at the moment
  of each request and used only for the ``Authorization`` header.
* **Normalized failures.** Every HTTP status, timeout and connection problem becomes one
  of NOVA's AI errors with a message written here. Response bodies are never shown or
  logged: some services echo part of the key back in their error text.
* **Nothing private in logs.** Message text, replies and keys are never logged; logs
  carry the provider id, the HTTP status and the error type only.
* **No hidden spending.** A service that answers "payment required" is treated as an
  allowance that is used up; NOVA never buys credits or switches to a paid plan.

A fresh HTTP client is used per request. A desktop assistant sends a few requests a
minute, so the cost of a new TLS connection is small, and nothing has to be cleaned up
across event loops or when NOVA stops.

**Local endpoints** (M8.5, plan finding C1) speak the same API to NOVA's own
``llama-server`` on this PC. Their URL must be exactly ``http://127.0.0.1:<port>`` with a
decimal port 1024-65535 (:func:`local_port`); host names (even ``localhost``), other
addresses, IPv6, user parts, paths, queries and encodings are refused. Local requests
ignore proxy settings, never follow redirects, and check the **real peer address** of
each new connection before anything is sent (:class:`PeerCheckedTransport`).
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import AsyncIterable, AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, cast

import httpcore
import httpx

from nova import __version__
from nova.ai.errors import (
    AIError,
    AuthFailedError,
    ContentRejectedError,
    ModelUnavailableError,
    NetworkOfflineError,
    ProviderUnavailableError,
    QuotaExhaustedError,
    RateLimitedError,
)
from nova.ai.provider import AIProvider
from nova.ai.types import (
    Capabilities,
    ChatChunk,
    ChatMessage,
    ChatOptions,
    ProviderHealth,
    ProviderKind,
)

log = logging.getLogger("nova.ai.providers")

CONNECT_TIMEOUT_S = 10.0
READ_TIMEOUT_S = 60.0  # longest silence while a reply streams
MAX_ERROR_BODY_BYTES = 16_384  # read at most this much of an error response
KEY_CHECK_INTERVAL_S = 30.0  # how long "is a key saved?" is remembered for the status
USER_AGENT = f"NOVA/{__version__}"


class RevealableKey(Protocol):
    """A saved API key (``nova.core.secret_store.SecretValue``)."""

    def reveal_for_request(self) -> str: ...


KeySource = Callable[[], RevealableKey | None]
NetworkBackend = httpcore.AsyncNetworkBackend  # for tests of local requests

LOCAL_HOST = "127.0.0.1"
LOCAL_API_ROOT = "/v1"  # llama-server's OpenAI-compatible routes
_LOCAL_URL = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})")


def local_port(url: str) -> int:
    """The port of a valid local endpoint URL; raises ``ValueError`` for anything else.

    The whole text must match ``http://127.0.0.1:<port>`` character for character, so
    host names, other loopback or LAN addresses, ``0.0.0.0``, IPv6, ``user@`` parts,
    paths (even ``/``), queries, fragments, percent-encoding and non-ASCII look-alikes
    all fail the same way.
    """
    found = _LOCAL_URL.fullmatch(url) if url.isascii() else None
    port = int(found.group(1)) if found else 0
    if not 1024 <= port <= 65535:
        raise ValueError("a local endpoint must be exactly http://127.0.0.1:<port 1024-65535>")
    return port


def local_url(port: int) -> str:
    url = f"http://{LOCAL_HOST}:{port}"
    local_port(url)
    return url


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Everything that differs between services (see ``presets``)."""

    base_url: str  # cloud: https, without a trailing slash; local: see local_port()
    default_model: str
    model_rule: Callable[[str], str | None] = lambda _model: None  # None: allowed
    key_hint: str = ""  # where the user gets a free key (shown when a key is missing)
    max_context_tokens: int = 8192
    kind: ProviderKind = ProviderKind.CLOUD

    def __post_init__(self) -> None:
        if self.kind is ProviderKind.LOCAL:
            local_port(self.base_url)
        elif not self.base_url.startswith("https://") or self.base_url.endswith("/"):
            raise ValueError("base_url must be https:// and must not end with '/'")

    @property
    def client_base(self) -> str:
        if self.kind is ProviderKind.LOCAL:
            return self.base_url + LOCAL_API_ROOT
        return self.base_url


# ---------------------------------------------------------------- local peer check


class LocalPeerError(httpx.ConnectError):
    """A local connection did not reach 127.0.0.1 on the expected port."""


class _PeerMismatch(httpcore.ConnectError):
    pass


class _CheckedBackend(httpcore.AsyncNetworkBackend):
    """Opens connections through ``inner`` and refuses any whose real peer address is
    not ``127.0.0.1:<port>``. Runs before the request line or body is written."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, port: int) -> None:
        self._inner = inner
        self._port = port

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        if host != LOCAL_HOST or port != self._port:
            raise _PeerMismatch("refused: not NOVA's local server address")
        stream = await self._inner.connect_tcp(
            host, port, timeout=timeout, local_address=local_address, socket_options=socket_options
        )
        peer: object = stream.get_extra_info("server_addr")
        if not (isinstance(peer, tuple) and tuple(peer[:2]) == (LOCAL_HOST, self._port)):  # pyright: ignore[reportUnknownArgumentType]
            await stream.aclose()
            raise _PeerMismatch("refused: the connection reached another address")
        return stream

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.AsyncNetworkStream:
        raise _PeerMismatch("refused: local AI never uses other socket types")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_HTTPCORE_ERRORS: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
    (_PeerMismatch, LocalPeerError),
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.LocalProtocolError, httpx.LocalProtocolError),
    (httpcore.UnsupportedProtocol, httpx.UnsupportedProtocol),
    (httpcore.ProxyError, httpx.ProxyError),
    (httpcore.TimeoutException, httpx.TimeoutException),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.ProtocolError, httpx.ProtocolError),
)


def _mapped(exc: Exception) -> Exception:
    for source, target in _HTTPCORE_ERRORS:
        if isinstance(exc, source):
            return target(str(exc))
    return exc


class _LocalResponseStream(httpx.AsyncByteStream):
    def __init__(self, inner: AsyncIterable[bytes]) -> None:
        self._inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for part in self._inner:
                yield part
        except httpcore.TimeoutException as exc:
            raise _mapped(exc) from exc
        except (httpcore.NetworkError, httpcore.ProtocolError) as exc:
            raise _mapped(exc) from exc

    async def aclose(self) -> None:
        close = getattr(self._inner, "aclose", None)
        if close is not None:
            await close()


def _default_backend() -> httpcore.AsyncNetworkBackend:
    # httpcore types AnyIOBackend loosely (it has a fallback stub); it is a real backend.
    return cast(httpcore.AsyncNetworkBackend, httpcore.AnyIOBackend())


class PeerCheckedTransport(httpx.AsyncBaseTransport):
    """The transport for local requests: plain HTTP to ``127.0.0.1:<port>`` only, no
    proxy, and a peer-address check on every new connection (C1)."""

    def __init__(self, port: int, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        local_url(port)
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=_CheckedBackend(backend or _default_backend(), port),
            max_connections=4,
            retries=0,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "http":
            raise LocalPeerError("refused: local AI uses plain http to 127.0.0.1 only")
        stream = request.stream
        if not isinstance(stream, httpx.AsyncByteStream):
            raise TypeError("a local request needs an async body")
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=stream,
            extensions=request.extensions,
        )
        try:
            response = await self._pool.handle_async_request(core_request)
        except Exception as exc:
            mapped = _mapped(exc)
            if mapped is exc:
                raise
            raise mapped from exc
        body = response.stream
        if not isinstance(body, AsyncIterable):
            raise TypeError("a local response needs an async body")
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_LocalResponseStream(body),
            extensions=dict(cast(Mapping[str, Any], response.extensions)),  # pyright: ignore[reportUnknownMemberType]
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class ChatCompletionsProvider(AIProvider):
    def __init__(
        self,
        provider_id: str,
        *,
        display_name: str,
        endpoint: Endpoint,
        key: KeySource,
        model: str | None = None,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        read_timeout_s: float = READ_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,  # tests only
        network_backend: httpcore.AsyncNetworkBackend | None = None,  # local; tests only
    ) -> None:
        super().__init__(
            provider_id,
            display_name=display_name,
            kind=endpoint.kind,
            capabilities=Capabilities(max_context_tokens=endpoint.max_context_tokens),
        )
        self._endpoint = endpoint
        self._key = key
        self._model = (model or endpoint.default_model).strip()
        refused = endpoint.model_rule(self._model)
        if refused:
            raise ValueError(refused)
        self._timeout = httpx.Timeout(
            connect=connect_timeout_s, read=read_timeout_s, write=connect_timeout_s, pool=5.0
        )
        self._transport = transport
        self._network_backend = network_backend
        self._key_checked_at: float | None = None
        self._key_saved = False

    @property
    def model(self) -> str:
        return self._model

    def setup_problem(self) -> str | None:
        """No API key saved (checked in Credential Manager at most every 30 s)."""
        now = time.monotonic()
        if self._key_checked_at is None or now - self._key_checked_at >= KEY_CHECK_INTERVAL_S:
            self._key_saved = self._key() is not None
            self._key_checked_at = now
        return None if self._key_saved else self._missing_key_message()

    def _missing_key_message(self) -> str:
        hint = f" {self._endpoint.key_hint}" if self._endpoint.key_hint else ""
        return f"No API key is saved for {self.display_name}.{hint}"

    # ------------------------------------------------------------ requests

    def _authorization(self) -> dict[str, str]:
        key = self._key()
        self._key_saved, self._key_checked_at = key is not None, time.monotonic()
        if key is None:
            raise AuthFailedError(self._missing_key_message(), provider_id=self.id)
        return {"Authorization": f"Bearer {key.reveal_for_request()}"}

    def _client(self) -> httpx.AsyncClient:
        if self._endpoint.kind is ProviderKind.LOCAL:
            transport = self._transport or PeerCheckedTransport(
                local_port(self._endpoint.base_url), self._network_backend
            )
            return httpx.AsyncClient(
                base_url=self._endpoint.client_base,
                timeout=self._timeout,
                transport=transport,
                headers={"User-Agent": USER_AGENT},
                follow_redirects=False,
                trust_env=False,  # no proxy may stand between NOVA and its own server
            )
        return httpx.AsyncClient(
            base_url=self._endpoint.client_base,
            timeout=self._timeout,
            transport=self._transport,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=False,  # a redirect could carry the key to another host
        )

    def _body(self, messages: Sequence[ChatMessage], options: ChatOptions) -> dict[str, Any]:
        model = (options.model or self._model).strip()
        refused = self._endpoint.model_rule(model)
        if refused:
            raise ModelUnavailableError(refused, provider_id=self.id)
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role.value, "content": m.content} for m in messages],
            "stream": True,
        }
        if options.temperature is not None:
            body["temperature"] = options.temperature
        if options.max_tokens is not None:
            body["max_tokens"] = options.max_tokens
        return body

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        if not messages:
            raise ValueError("A chat needs at least one message")
        body = self._body(messages, options)
        headers = self._authorization()  # before any connection: no key, no traffic
        try:
            async with (
                self._client() as client,
                client.stream("POST", "/chat/completions", json=body, headers=headers) as resp,
            ):
                if resp.status_code != 200:
                    raise await self._http_error(resp, body["model"])
                async for chunk in self._read_stream(resp):
                    yield chunk
        except AIError:
            raise
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from None

    async def _read_stream(self, resp: httpx.Response) -> AsyncIterator[ChatChunk]:
        finished = False
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue  # blank lines, ": keep-alive" comments, "event:" lines
            data = line[5:].strip()
            if data == "[DONE]":
                finished = True
                break
            event = _json(data)
            if event is None:
                raise ProviderUnavailableError(
                    f"{self.display_name} sent a reply NOVA could not read", provider_id=self.id
                )
            if "error" in event:
                raise ProviderUnavailableError(
                    f"{self.display_name} stopped with an error", provider_id=self.id
                )
            choice = _first_choice(event)
            if choice is None:
                continue
            text = _delta_text(choice)
            if text:
                yield ChatChunk(text)
            reason = choice.get("finish_reason")
            if reason == "content_filter":
                raise ContentRejectedError(
                    f"{self.display_name} refused to answer this message", provider_id=self.id
                )
            if reason:
                finished = True
        if not finished:
            raise ProviderUnavailableError(
                f"The reply from {self.display_name} ended early", provider_id=self.id
            )

    # ------------------------------------------------------------ errors

    async def _http_error(self, resp: httpx.Response, model: str | None = None) -> AIError:
        status = resp.status_code
        detail = await _error_detail(resp)
        log.warning("AI provider %s answered HTTP %d", self.id, status)
        name = self.display_name
        pid = self.id
        if status in (401, 403) or (status == 400 and "api key" in detail):
            return AuthFailedError(
                f"{name} refused the API key (HTTP {status}). Check or replace the key.",
                provider_id=pid,
            )
        if status == 402:
            return QuotaExhaustedError(
                f"{name} asks for payment (HTTP 402). NOVA uses free access only and never "
                "buys credits, so this provider is paused.",
                provider_id=pid,
            )
        if status == 404:
            return ModelUnavailableError(
                f"{name} does not offer the model '{model or self._model}' (HTTP 404). "
                "Choose another model in the [ai] settings.",
                provider_id=pid,
            )
        if status == 429:
            wait = _retry_after(resp.headers)
            if _looks_daily(detail):
                return QuotaExhaustedError(
                    f"{name}'s free allowance for today is used up (HTTP 429)",
                    provider_id=pid,
                    resets_at=_utc_midnight_after(datetime.now(UTC)),
                )
            return RateLimitedError(
                f"{name} is rate limiting requests (HTTP 429)",
                provider_id=pid,
                retry_after_s=wait,
            )
        if status == 400 and ("safety" in detail or ("content" in detail and "policy" in detail)):
            return ContentRejectedError(f"{name} refused to answer this message", provider_id=pid)
        if status >= 500:
            return ProviderUnavailableError(
                f"{name} has a problem on its side (HTTP {status})", provider_id=pid
            )
        return ProviderUnavailableError(
            f"{name} could not handle the request (HTTP {status})", provider_id=pid
        )

    def _transport_error(self, exc: httpx.HTTPError) -> AIError:
        log.warning("AI provider %s: connection problem (%s)", self.id, type(exc).__name__)
        name = self.display_name
        if self._endpoint.kind is ProviderKind.LOCAL:
            # Never "offline": the local server does not depend on the internet.
            if isinstance(exc, LocalPeerError):
                log.error("AI provider %s: local peer check failed; nothing was sent", self.id)
                return ProviderUnavailableError(
                    f"{name}: the connection did not reach NOVA's own local server, so "
                    "nothing was sent",
                    provider_id=self.id,
                )
            if isinstance(exc, httpx.TimeoutException) and not isinstance(
                exc, httpx.ConnectTimeout
            ):
                return ProviderUnavailableError(
                    f"{name} did not answer in time", provider_id=self.id
                )
            return ProviderUnavailableError(f"{name} is not reachable", provider_id=self.id)
        if isinstance(exc, httpx.ConnectTimeout | httpx.ConnectError):
            return NetworkOfflineError(f"Could not connect to {name}", provider_id=self.id)
        if isinstance(exc, httpx.TimeoutException):
            return ProviderUnavailableError(f"{name} did not answer in time", provider_id=self.id)
        return ProviderUnavailableError(f"The connection to {name} failed", provider_id=self.id)

    # ------------------------------------------------------------ health and models

    async def _get_models(self) -> httpx.Response:
        headers = self._authorization()
        async with self._client() as client:
            return await client.get("/models", headers=headers)

    async def health_check(self) -> ProviderHealth:
        """Asks the service for its model list. Sends a request only when called."""
        try:
            resp = await self._get_models()
        except AuthFailedError:
            return ProviderHealth.UNAUTHENTICATED
        except httpx.HTTPError as exc:
            log.warning("AI provider %s health check failed (%s)", self.id, type(exc).__name__)
            return ProviderHealth.UNAVAILABLE
        if resp.status_code == 200:
            return ProviderHealth.AVAILABLE
        if resp.status_code in (401, 403):
            return ProviderHealth.UNAUTHENTICATED
        if resp.status_code == 400 and "api key" in await _error_detail(resp):
            return ProviderHealth.UNAUTHENTICATED
        return ProviderHealth.UNAVAILABLE

    async def list_models(self) -> tuple[str, ...]:
        """The model ids the service lists (those the model rule allows)."""
        try:
            resp = await self._get_models()
        except AIError:
            raise
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from None
        if resp.status_code != 200:
            raise await self._http_error(resp)
        payload = _json(resp.text)
        items: object = payload.get("data") if payload is not None else None
        if not isinstance(items, list):
            return ()
        ids: list[str] = []
        for item in cast(list[object], items):
            if isinstance(item, dict):
                model_id = cast(dict[str, object], item).get("id")
                if isinstance(model_id, str) and self._endpoint.model_rule(model_id) is None:
                    ids.append(model_id.removeprefix("models/"))
        return tuple(sorted(ids))


# ---------------------------------------------------------------- helpers


def _json(text: str) -> dict[str, Any] | None:
    try:
        value: object = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None  # pyright: ignore[reportUnknownVariableType]


def _first_choice(event: Mapping[str, Any]) -> Mapping[str, Any] | None:
    choices: object = event.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return choices[0]  # pyright: ignore[reportUnknownVariableType]
    return None


def _delta_text(choice: Mapping[str, Any], name: str = "content") -> str:
    delta: object = choice.get("delta")
    if isinstance(delta, dict):
        content = cast(dict[str, object], delta).get(name)
        if isinstance(content, str):
            return content
    return ""


async def _error_detail(resp: httpx.Response) -> str:
    """The error body in lower case, for classification only: never shown or logged."""
    raw = b""
    try:
        if resp.is_stream_consumed:  # an ordinary (non-streamed) response
            raw = resp.content
        else:
            async for part in resp.aiter_bytes():
                raw += part
                if len(raw) >= MAX_ERROR_BODY_BYTES:
                    break
    except httpx.HTTPError:
        pass  # classify by the status code alone
    return raw[:MAX_ERROR_BODY_BYTES].decode("utf-8", errors="replace").lower()


def _retry_after(headers: httpx.Headers) -> float | None:
    raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(seconds, 0.0)


def _looks_daily(detail: str) -> bool:
    return any(word in detail for word in ("per day", "per-day", "perday", "daily"))


def _utc_midnight_after(moment: datetime) -> datetime:
    day = moment.astimezone(UTC).date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


async def local_health(
    port: int,
    *,
    timeout_s: float = 2.0,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> int | None:
    """The HTTP status of ``GET /health`` on NOVA's local server, or ``None`` if nothing
    answered. Sends **no key**: llama-server answers ``/health`` without one, so a
    program sitting on the port learns nothing from this probe."""
    timeout = httpx.Timeout(timeout_s)
    try:
        async with httpx.AsyncClient(
            base_url=local_url(port),
            timeout=timeout,
            transport=PeerCheckedTransport(port, network_backend),
            headers={"User-Agent": USER_AGENT},
            follow_redirects=False,
            trust_env=False,
        ) as client:
            resp = await client.get("/health")
    except httpx.HTTPError:
        return None
    return resp.status_code


@dataclass(frozen=True, slots=True)
class MeasuredReply:
    """One local generation with its timings (for the benchmark only)."""

    text: str = field(repr=False)
    first_token_s: float | None
    total_s: float
    timings: Mapping[str, float]
    reasoning_chars: int = 0  # hidden "thinking" text the server sent (should be 0)


def _local_client(
    port: int, key: RevealableKey, timeout_s: float, backend: httpcore.AsyncNetworkBackend | None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=local_url(port),
        timeout=httpx.Timeout(timeout_s, connect=5.0),
        transport=PeerCheckedTransport(port, backend),
        headers={
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {key.reveal_for_request()}",
        },
        follow_redirects=False,
        trust_env=False,
    )


async def local_measured_chat(
    port: int,
    key: RevealableKey,
    messages: Sequence[ChatMessage],
    *,
    max_tokens: int,
    seed: int,
    timeout_s: float = 600.0,
    clock: Callable[[], float] = time.perf_counter,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> MeasuredReply:
    """A deterministic local generation (temperature 0, fixed seed, no prompt cache),
    timed from the request to the first text and to the end, with llama-server's own
    ``timings`` from the last event. Raises ``httpx.HTTPError`` or ``ValueError``."""
    body: dict[str, Any] = {
        "messages": [{"role": m.role.value, "content": m.content} for m in messages],
        "stream": True,
        "temperature": 0,
        "seed": seed,
        "max_tokens": max_tokens,
        "cache_prompt": False,  # every repetition processes the whole prompt
    }
    parts: list[str] = []
    timings: dict[str, float] = {}
    first: float | None = None
    reasoning = 0
    began = clock()
    async with (
        _local_client(port, key, timeout_s, network_backend) as client,
        client.stream("POST", f"{LOCAL_API_ROOT}/chat/completions", json=body) as resp,
    ):
        if resp.status_code != 200:
            raise ValueError(f"the local server answered HTTP {resp.status_code}")
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            event = _json(data)
            if event is None:
                raise ValueError("the local server sent an unreadable event")
            raw: object = event.get("timings")
            if isinstance(raw, dict):
                for name, value in cast(dict[str, object], raw).items():
                    if isinstance(value, int | float) and not isinstance(value, bool):
                        timings[name] = float(value)
            choice = _first_choice(event)
            text = _delta_text(choice) if choice is not None else ""
            reasoning += len(_delta_text(choice, "reasoning_content")) if choice else 0
            if text:
                if first is None:
                    first = clock() - began
                parts.append(text)
    return MeasuredReply("".join(parts), first, clock() - began, timings, reasoning)


async def local_token_count(
    port: int,
    key: RevealableKey,
    text: str,
    *,
    timeout_s: float = 30.0,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> int:
    """How many tokens the loaded model makes of ``text`` (llama-server ``/tokenize``)."""
    async with _local_client(port, key, timeout_s, network_backend) as client:
        resp = await client.post("/tokenize", json={"content": text})
    payload = _json(resp.text) if resp.status_code == 200 else None
    tokens: object = payload.get("tokens") if payload is not None else None
    if not isinstance(tokens, list):
        raise ValueError(f"the local server could not count tokens (HTTP {resp.status_code})")
    return len(cast(list[object], tokens))
