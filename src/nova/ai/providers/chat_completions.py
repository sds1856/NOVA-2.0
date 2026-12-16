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
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, cast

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


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Everything that differs between services (see ``presets``)."""

    base_url: str  # https only, without a trailing slash
    default_model: str
    model_rule: Callable[[str], str | None] = lambda _model: None  # None: allowed
    key_hint: str = ""  # where the user gets a free key (shown when a key is missing)
    max_context_tokens: int = 8192

    def __post_init__(self) -> None:
        if not self.base_url.startswith("https://") or self.base_url.endswith("/"):
            raise ValueError("base_url must be https:// and must not end with '/'")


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
    ) -> None:
        super().__init__(
            provider_id,
            display_name=display_name,
            kind=ProviderKind.CLOUD,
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
        return httpx.AsyncClient(
            base_url=self._endpoint.base_url,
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


def _delta_text(choice: Mapping[str, Any]) -> str:
    delta: object = choice.get("delta")
    if isinstance(delta, dict):
        content = cast(dict[str, object], delta).get("content")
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
