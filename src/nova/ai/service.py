"""The AI service: the one entry point the rest of NOVA uses to get a reply (ADR-0007).

``AIService.reply()`` sends a command (``/help``, ``/time``, ...) to the Offline
Responder, which answers locally, and any other message to the AI router. When no AI
provider can answer, the reply is the Offline Responder's honest explanation; it is
never an invented answer. Every part of a reply says who wrote it: an AI provider (by
id) or NOVA itself.

The service also reports its health in plain words, so the status panel and
``nova --diagnose`` show the real state of the AI layer.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass

from nova.ai.errors import NoProviderAvailableError
from nova.ai.offline import OfflineResponder
from nova.ai.provider import AIProvider
from nova.ai.quota import CounterStore, DailyAllowance, QuotaTracker
from nova.ai.router import AIRouter, ProviderState, ProviderStatus, QuotaGate
from nova.ai.types import ChatMessage, ChatOptions, ProviderKind, Role
from nova.core.connectivity import ConnectivityMonitor, ConnectivityState
from nova.core.health import ServiceState

log = logging.getLogger("nova.ai")


@dataclass(frozen=True, slots=True)
class ReplyPart:
    """A piece of a reply. ``provider_id`` is ``None`` when NOVA itself wrote it (a
    built-in command or the "AI is unavailable" explanation), never an AI."""

    text: str
    provider_id: str | None
    command: str | None = None

    @property
    def by_ai(self) -> bool:
        return self.provider_id is not None

    def __repr__(self) -> str:  # never the text
        return (
            f"ReplyPart(provider_id={self.provider_id!r}, command={self.command!r}, "
            f"{len(self.text)} chars)"
        )


RouterFactory = Callable[[Sequence[AIProvider], QuotaGate | None], AIRouter]


class AIService:
    def __init__(
        self,
        *,
        router: AIRouter,
        responder: OfflineResponder,
        quota: QuotaTracker | None = None,
        problems: Sequence[str] = (),
        router_factory: RouterFactory | None = None,
        quota_factory: Callable[[Mapping[str, DailyAllowance]], QuotaTracker] | None = None,
    ) -> None:
        self._router = router
        self._responder = responder
        self._quota = quota
        self._problems = tuple(problems)
        self._router_factory = router_factory
        self._quota_factory = quota_factory

    def reconfigure(
        self,
        providers: Sequence[AIProvider],
        *,
        allowances: Mapping[str, DailyAllowance] | None = None,
        problems: Sequence[str] = (),
    ) -> None:
        """Use a new provider list (e.g. after the Providers page changed it). Call on the
        thread that runs the AI layer, between replies; a reply already streaming keeps
        the providers it started with. Health and cooldowns start fresh."""
        if self._router_factory is None:
            raise RuntimeError("This AI service cannot be reconfigured")
        if self._quota_factory is not None:
            self._quota = self._quota_factory(dict(allowances or {}))
        self._router = self._router_factory(providers, self._quota)
        self._problems = tuple(problems)

    @property
    def problems(self) -> tuple[str, ...]:
        """Set-up problems found at start (e.g. an unknown provider id). Safe to show."""
        return self._problems

    @property
    def router(self) -> AIRouter:
        return self._router

    @property
    def responder(self) -> OfflineResponder:
        return self._responder

    def status(self) -> tuple[ProviderStatus, ...]:
        return self._router.status()

    async def reply(
        self,
        text: str,
        history: Sequence[ChatMessage] = (),
        options: ChatOptions | None = None,
    ) -> AsyncIterator[ReplyPart]:
        """Answer ``text``, streaming the parts of the reply.

        Raises ``ValueError`` for an empty message. A reply that stops part-way
        (:class:`~nova.ai.errors.ReplyInterruptedError`) or a message a provider refused
        (:class:`~nova.ai.errors.ContentRejectedError`) is raised, so the caller can
        show it as such; it is never replaced by another answer.
        """
        message = text.strip()
        if not message:
            raise ValueError("The message is empty")
        if self._responder.is_command(message):
            answer = self._responder.respond(message)
            yield ReplyPart(answer.text, None, answer.command)
            return
        messages = (*history, ChatMessage(Role.USER, message))
        try:
            async for chunk in self._router.chat(messages, options):
                yield ReplyPart(chunk.text, chunk.provider_id)
        except NoProviderAvailableError as exc:
            log.info("No AI provider could answer: %s", exc)
            yield ReplyPart(self._responder.unavailable(exc).text, None)

    def health(self) -> tuple[ServiceState, str]:
        """The AI layer's state for the status panel and diagnostics (safe to show)."""
        providers = self._router.status()
        if self._problems:
            return ServiceState.DEGRADED, "AI settings problem: " + "; ".join(self._problems)
        if not providers:
            return ServiceState.OK, "no AI provider is set up; built-in commands only (/help)"
        ready = [p for p in providers if p.state is ProviderState.READY]
        total = len(providers)
        if ready:
            return ServiceState.OK, f"{len(ready)} of {total} AI providers ready"
        if self._router.local_only and all(p.kind is ProviderKind.CLOUD for p in providers):
            return (
                ServiceState.OK,
                "local only: cloud AI is turned off and no local AI is set up; "
                "built-in commands only (/help)",
            )
        first = next((p for p in providers if p.reason), None)
        why = f" ({first.display_name}: {first.reason})" if first is not None else ""
        return (
            ServiceState.DEGRADED,
            f"none of the {total} AI providers can answer now{why}; built-in commands only (/help)",
        )

    def prune_usage(self) -> int:
        """Delete old request counts (start-up housekeeping)."""
        return self._quota.prune() if self._quota is not None else 0

    async def aclose(self) -> None:
        await self._router.aclose()


def create_ai_service(
    *,
    providers: Sequence[AIProvider],
    local_only: bool,
    connectivity: ConnectivityMonitor,
    store: CounterStore,
    allowances: Mapping[str, DailyAllowance] | None = None,
    status: Callable[[], Sequence[tuple[str, str]]] = lambda: (),
    settings: Callable[[], Sequence[tuple[str, str]]] = lambda: (),
    problems: Sequence[str] = (),
) -> AIService:
    """Compose the AI layer from NOVA's core services.

    The router skips cloud providers as "offline" only while the connectivity monitor
    is actively checking (targets configured) and says OFFLINE: its probes then bring
    the state back to ONLINE. Without checks (the default) a failed request alone must
    not lock cloud AI out for good, so the providers' own cooldowns handle it. Every
    cloud failure or success is still reported to the monitor as a passive signal.
    """

    def make_router(chain: Sequence[AIProvider], gate: QuotaGate | None) -> AIRouter:
        return AIRouter(
            chain,
            local_only=local_only,
            is_offline=lambda: (
                connectivity.active and connectivity.state is ConnectivityState.OFFLINE
            ),
            network=connectivity,
            quota=gate,
        )

    def make_quota(limits: Mapping[str, DailyAllowance]) -> QuotaTracker:
        return QuotaTracker(store, dict(limits))

    quota = make_quota(allowances or {})
    holder: list[AIService] = []
    responder = OfflineResponder(
        providers=lambda: holder[0].status(), status=status, settings=settings
    )
    service = AIService(
        router=make_router(providers, quota),
        responder=responder,
        quota=quota,
        problems=problems,
        router_factory=make_router,
        quota_factory=make_quota,
    )
    holder.append(service)
    return service
