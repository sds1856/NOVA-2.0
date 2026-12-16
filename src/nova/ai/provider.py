"""The ``AIProvider`` interface (see ADR-0007).

Every AI backend, cloud or local, implements this one contract. The router and the rest
of NOVA only ever use it, so adding, removing or reordering providers is a configuration
change, never a change to NOVA's core.

Rules for implementations (adapters, from M6):

* ``chat()`` is an async generator of :class:`ChatChunk`. Any failure, before or during
  the reply, is raised as a normalized :class:`~nova.ai.errors.AIError`; vendor
  exceptions and response bodies never leave the adapter.
* ``health_check()`` never raises; it reports what it found.
* A provider never logs message text, and never logs or returns its API key.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence

from nova.ai.types import (
    Capabilities,
    ChatChunk,
    ChatMessage,
    ChatOptions,
    ProviderHealth,
    ProviderKind,
    validate_provider_id,
)


class AIProvider(ABC):
    def __init__(
        self,
        provider_id: str,
        *,
        display_name: str,
        kind: ProviderKind,
        capabilities: Capabilities | None = None,
    ) -> None:
        self._id = validate_provider_id(provider_id)
        if not display_name.strip():
            raise ValueError("display_name must not be empty")
        self._display_name = display_name.strip()
        self._kind = kind
        self._capabilities = capabilities or Capabilities()

    @property
    def id(self) -> str:
        return self._id

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def kind(self) -> ProviderKind:
        return self._kind

    @property
    def capabilities(self) -> Capabilities:
        return self._capabilities

    @abstractmethod
    def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        """Stream the reply to ``messages``. Raises :class:`~nova.ai.errors.AIError`."""

    @abstractmethod
    async def health_check(self) -> ProviderHealth:
        """Whether the provider can answer now. Never raises."""

    def setup_problem(self) -> str | None:
        """Why this provider cannot be used yet, found WITHOUT contacting it (for
        example: no API key saved). ``None`` when it is ready to be tried. Safe to show."""
        return None

    async def list_models(self) -> tuple[str, ...]:
        """The models this provider offers, if it can tell (optional)."""
        return ()

    async def aclose(self) -> None:  # noqa: B027 - optional hook, a no-op by default
        """Release connections. Called once when NOVA stops."""

    def __repr__(self) -> str:
        return f"{type(self).__name__}(id={self._id!r}, kind={self._kind.value})"
