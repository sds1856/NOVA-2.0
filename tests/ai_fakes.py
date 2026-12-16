"""A scripted AI provider: tests only, never part of NOVA itself (NOVA never fakes a
reply). Each call to ``chat()`` plays the next step of its script."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from nova.ai.errors import AIError
from nova.ai.provider import AIProvider
from nova.ai.types import (
    Capabilities,
    ChatChunk,
    ChatMessage,
    ChatOptions,
    ProviderHealth,
    ProviderKind,
)


@dataclass(frozen=True)
class Reply:
    """Stream these chunks, then (optionally) fail with ``then_fail``."""

    chunks: tuple[str, ...]
    then_fail: AIError | None = None


Step = Reply | AIError


@dataclass
class Call:
    messages: tuple[ChatMessage, ...]
    options: ChatOptions


class ScriptedProvider(AIProvider):
    def __init__(
        self,
        provider_id: str = "fake",
        *steps: Step,
        kind: ProviderKind = ProviderKind.CLOUD,
        health: ProviderHealth = ProviderHealth.AVAILABLE,
        capabilities: Capabilities | None = None,
    ) -> None:
        super().__init__(
            provider_id,
            display_name=f"Scripted {provider_id}",
            kind=kind,
            capabilities=capabilities,
        )
        self.script: list[Step] = list(steps)
        self.health = health
        self.calls: list[Call] = []
        self.closed = False

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        self.calls.append(Call(tuple(messages), options))
        if not self.script:
            raise AssertionError(f"{self.id}: no scripted step left")
        step = self.script.pop(0)
        if isinstance(step, AIError):
            if not step.provider_id:
                step.provider_id = self.id
            raise step
        for text in step.chunks:
            yield ChatChunk(text)
        if step.then_fail is not None:
            if not step.then_fail.provider_id:
                step.then_fail.provider_id = self.id
            raise step.then_fail

    async def health_check(self) -> ProviderHealth:
        return self.health

    async def aclose(self) -> None:
        self.closed = True
