"""The AI router: an ordered fallback chain with a circuit breaker (see ADR-0007).

``AIRouter.chat()`` asks the configured providers in order and streams the first reply
that starts. A provider is skipped when:

* it is a cloud provider and ``privacy.local_only`` is on (never called at all);
* it is a cloud provider and NOVA knows the PC is offline;
* it is cooling down after a rate limit, a used-up allowance or repeated outages;
* its API key is missing or was refused (until the key changes: :meth:`reset`);
* the quota gate says its free allowance is used up (M5.3).

Each normalized error carries the policy (:mod:`nova.ai.errors`): a transient failure
is retried once after a short backoff, then the next provider is tried. There are no
retry loops. A message the provider refused is not sent to another provider, and a reply
that fails part-way is never continued by another one: the part received is kept in a
:class:`~nova.ai.errors.ReplyInterruptedError`.

The router never logs message text, and every reason it reports is safe to show.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from nova.ai.errors import (
    AIError,
    AuthFailedError,
    NetworkOfflineError,
    NoProviderAvailableError,
    ProviderUnavailableError,
    QuotaExhaustedError,
    RateLimitedError,
    ReplyInterruptedError,
)
from nova.ai.provider import AIProvider
from nova.ai.types import ChatMessage, ChatOptions, ProviderKind

log = logging.getLogger("nova.ai")

DEFAULT_COOLDOWN_S = 30.0  # outage or rate limit without a retry-after
MAX_COOLDOWN_S = 600.0  # longest outage cooldown (10 min)
QUOTA_FALLBACK_S = 3600.0  # allowance used up, reset time unknown
LONGEST_WAIT_S = 86_400.0  # never trust a provider asking to wait more than a day
RETRY_BACKOFF_S = 1.0


class NetworkReporter(Protocol):
    """What the router tells the connectivity monitor (passive signals, ADR-0003)."""

    def report_network_failure(self) -> None: ...

    def report_network_success(self) -> None: ...


class QuotaGate(Protocol):
    """Local request counting (M5.3)."""

    def remaining_reason(self, provider_id: str) -> str | None:
        """``None`` when a request is allowed, else why not (safe to show)."""
        ...

    def record_request(self, provider_id: str) -> None: ...


class ProviderState(StrEnum):
    READY = "ready"
    COOLING_DOWN = "cooling_down"
    KEY_REFUSED = "key_refused"
    QUOTA_USED_UP = "quota_used_up"
    NOT_SET_UP = "not_set_up"  # e.g. no API key saved: never contacted
    LOCAL_ONLY = "local_only"  # cloud provider while privacy.local_only is on
    OFFLINE = "offline"  # cloud provider while the PC is offline


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    provider_id: str
    display_name: str
    kind: ProviderKind
    state: ProviderState
    reason: str  # safe to show; "" when ready
    available_at: float | None  # wall-clock seconds, while cooling down
    last_error: str  # safe to show; "" if none


@dataclass(frozen=True, slots=True)
class RoutedChunk:
    """A piece of a reply, with the provider that wrote it (shown to the user)."""

    provider_id: str
    text: str

    def __repr__(self) -> str:  # never the text
        return f"RoutedChunk(provider_id={self.provider_id!r}, {len(self.text)} chars)"


@dataclass
class _Health:
    cooldown_until: float = 0.0
    failures: int = 0
    key_refused: bool = False
    last_error: str = ""


class AIRouter:
    def __init__(
        self,
        providers: Sequence[AIProvider],
        *,
        local_only: bool = False,
        is_offline: Callable[[], bool] = lambda: False,
        network: NetworkReporter | None = None,
        quota: QuotaGate | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_backoff_s: float = RETRY_BACKOFF_S,
    ) -> None:
        ids = [p.id for p in providers]
        if len(set(ids)) != len(ids):
            raise ValueError("Each AI provider needs its own id")
        self._providers = tuple(providers)
        self._local_only = local_only
        self._is_offline = is_offline
        self._network = network
        self._quota = quota
        self._clock = clock
        self._sleep = sleep
        self._retry_backoff_s = retry_backoff_s
        self._health = {p.id: _Health() for p in self._providers}

    @property
    def providers(self) -> tuple[AIProvider, ...]:
        return self._providers

    @property
    def local_only(self) -> bool:
        return self._local_only

    # ------------------------------------------------------------ status

    def status(self) -> tuple[ProviderStatus, ...]:
        return tuple(self._status_of(p) for p in self._providers)

    def _status_of(self, provider: AIProvider) -> ProviderStatus:
        health = self._health[provider.id]
        state, reason, until = self._skip_reason(provider)
        return ProviderStatus(
            provider_id=provider.id,
            display_name=provider.display_name,
            kind=provider.kind,
            state=state,
            reason=reason,
            available_at=until,
            last_error=health.last_error,
        )

    def _skip_reason(self, provider: AIProvider) -> tuple[ProviderState, str, float | None]:
        health = self._health[provider.id]
        cloud = provider.kind is ProviderKind.CLOUD
        if cloud and self._local_only:
            return ProviderState.LOCAL_ONLY, "Cloud AI is turned off (local only)", None
        problem = provider.setup_problem()
        if problem:
            return ProviderState.NOT_SET_UP, problem, None
        if health.key_refused:
            return ProviderState.KEY_REFUSED, "Its API key is missing or was refused", None
        now = self._clock()
        if health.cooldown_until > now:
            wait = math.ceil(health.cooldown_until - now)
            return (
                ProviderState.COOLING_DOWN,
                f"Paused for {wait} s after: {health.last_error}",
                health.cooldown_until,
            )
        if cloud and self._is_offline():
            return ProviderState.OFFLINE, "This PC is offline", None
        if self._quota is not None:
            used_up = self._quota.remaining_reason(provider.id)
            if used_up:
                return ProviderState.QUOTA_USED_UP, used_up, None
        return ProviderState.READY, "", None

    def reset(self, provider_id: str) -> None:
        """Forget a provider's failures (e.g. after its API key changed)."""
        self._health[provider_id] = _Health()

    # ------------------------------------------------------------ chat

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions | None = None
    ) -> AsyncIterator[RoutedChunk]:
        """Stream a reply from the first provider that can answer.

        Raises :class:`NoProviderAvailableError` (with the reason for every provider),
        :class:`ReplyInterruptedError` (the reply stopped part-way) or the provider's
        :class:`~nova.ai.errors.ContentRejectedError`.
        """
        options = options or ChatOptions()
        messages = tuple(messages)
        if not messages:
            raise ValueError("chat() needs at least one message")
        reasons: dict[str, str] = {}
        offline_seen = False  # a cloud provider found the PC offline during this request
        for provider in self._providers:
            state, reason, _ = self._skip_reason(provider)
            if (
                state is ProviderState.READY
                and offline_seen
                and provider.kind is ProviderKind.CLOUD
            ):
                state, reason = ProviderState.OFFLINE, "This PC is offline"
            if state is not ProviderState.READY:
                reasons[provider.id] = reason
                continue
            attempts = 0
            while True:
                attempts += 1
                received: list[str] = []
                try:
                    if self._quota is not None:
                        self._quota.record_request(provider.id)
                    async for chunk in provider.chat(messages, options):
                        received.append(chunk.text)
                        yield RoutedChunk(provider.id, chunk.text)
                except AIError as error:
                    if not received and error.retry_once and attempts == 1:
                        log.info(
                            "AI provider %s: %s (%s); retrying once",
                            provider.id,
                            error.message,
                            type(error).__name__,
                        )
                        await self._sleep(self._retry_backoff_s)
                        continue
                    self._failed(provider, error)
                    if received:
                        raise ReplyInterruptedError(
                            "The reply stopped part-way",
                            provider_id=provider.id,
                            partial="".join(received),
                            cause=error,
                        ) from error
                    if not error.try_next:
                        raise
                    if isinstance(error, NetworkOfflineError):
                        offline_seen = offline_seen or provider.kind is ProviderKind.CLOUD
                    reasons[provider.id] = error.message
                    break
                except Exception as error:  # a broken adapter: never crash, never leak
                    log.error(
                        "AI provider %s failed unexpectedly (%s)",
                        provider.id,
                        type(error).__name__,
                    )
                    unexpected = ProviderUnavailableError(
                        "The AI provider failed unexpectedly", provider_id=provider.id
                    )
                    self._failed(provider, unexpected)
                    if received:
                        raise ReplyInterruptedError(
                            "The reply stopped part-way",
                            provider_id=provider.id,
                            partial="".join(received),
                            cause=unexpected,
                        ) from None
                    reasons[provider.id] = unexpected.message
                    break
                else:
                    self._succeeded(provider)
                    return
        if not self._providers:
            message = "No AI provider is set up"
        elif self._local_only and all(p.kind is ProviderKind.CLOUD for p in self._providers):
            message = "Cloud AI is turned off and no local AI is set up"
        else:
            message = "No AI provider could answer"
        raise NoProviderAvailableError(message, reasons=reasons)

    def _succeeded(self, provider: AIProvider) -> None:
        self._health[provider.id] = _Health()
        if provider.kind is ProviderKind.CLOUD and self._network is not None:
            self._network.report_network_success()

    def _failed(self, provider: AIProvider, error: AIError) -> None:
        health = self._health[provider.id]
        health.last_error = error.message
        health.failures += 1
        now = self._clock()
        if isinstance(error, AuthFailedError):
            health.key_refused = True
        elif isinstance(error, RateLimitedError):
            wait = error.retry_after_s if error.retry_after_s is not None else DEFAULT_COOLDOWN_S
            health.cooldown_until = now + min(max(wait, 1.0), LONGEST_WAIT_S)
        elif isinstance(error, QuotaExhaustedError):
            if error.resets_at is not None:
                wait = error.resets_at.timestamp() - now
            else:
                wait = QUOTA_FALLBACK_S
            health.cooldown_until = now + min(max(wait, 1.0), LONGEST_WAIT_S)
        elif error.cools_down:  # outages: 30 s, 60 s, 120 s ... up to 10 min
            wait = DEFAULT_COOLDOWN_S * 2 ** min(health.failures - 1, 10)
            health.cooldown_until = now + min(wait, MAX_COOLDOWN_S)
        if (
            isinstance(error, NetworkOfflineError)
            and provider.kind is ProviderKind.CLOUD
            and self._network is not None
        ):
            self._network.report_network_failure()
        log.warning("AI provider %s: %s (%s)", provider.id, error.message, type(error).__name__)

    async def aclose(self) -> None:
        for provider in self._providers:
            try:
                await provider.aclose()
            except Exception as error:  # closing must never stop NOVA from stopping
                log.warning(
                    "AI provider %s did not close cleanly (%s)",
                    provider.id,
                    type(error).__name__,
                )
