"""M5.2: the AI router (fallback chain, circuit breaker, retry, local only, offline)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import pytest

from nova.ai import errors
from nova.ai.router import AIRouter, ProviderState, RoutedChunk
from nova.ai.types import ChatChunk, ChatMessage, ChatOptions, ProviderKind, Role
from tests.ai_fakes import Reply, ScriptedProvider

LOCAL = ProviderKind.LOCAL
PRIVATE = "please remember my passport number X1234567"
ASK = [ChatMessage(Role.USER, PRIVATE)]


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Network:
    def __init__(self) -> None:
        self.events: list[str] = []

    def report_network_failure(self) -> None:
        self.events.append("failure")

    def report_network_success(self) -> None:
        self.events.append("success")


class Quota:
    def __init__(self, used_up: set[str] | None = None) -> None:
        self.used_up = used_up or set()
        self.recorded: list[str] = []

    def remaining_reason(self, provider_id: str) -> str | None:
        return "Today's free allowance is used up" if provider_id in self.used_up else None

    def record_request(self, provider_id: str) -> None:
        self.recorded.append(provider_id)


class Harness:
    def __init__(self, *providers: ScriptedProvider, **kwargs: object) -> None:
        self.clock = Clock()
        self.sleeps: list[float] = []
        self.network = Network()

        async def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        self.router = AIRouter(
            providers,
            clock=self.clock,
            sleep=sleep,
            network=self.network,
            **kwargs,  # type: ignore[arg-type]
        )

    async def ask(self) -> list[RoutedChunk]:
        return [chunk async for chunk in self.router.chat(ASK)]

    def state(self, provider_id: str) -> ProviderState:
        return next(s for s in self.router.status() if s.provider_id == provider_id).state


def calls(provider: ScriptedProvider) -> int:
    return len(provider.calls)


# ---------------------------------------------------------------- the happy path


async def test_the_first_provider_answers_and_the_rest_are_not_asked() -> None:
    first = ScriptedProvider("a", Reply(("Hel", "lo")))
    second = ScriptedProvider("b", Reply(("unused",)))
    h = Harness(first, second)
    assert await h.ask() == [RoutedChunk("a", "Hel"), RoutedChunk("a", "lo")]
    assert calls(second) == 0
    assert h.network.events == ["success"]  # a cloud reply proves the network works
    assert first.calls[0].messages == tuple(ASK)
    assert first.calls[0].options == ChatOptions()


async def test_options_are_passed_through() -> None:
    first = ScriptedProvider("a", Reply(("ok",)))
    h = Harness(first)
    options = ChatOptions(model="m", temperature=0.2, max_tokens=50)
    assert [c.text async for c in h.router.chat(ASK, options)] == ["ok"]
    assert first.calls[0].options == options


async def test_no_providers_means_a_clear_error() -> None:
    h = Harness()
    with pytest.raises(errors.NoProviderAvailableError, match="No AI provider is set up"):
        await h.ask()


def test_provider_ids_must_be_unique() -> None:
    with pytest.raises(ValueError, match="own id"):
        AIRouter([ScriptedProvider("a"), ScriptedProvider("a")])


async def test_a_conversation_needs_a_message() -> None:
    h = Harness(ScriptedProvider("a"))
    with pytest.raises(ValueError, match="at least one message"):
        async for _ in h.router.chat([]):
            pass


# ---------------------------------------------------------------- fallback and cooldowns


async def test_a_rate_limited_provider_is_skipped_until_retry_after() -> None:
    first = ScriptedProvider("a", errors.RateLimitedError(retry_after_s=20), Reply(("back",)))
    second = ScriptedProvider("b", Reply(("from b",)), Reply(("b again",)))
    h = Harness(first, second)
    assert await h.ask() == [RoutedChunk("b", "from b")]
    assert h.state("a") is ProviderState.COOLING_DOWN
    status = next(s for s in h.router.status() if s.provider_id == "a")
    assert status.available_at == h.clock.now + 20
    assert "rate limit" in status.last_error
    assert await h.ask() == [RoutedChunk("b", "b again")]  # still paused
    assert calls(first) == 1
    h.clock.now += 21
    assert h.state("a") is ProviderState.READY
    assert await h.ask() == [RoutedChunk("a", "back")]
    assert h.sleeps == []  # a rate limit is never retried in place


async def test_a_used_up_allowance_pauses_until_the_reset_time() -> None:
    clock_now = Clock().now
    resets = datetime.fromtimestamp(clock_now + 7200, tz=UTC)
    first = ScriptedProvider("a", errors.QuotaExhaustedError(resets_at=resets))
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(first, second)
    await h.ask()
    status = next(s for s in h.router.status() if s.provider_id == "a")
    assert status.state is ProviderState.COOLING_DOWN
    assert status.available_at == pytest.approx(clock_now + 7200)


async def test_a_refused_key_disables_the_provider_until_it_is_reset() -> None:
    first = ScriptedProvider("a", errors.AuthFailedError("The API key was refused"))
    first.script.append(Reply(("works now",)))
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(first, second)
    await h.ask()
    h.clock.now += 10 * 86_400  # time alone does not bring it back
    assert h.state("a") is ProviderState.KEY_REFUSED
    h.router.reset("a")  # e.g. the user saved a new key
    assert await h.ask() == [RoutedChunk("a", "works now")]


async def test_an_outage_is_retried_once_then_the_next_provider_answers() -> None:
    down = errors.ProviderUnavailableError("The AI provider is down")
    first = ScriptedProvider("a", down, errors.ProviderUnavailableError("still down"))
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(first, second)
    assert await h.ask() == [RoutedChunk("b", "b")]
    assert calls(first) == 2  # one retry, no loop
    assert h.sleeps == [1.0]
    assert h.state("a") is ProviderState.COOLING_DOWN


async def test_a_retry_that_works_leaves_no_trace() -> None:
    first = ScriptedProvider("a", errors.ProviderUnavailableError("blip"), Reply(("ok",)))
    h = Harness(first)
    assert await h.ask() == [RoutedChunk("a", "ok")]
    assert h.state("a") is ProviderState.READY
    status = h.router.status()[0]
    assert status.last_error == ""


async def test_repeated_outages_pause_longer_each_time_up_to_ten_minutes() -> None:
    waits: list[float] = []
    first = ScriptedProvider("a")
    h = Harness(first)
    for _ in range(7):
        first.script += [errors.ProviderUnavailableError("down")] * 2
        with pytest.raises(errors.NoProviderAvailableError):
            await h.ask()
        until = h.router.status()[0].available_at
        assert until is not None
        waits.append(until - h.clock.now)
        h.clock.now = until + 1
    assert waits == [30, 60, 120, 240, 480, 600, 600]


async def test_when_every_provider_fails_each_reason_is_given() -> None:
    first = ScriptedProvider("a", errors.RateLimitedError())
    second = ScriptedProvider("b", errors.AuthFailedError("No API key is saved"))
    h = Harness(first, second)
    with pytest.raises(errors.NoProviderAvailableError) as raised:
        await h.ask()
    assert raised.value.message == "No AI provider could answer"
    assert raised.value.reasons == {
        "a": "The AI provider is busy (rate limit)",
        "b": "No API key is saved",
    }


# ---------------------------------------------------------------- never shopped around


async def test_a_refused_message_is_not_sent_to_another_provider() -> None:
    first = ScriptedProvider("a", errors.ContentRejectedError("The provider refused this"))
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(first, second)
    with pytest.raises(errors.ContentRejectedError):
        await h.ask()
    assert calls(second) == 0


async def test_a_reply_that_breaks_part_way_is_kept_not_continued_elsewhere() -> None:
    lost = errors.ProviderUnavailableError("Connection lost")
    first = ScriptedProvider("a", Reply(("Part ", "one"), then_fail=lost))
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(first, second)
    received: list[str] = []

    async def drain() -> None:
        async for chunk in h.router.chat(ASK):
            received.append(chunk.text)

    with pytest.raises(errors.ReplyInterruptedError) as raised:
        await drain()
    assert received == ["Part ", "one"]
    assert raised.value.partial == "Part one"
    assert raised.value.provider_id == "a"
    assert isinstance(raised.value.cause, errors.ProviderUnavailableError)
    assert calls(first) == 1  # no retry once text was shown
    assert calls(second) == 0
    assert h.state("a") is ProviderState.COOLING_DOWN


# ---------------------------------------------------------------- privacy and offline


async def test_local_only_never_calls_a_cloud_provider() -> None:
    cloud = ScriptedProvider("cloud", Reply(("never",)))
    local = ScriptedProvider("local", Reply(("on this PC",)), kind=LOCAL)
    h = Harness(cloud, local, local_only=True)
    assert await h.ask() == [RoutedChunk("local", "on this PC")]
    assert calls(cloud) == 0
    assert h.state("cloud") is ProviderState.LOCAL_ONLY
    assert h.network.events == []  # a local reply says nothing about the network


async def test_local_only_with_only_cloud_providers_says_so() -> None:
    cloud = ScriptedProvider("cloud", Reply(("never",)))
    h = Harness(cloud, local_only=True)
    with pytest.raises(errors.NoProviderAvailableError) as raised:
        await h.ask()
    assert raised.value.message == "Cloud AI is turned off and no local AI is set up"
    assert raised.value.reasons == {"cloud": "Cloud AI is turned off (local only)"}
    assert calls(cloud) == 0


async def test_while_offline_cloud_providers_are_skipped_without_trying() -> None:
    cloud = ScriptedProvider("cloud", Reply(("never",)))
    local = ScriptedProvider("local", Reply(("local",)), kind=LOCAL)
    h = Harness(cloud, local, is_offline=lambda: True)
    assert await h.ask() == [RoutedChunk("local", "local")]
    assert calls(cloud) == 0
    assert h.state("cloud") is ProviderState.OFFLINE


async def test_finding_the_pc_offline_skips_the_other_cloud_providers() -> None:
    first = ScriptedProvider("a", errors.NetworkOfflineError("This PC is offline"))
    second = ScriptedProvider("b", Reply(("never",)))
    local = ScriptedProvider("local", Reply(("local",)), kind=LOCAL)
    h = Harness(first, second, local)
    assert await h.ask() == [RoutedChunk("local", "local")]
    assert calls(second) == 0
    assert h.network.events == ["failure"]  # the connectivity monitor hears about it
    assert h.state("a") is ProviderState.READY  # no cooldown: connectivity decides


# ---------------------------------------------------------------- quota gate


async def test_the_quota_gate_skips_a_used_up_provider_and_counts_requests() -> None:
    quota = Quota(used_up={"a"})
    first = ScriptedProvider("a", Reply(("never",)))
    second = ScriptedProvider("b", errors.ProviderUnavailableError("blip"), Reply(("b",)))
    h = Harness(first, second, quota=quota)
    assert await h.ask() == [RoutedChunk("b", "b")]
    assert calls(first) == 0
    assert h.state("a") is ProviderState.QUOTA_USED_UP
    assert quota.recorded == ["b", "b"]  # the retry is a request too


# ---------------------------------------------------------------- robustness


class _Broken(ScriptedProvider):
    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        raise RuntimeError(f"vendor body with {PRIVATE} and sk-secret-123")
        yield ChatChunk("")  # pragma: no cover - makes this an async generator


async def test_a_broken_adapter_is_treated_as_an_outage_and_leaks_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="nova.ai")
    second = ScriptedProvider("b", Reply(("b",)))
    h = Harness(_Broken("broken"), second)
    assert await h.ask() == [RoutedChunk("b", "b")]
    assert h.state("broken") is ProviderState.COOLING_DOWN
    assert "RuntimeError" in caplog.text
    assert "sk-secret" not in caplog.text
    assert "X1234567" not in caplog.text


async def test_the_router_never_logs_the_users_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="nova.ai")
    lost = errors.ProviderUnavailableError("Connection lost")
    providers = [
        ScriptedProvider("a", errors.RateLimitedError()),
        ScriptedProvider("b", errors.ProviderUnavailableError("x"), Reply(("y",), then_fail=lost)),
    ]
    h = Harness(*providers)
    with pytest.raises(errors.ReplyInterruptedError):
        await h.ask()
    assert caplog.records  # it did log what happened
    assert "X1234567" not in caplog.text
    assert "passport" not in caplog.text


async def test_closing_closes_every_provider_even_if_one_fails() -> None:
    class Stubborn(ScriptedProvider):
        async def aclose(self) -> None:
            raise OSError("socket")

    first = Stubborn("a")
    second = ScriptedProvider("b")
    await AIRouter([first, second]).aclose()
    assert second.closed


class NotSetUp(ScriptedProvider):
    def setup_problem(self) -> str | None:
        return "No API key is saved"


async def test_a_provider_that_is_not_set_up_is_never_called() -> None:
    missing = NotSetUp("missing", Reply(("x",)))
    ready = ScriptedProvider("ready", Reply(("ok",)))
    router = AIRouter([missing, ready])
    assert [c.provider_id async for c in router.chat([ChatMessage(Role.USER, "hi")])] == ["ready"]
    assert missing.calls == []
    status = router.status()[0]
    assert (status.state, status.reason) == (ProviderState.NOT_SET_UP, "No API key is saved")
