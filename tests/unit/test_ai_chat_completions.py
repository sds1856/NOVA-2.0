"""M6: contract tests for the cloud adapter, offline.

Every test runs the real adapter against ``httpx.MockTransport``: requests are checked
and answered in-process, so these tests never touch the network. The answers imitate
what the services send; they are never used as real AI replies.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from nova.ai import errors
from nova.ai.providers import (
    ProviderChoice,
    build_providers,
    key_name,
    known_provider_ids,
    privacy_notes,
)
from nova.ai.providers.chat_completions import ChatCompletionsProvider, Endpoint
from nova.ai.providers.presets import PRESETS
from nova.ai.router import AIRouter, ProviderState
from nova.ai.types import ChatMessage, ChatOptions, ProviderHealth, Role
from nova.core.secret_store import SecretValue

KEY = "test-dummy-key-not-real-0123456789"
HELLO = [ChatMessage(Role.USER, "hello")]
Handler = Callable[[httpx.Request], httpx.Response]


class FakeKey:
    def __init__(self, value: str = KEY) -> None:
        self.value = value
        self.reveals = 0

    def reveal_for_request(self) -> str:
        self.reveals += 1
        return self.value


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def sse(*events: object, done: bool = True) -> bytes:
    lines = [f"data: {json.dumps(e)}\n\n" for e in events]
    if done:
        lines.append("data: [DONE]\n\n")
    return "".join(lines).encode()


def delta(text: str, finish: str | None = None) -> dict[str, object]:
    return {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}]}


def streaming(*events: object, done: bool = True) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=sse(*events, done=done), headers={"content-type": "text/event-stream"}
        )

    return handler


def status(code: int, body: object = None, headers: dict[str, str] | None = None) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(code, json=body or {"error": {"message": "x"}}, headers=headers)

    return handler


def raising(exc: Exception) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def provider(
    handler: Handler,
    *,
    key: FakeKey | SecretValue | None = None,
    preset: str = "groq",
    model: str | None = None,
) -> tuple[ChatCompletionsProvider, Recorder]:
    recorder = Recorder(handler)
    found = PRESETS[preset]
    the_key = FakeKey() if key is None else key
    p = ChatCompletionsProvider(
        preset,
        display_name=found.display_name,
        endpoint=found.endpoint,
        key=lambda: the_key,
        model=model,
        transport=httpx.MockTransport(recorder),
    )
    return p, recorder


async def reply(p: ChatCompletionsProvider, options: ChatOptions | None = None) -> str:
    return "".join([c.text async for c in p.chat(HELLO, options or ChatOptions())])


# ---------------------------------------------------------------- requests


async def test_a_streamed_reply_is_read_chunk_by_chunk() -> None:
    p, rec = provider(streaming(delta("Hel"), delta("lo"), delta("", "stop")))
    assert await reply(p, ChatOptions(temperature=0.5, max_tokens=50)) == "Hello"
    request = rec.requests[0]
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["user-agent"].startswith("NOVA/")
    assert json.loads(request.content) == {
        "model": "llama-3.3-70b-versatile",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "temperature": 0.5,
        "max_tokens": 50,
    }


@pytest.mark.parametrize("pid", ["groq", "gemini", "openrouter"])
async def test_every_preset_posts_to_its_own_https_endpoint(pid: str) -> None:
    p, rec = provider(streaming(delta("ok", "stop")), preset=pid)
    assert await reply(p) == "ok"
    url = rec.requests[0].url
    assert url.scheme == "https"
    assert str(url) == PRESETS[pid].endpoint.base_url + "/chat/completions"


async def test_comments_and_blank_lines_in_the_stream_are_ignored() -> None:
    body = b": OPENROUTER PROCESSING\n\nevent: x\ndata: " + json.dumps(delta("hi", "stop")).encode()
    body += b"\n\ndata: [DONE]\n\n"

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    p, _ = provider(handler, preset="openrouter")
    assert await reply(p) == "hi"


async def test_the_model_can_be_changed_per_request_and_in_settings() -> None:
    p, rec = provider(streaming(delta("x", "stop")), model="other-model")
    await reply(p)
    await reply(p, ChatOptions(model="per-request"))
    models = [json.loads(r.content)["model"] for r in rec.requests]
    assert models == ["other-model", "per-request"]


async def test_a_real_secret_value_is_revealed_only_for_the_request() -> None:
    secret = SecretValue("ai/groq", KEY)
    p, rec = provider(streaming(delta("x", "stop")), key=secret)
    await reply(p)
    assert rec.requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in repr(p)


# ---------------------------------------------------------------- no key, no traffic


async def test_without_a_key_nothing_is_sent() -> None:
    recorder = Recorder(streaming(delta("x", "stop")))
    found = PRESETS["groq"]
    p = ChatCompletionsProvider(
        "groq",
        display_name="Groq",
        endpoint=found.endpoint,
        key=lambda: None,
        transport=httpx.MockTransport(recorder),
    )
    with pytest.raises(errors.AuthFailedError, match="No API key is saved for Groq") as caught:
        await reply(p)
    assert "nova --set-key groq" in caught.value.message
    assert recorder.requests == []
    assert await p.health_check() is ProviderHealth.UNAUTHENTICATED
    assert recorder.requests == []


async def test_openrouter_refuses_paid_models_before_sending() -> None:
    with pytest.raises(ValueError, match="only free OpenRouter models"):
        provider(streaming(), preset="openrouter", model="some/paid-model")
    p, rec = provider(streaming(delta("x", "stop")), preset="openrouter")
    with pytest.raises(errors.ModelUnavailableError, match="could cost money"):
        await reply(p, ChatOptions(model="some/paid-model"))
    assert rec.requests == []


def test_endpoints_must_use_https() -> None:
    with pytest.raises(ValueError, match="https"):
        Endpoint(base_url="http://example.invalid/v1", default_model="m")


# ---------------------------------------------------------------- failures


@pytest.mark.parametrize(
    ("handler", "error", "message"),
    [
        (status(401), errors.AuthFailedError, "refused the API key"),
        (status(403), errors.AuthFailedError, "refused the API key"),
        (
            status(400, {"error": {"message": "API key not valid. Please pass a valid API key."}}),
            errors.AuthFailedError,
            "refused the API key",
        ),
        (status(402), errors.QuotaExhaustedError, "never buys credits"),
        (status(404), errors.ModelUnavailableError, "does not offer the model"),
        (status(429), errors.RateLimitedError, "rate limiting"),
        (status(500), errors.ProviderUnavailableError, "problem on its side"),
        (status(503), errors.ProviderUnavailableError, "problem on its side"),
        (status(400), errors.ProviderUnavailableError, "could not handle the request"),
        (
            status(400, {"error": {"message": "blocked by safety settings"}}),
            errors.ContentRejectedError,
            "refused to answer",
        ),
        (raising(httpx.ConnectError("dns")), errors.NetworkOfflineError, "Could not connect"),
        (raising(httpx.ConnectTimeout("t")), errors.NetworkOfflineError, "Could not connect"),
        (raising(httpx.ReadTimeout("t")), errors.ProviderUnavailableError, "did not answer"),
        (raising(httpx.RemoteProtocolError("x")), errors.ProviderUnavailableError, "failed"),
    ],
)
async def test_failures_become_normalized_errors(
    handler: Handler, error: type[errors.AIError], message: str
) -> None:
    p, _ = provider(handler)
    with pytest.raises(error, match=message) as caught:
        await reply(p)
    assert type(caught.value) is error
    assert caught.value.provider_id == "groq"


async def test_rate_limits_carry_retry_after() -> None:
    p, _ = provider(status(429, headers={"retry-after": "17"}))
    with pytest.raises(errors.RateLimitedError) as caught:
        await reply(p)
    assert caught.value.retry_after_s == 17.0


async def test_a_used_up_daily_allowance_pauses_until_utc_midnight() -> None:
    body = {"error": {"message": "Rate limit exceeded: free-models-per-day", "code": 429}}
    p, _ = provider(status(429, body), preset="openrouter")
    with pytest.raises(errors.QuotaExhaustedError) as caught:
        await reply(p)
    resets = caught.value.resets_at
    assert resets is not None
    assert resets > datetime.now(UTC)
    assert (resets.hour, resets.minute, resets.tzinfo) == (0, 0, UTC)


async def test_error_bodies_and_keys_never_reach_messages_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    leaked = f"Incorrect API key provided: {KEY}"
    p, _ = provider(status(401, {"error": {"message": leaked}}))
    caplog.set_level(logging.DEBUG)
    with pytest.raises(errors.AuthFailedError) as caught:
        await reply(p)
    assert KEY not in str(caught.value)
    assert KEY not in repr(caught.value)
    assert "Incorrect" not in str(caught.value)
    assert KEY not in caplog.text
    assert "hello" not in caplog.text


async def test_a_redirect_is_not_followed() -> None:
    p, rec = provider(status(307, headers={"location": "https://elsewhere.invalid/"}))
    with pytest.raises(errors.ProviderUnavailableError):
        await reply(p)
    assert len(rec.requests) == 1


async def test_a_stream_without_an_end_is_reported_as_cut_off() -> None:
    p, _ = provider(streaming(delta("Hel"), done=False))
    with pytest.raises(errors.ProviderUnavailableError, match="ended early"):
        await reply(p)


async def test_an_error_inside_the_stream_is_raised() -> None:
    p, _ = provider(streaming(delta("Hel"), {"error": {"message": "overloaded"}}))
    with pytest.raises(errors.ProviderUnavailableError, match="stopped with an error"):
        await reply(p)


async def test_unreadable_stream_data_is_raised() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"data: {not json\n\n")

    p, _ = provider(handler)
    with pytest.raises(errors.ProviderUnavailableError, match="could not read"):
        await reply(p)


async def test_a_content_filter_stop_is_a_refusal() -> None:
    p, _ = provider(streaming(delta("", "content_filter")))
    with pytest.raises(errors.ContentRejectedError):
        await reply(p)


# ---------------------------------------------------------------- with the router


async def test_a_partial_reply_is_kept_when_the_stream_breaks() -> None:
    p, _ = provider(streaming(delta("Hel"), done=False))
    router = AIRouter([p])
    with pytest.raises(errors.ReplyInterruptedError) as caught:
        async for _ in router.chat(HELLO):
            pass
    assert caught.value.partial == "Hel"


async def test_the_router_falls_back_and_pauses_a_refused_key() -> None:
    bad, _ = provider(status(401))
    good, _ = provider(streaming(delta("ok", "stop")), preset="gemini")
    router = AIRouter([bad, good], retry_backoff_s=0)
    chunks = [(c.provider_id, c.text) async for c in router.chat(HELLO)]
    assert chunks == [("gemini", "ok")]
    assert router.status()[0].state is ProviderState.KEY_REFUSED


async def test_local_only_sends_nothing_to_cloud_adapters() -> None:
    p, rec = provider(streaming(delta("x", "stop")))
    router = AIRouter([p], local_only=True)
    with pytest.raises(errors.NoProviderAvailableError):
        async for _ in router.chat(HELLO):
            pass
    assert rec.requests == []


# ---------------------------------------------------------------- health and models


async def test_health_check_and_model_list() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(
            200, json={"data": [{"id": "b-model:free"}, {"id": "a-paid"}, {"id": "c:free"}]}
        )

    p, _ = provider(handler, preset="openrouter")
    assert await p.health_check() is ProviderHealth.AVAILABLE
    assert await p.list_models() == ("b-model:free", "c:free")  # paid models hidden


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (status(401), ProviderHealth.UNAUTHENTICATED),
        (status(400, {"error": {"message": "API key not valid"}}), ProviderHealth.UNAUTHENTICATED),
        (status(500), ProviderHealth.UNAVAILABLE),
        (raising(httpx.ConnectError("x")), ProviderHealth.UNAVAILABLE),
    ],
)
async def test_health_check_never_raises(handler: Handler, expected: ProviderHealth) -> None:
    p, _ = provider(handler)
    assert await p.health_check() is expected


# ---------------------------------------------------------------- building from settings


@pytest.fixture
def keys() -> dict[str, FakeKey]:
    return {key_name("groq"): FakeKey()}


def test_build_providers_from_choices(keys: dict[str, FakeKey]) -> None:
    built = build_providers(
        [
            ProviderChoice("openrouter"),
            ProviderChoice("groq", model="llama-3.1-8b-instant", daily_requests=100),
            ProviderChoice("groq"),
            ProviderChoice("nosuch"),
            ProviderChoice("gemini"),
        ],
        keys.get,
        connect_timeout_s=5,
        read_timeout_s=30,
    )
    assert [p.id for p in built.providers] == ["openrouter", "groq", "gemini"]
    assert built.allowances["openrouter"].requests == 50
    assert built.allowances["groq"].requests == 100
    assert "gemini" not in built.allowances  # no stable documented number: no local cap
    assert built.problems == (
        "AI provider 'groq' is listed twice; the first entry is used",
        "unknown AI provider 'nosuch' (known: groq, gemini, openrouter)",
    )
    groq = built.providers[1]
    assert isinstance(groq, ChatCompletionsProvider)
    assert groq.model == "llama-3.1-8b-instant"


def test_a_paid_openrouter_model_in_settings_is_a_problem_not_a_provider() -> None:
    built = build_providers(
        [ProviderChoice("openrouter", model="paid/model")],
        lambda _: None,
        connect_timeout_s=5,
        read_timeout_s=30,
    )
    assert built.providers == ()
    assert "could cost money" in built.problems[0]


def test_presets_and_privacy_notes() -> None:
    assert known_provider_ids() == ("groq", "gemini", "openrouter")
    assert key_name("groq") == "ai/groq"
    notes = privacy_notes(["gemini", "nosuch"])
    assert list(notes) == ["gemini"]
    assert "improve its products" in notes["gemini"]
    for found in PRESETS.values():
        assert found.key_page.startswith("https://")


async def test_setup_problem_checks_the_key_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nova.ai.providers import chat_completions

    saved: list[FakeKey | None] = [None]
    lookups: list[int] = []

    def lookup() -> FakeKey | None:
        lookups.append(1)
        return saved[0]

    now = [1000.0]
    monkeypatch.setattr(chat_completions.time, "monotonic", lambda: now[0])
    recorder = Recorder(streaming(delta("x", "stop")))
    p = ChatCompletionsProvider(
        "groq",
        display_name="Groq",
        endpoint=PRESETS["groq"].endpoint,
        key=lookup,
        transport=httpx.MockTransport(recorder),
    )
    assert p.setup_problem() is not None
    saved[0] = FakeKey()
    assert p.setup_problem() is not None  # remembered for 30 s
    assert len(lookups) == 1
    now[0] += 30
    assert p.setup_problem() is None
    assert recorder.requests == []
    assert await reply(p) == "x"  # a request re-reads the key at once
