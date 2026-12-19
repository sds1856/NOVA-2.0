"""M5.1: the AI layer's normalized types, errors and provider interface."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import pytest

from nova.ai import errors
from nova.ai.provider import AIProvider
from nova.ai.types import (
    Capabilities,
    ChatChunk,
    ChatMessage,
    ChatOptions,
    ProviderHealth,
    ProviderKind,
    Role,
    validate_provider_id,
)
from nova.core.errors import NovaError
from tests.ai_fakes import Reply, ScriptedProvider

PRIVATE = "my bank PIN is 4931 and my address is 12 Hidden Lane"


# ---------------------------------------------------------------- types


def test_message_repr_never_shows_the_users_text() -> None:
    message = ChatMessage(Role.USER, PRIVATE)
    for text in (repr(message), str(message), repr([message]), repr(ChatChunk(PRIVATE))):
        assert "4931" not in text
        assert "Hidden" not in text
    assert repr(message) == f"ChatMessage(role=user, {len(PRIVATE)} chars)"
    assert message.content == PRIVATE  # the text itself is intact


def test_message_rejects_a_plain_string_role_and_non_text_content() -> None:
    with pytest.raises(TypeError):
        ChatMessage("user", "hi")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ChatMessage(Role.USER, b"hi")  # type: ignore[arg-type]


@pytest.mark.parametrize("good", ["groq", "a", "open-router_2", "x" * 32])
def test_valid_provider_ids(good: str) -> None:
    assert validate_provider_id(good) == good


@pytest.mark.parametrize("bad", ["", "Groq", "1abc", "has space", "x" * 33, "a/b", "a.b"])
def test_invalid_provider_ids(bad: str) -> None:
    with pytest.raises(ValueError, match="Invalid provider id"):
        validate_provider_id(bad)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"temperature": -0.1},
        {"temperature": 2.1},
        {"temperature": float("nan")},
        {"max_tokens": 0},
        {"max_tokens": 1_000_001},
    ],
)
def test_options_are_validated(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must be between"):
        ChatOptions(**kwargs)  # type: ignore[arg-type]


def test_default_options_mean_the_providers_defaults() -> None:
    assert ChatOptions() == ChatOptions(model=None, temperature=None, max_tokens=None)


def test_capabilities_reject_a_non_positive_context() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        Capabilities(max_context_tokens=0)


# ---------------------------------------------------------------- errors


def test_every_ai_error_is_a_recoverable_nova_error() -> None:
    for error in (
        errors.RateLimitedError(retry_after_s=3),
        errors.QuotaExhaustedError(resets_at=datetime(2026, 12, 17, tzinfo=UTC)),
        errors.AuthFailedError("No API key"),
        errors.ProviderUnavailableError("Down"),
        errors.NetworkOfflineError("Offline"),
        errors.ContentRejectedError("Refused"),
    ):
        assert isinstance(error, NovaError)
        assert error.recoverable


@pytest.mark.parametrize(
    ("error", "retry_once", "try_next", "cools_down"),
    [
        (errors.RateLimitedError(), False, True, True),
        (errors.QuotaExhaustedError(), False, True, True),
        (errors.AuthFailedError("x"), False, True, True),
        (errors.ProviderUnavailableError("x"), True, True, True),
        (errors.NetworkOfflineError("x"), False, True, False),
        (errors.ContentRejectedError("x"), False, False, False),
    ],
)
def test_each_error_carries_the_routers_policy(
    error: errors.AIError, retry_once: bool, try_next: bool, cools_down: bool
) -> None:
    assert (error.retry_once, error.try_next, error.cools_down) == (
        retry_once,
        try_next,
        cools_down,
    )


def test_an_interrupted_reply_keeps_the_part_received_but_never_shows_it() -> None:
    cause = errors.ProviderUnavailableError("Connection lost", provider_id="a")
    error = errors.ReplyInterruptedError(
        "The reply stopped part-way", provider_id="a", partial=PRIVATE, cause=cause
    )
    assert error.partial == PRIVATE
    assert not error.try_next  # never silently continued by another provider
    for text in (str(error), repr(error), error.message):
        assert "4931" not in text
    assert "ProviderUnavailableError" in repr(error)


def test_no_provider_error_lists_the_reason_per_provider() -> None:
    reasons = {"a": "rate limited", "b": "no API key"}
    error = errors.NoProviderAvailableError("No AI provider could answer", reasons=reasons)
    reasons["c"] = "changed later"
    assert error.reasons == {"a": "rate limited", "b": "no API key"}  # a copy


# ---------------------------------------------------------------- provider interface


def test_the_interface_cannot_be_used_without_chat_and_health_check() -> None:
    class Incomplete(AIProvider):
        pass

    with pytest.raises(TypeError):
        Incomplete("x", display_name="X", kind=ProviderKind.LOCAL)  # type: ignore[abstract]


class _Minimal(AIProvider):
    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        yield ChatChunk("ok")

    async def health_check(self) -> ProviderHealth:
        return ProviderHealth.UNKNOWN


async def test_a_minimal_provider_has_safe_defaults() -> None:
    provider = _Minimal("local-x", display_name="  Local X  ", kind=ProviderKind.LOCAL)
    assert provider.id == "local-x"
    assert provider.display_name == "Local X"
    assert provider.kind is ProviderKind.LOCAL
    assert provider.capabilities == Capabilities()
    assert await provider.list_models() == ()
    await provider.aclose()
    assert repr(provider) == "_Minimal(id='local-x', kind=local)"
    chunks = [c.text async for c in provider.chat([ChatMessage(Role.USER, "hi")], ChatOptions())]
    assert chunks == ["ok"]


def test_a_provider_needs_a_valid_id_and_a_name() -> None:
    with pytest.raises(ValueError, match="Invalid provider id"):
        _Minimal("Bad Id", display_name="X", kind=ProviderKind.CLOUD)
    with pytest.raises(ValueError, match="display_name"):
        _Minimal("ok", display_name="   ", kind=ProviderKind.CLOUD)


async def test_the_scripted_provider_streams_then_fails_as_told() -> None:
    lost = errors.ProviderUnavailableError("Connection lost")
    provider = ScriptedProvider("a", Reply(("Hel", "lo")), Reply(("Par",), then_fail=lost))
    messages = [ChatMessage(Role.USER, "hi")]
    assert [c.text async for c in provider.chat(messages, ChatOptions())] == ["Hel", "lo"]
    received: list[str] = []

    async def drain() -> None:
        async for chunk in provider.chat(messages, ChatOptions()):
            received.append(chunk.text)

    with pytest.raises(errors.ProviderUnavailableError) as raised:
        await drain()
    assert received == ["Par"]
    assert raised.value.provider_id == "a"  # filled in for the router
    assert len(provider.calls) == 2
