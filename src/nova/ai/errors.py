"""Normalized AI errors (see ADR-0007).

Adapters turn every vendor error into one of these. Each class says how the router
reacts, so that policy lives in one place instead of in every adapter:

=========================  ===========  =================  ==========================
Error                      Retry once?  Try next provider  Provider skipped (cooldown)
=========================  ===========  =================  ==========================
RateLimitedError           no           yes                until ``retry_after``
QuotaExhaustedError        no           yes                until ``resets_at``
AuthFailedError            no           yes                until its key changes
ProviderUnavailableError   yes          yes                short, growing cooldown
ModelUnavailableError      no           yes                short, growing cooldown
NetworkOfflineError        no           yes (local only)   none: connectivity decides
ContentRejectedError       no           **no**             none
=========================  ===========  =================  ==========================

A rejected message is not shopped around to other providers. Messages are safe to show
the user and never contain a secret or the user's text.
"""

from __future__ import annotations

from datetime import datetime

from nova.core.errors import NovaError


class AIError(NovaError):
    """Base class: something went wrong while asking an AI provider."""

    retry_once = False
    try_next = True
    cools_down = False

    def __init__(self, message: str, *, provider_id: str = "", detail: str = "") -> None:
        super().__init__(message, detail=detail, recoverable=True)
        self.provider_id = provider_id


class RateLimitedError(AIError):
    """Too many requests right now; the provider asks to wait."""

    cools_down = True

    def __init__(
        self,
        message: str = "The AI provider is busy (rate limit)",
        *,
        provider_id: str = "",
        retry_after_s: float | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, provider_id=provider_id, detail=detail)
        self.retry_after_s = retry_after_s


class QuotaExhaustedError(AIError):
    """The free allowance is used up until the provider's reset time."""

    cools_down = True

    def __init__(
        self,
        message: str = "The AI provider's free allowance is used up",
        *,
        provider_id: str = "",
        resets_at: datetime | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, provider_id=provider_id, detail=detail)
        self.resets_at = resets_at


class AuthFailedError(AIError):
    """No API key, or the provider refused it."""

    cools_down = True


class ProviderUnavailableError(AIError):
    """The provider is down, timed out or answered with a server error."""

    retry_once = True
    cools_down = True


class ModelUnavailableError(AIError):
    """The configured model does not exist (any more) or this key may not use it."""

    cools_down = True


class NetworkOfflineError(AIError):
    """This PC cannot reach the internet."""


class ContentRejectedError(AIError):
    """The provider refused this message (its content policy)."""

    try_next = False


class NoProviderAvailableError(AIError):
    """No configured provider could answer. ``reasons`` says why, per provider."""

    try_next = False

    def __init__(self, message: str, *, reasons: dict[str, str], detail: str = "") -> None:
        super().__init__(message, detail=detail)
        self.reasons = dict(reasons)


class ReplyInterruptedError(AIError):
    """A reply stopped part-way. The part already received is kept in ``partial``; NOVA
    does not silently continue it with another provider."""

    try_next = False

    def __init__(
        self, message: str, *, provider_id: str, partial: str, cause: AIError, detail: str = ""
    ) -> None:
        super().__init__(message, provider_id=provider_id, detail=detail)
        self.partial = partial
        self.cause = cause

    def __repr__(self) -> str:  # never the partial text
        return (
            f"ReplyInterruptedError(provider_id={self.provider_id!r}, "
            f"{len(self.partial)} chars kept, cause={type(self.cause).__name__})"
        )
