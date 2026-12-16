"""Normalized AI types (see ADR-0007).

Nothing outside a provider adapter ever sees a vendor's request or response format:
adapters translate to and from these types. They hold no secrets.

Privacy: message text is the user's private data. ``repr()`` of a message or chunk never
shows the text (only its length), so a message that ends up in a log line, a traceback
or a test failure does not leak what the user wrote.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import StrEnum

PROVIDER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def validate_provider_id(provider_id: str) -> str:
    if not PROVIDER_ID_PATTERN.fullmatch(provider_id):
        raise ValueError(
            f"Invalid provider id {provider_id[:40]!r}: use 1-32 lowercase letters, digits, "
            "'-' or '_', starting with a letter"
        )
    return provider_id


class Role(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Role
    content: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.role, Role):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"role must be a Role, not {type(self.role).__name__}")
        if not isinstance(self.content, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("content must be text")

    def __repr__(self) -> str:
        return f"ChatMessage(role={self.role.value}, {len(self.content)} chars)"


@dataclass(frozen=True, slots=True)
class ChatOptions:
    """What the caller asks for. ``None`` means "the provider's configured default"."""

    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None

    def __post_init__(self) -> None:
        if self.temperature is not None and not (
            math.isfinite(self.temperature) and 0.0 <= self.temperature <= 2.0
        ):
            raise ValueError("temperature must be between 0 and 2")
        if self.max_tokens is not None and not 1 <= self.max_tokens <= 1_000_000:
            raise ValueError("max_tokens must be between 1 and 1,000,000")


@dataclass(frozen=True, slots=True)
class ChatChunk:
    """One piece of a streamed reply."""

    text: str = field(repr=False)

    def __repr__(self) -> str:
        return f"ChatChunk({len(self.text)} chars)"


class ProviderKind(StrEnum):
    CLOUD = "cloud"  # sends the conversation over the internet
    LOCAL = "local"  # runs on this PC; never leaves it


@dataclass(frozen=True, slots=True)
class Capabilities:
    streaming: bool = True
    max_context_tokens: int = 8192
    vision: bool = False  # later phase
    tools: bool = False  # later phase

    def __post_init__(self) -> None:
        if self.max_context_tokens < 1:
            raise ValueError("max_context_tokens must be positive")


class ProviderHealth(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"  # down, unreachable or offline
    UNAUTHENTICATED = "unauthenticated"  # no key, or the key was refused
    UNKNOWN = "unknown"  # not checked yet
