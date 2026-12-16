"""M5.5: the AI service (commands, routed replies, honest fallback, health)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from nova.ai.errors import ContentRejectedError, NetworkOfflineError, ProviderUnavailableError
from nova.ai.quota import DailyAllowance
from nova.ai.service import AIService, ReplyPart, create_ai_service
from nova.ai.types import ChatMessage, ProviderKind, Role
from nova.core.connectivity import ConnectivityMonitor, ConnectivityState, Target
from nova.core.health import ServiceState
from nova.core.storage import Storage
from tests.ai_fakes import Reply, ScriptedProvider


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


def service(
    db: Storage,
    *providers: ScriptedProvider,
    local_only: bool = False,
    monitor: ConnectivityMonitor | None = None,
    allowances: dict[str, DailyAllowance] | None = None,
) -> AIService:
    built = create_ai_service(
        providers=providers,
        local_only=local_only,
        connectivity=monitor or ConnectivityMonitor(),
        store=db,
        allowances=allowances,
    )
    built.router._sleep = _no_sleep  # pyright: ignore[reportPrivateUsage]  # no real backoff
    return built


async def _no_sleep(_: float) -> None:
    return None


async def collect(svc: AIService, text: str, *history: ChatMessage) -> list[ReplyPart]:
    return [part async for part in svc.reply(text, history)]


async def test_commands_are_answered_locally_and_never_reach_a_provider(db: Storage) -> None:
    provider = ScriptedProvider("cloud")
    parts = await collect(service(db, provider), "  /help ")
    assert len(parts) == 1
    assert parts[0].provider_id is None
    assert not parts[0].by_ai
    assert parts[0].command == "help"
    assert provider.calls == []


async def test_messages_stream_from_the_provider_with_history(db: Storage) -> None:
    provider = ScriptedProvider("cloud", Reply(("Hel", "lo")))
    earlier = ChatMessage(Role.ASSISTANT, "Hi")
    parts = await collect(service(db, provider), "  how are you? ", earlier)
    assert [(p.text, p.provider_id) for p in parts] == [("Hel", "cloud"), ("lo", "cloud")]
    assert all(p.by_ai for p in parts)
    sent = provider.calls[0].messages
    assert sent == (earlier, ChatMessage(Role.USER, "how are you?"))


async def test_with_no_provider_the_answer_is_an_honest_explanation(db: Storage) -> None:
    parts = await collect(service(db), "what is the capital of France?")
    assert len(parts) == 1
    assert parts[0].provider_id is None
    assert parts[0].command is None
    assert parts[0].text.startswith("AI is unavailable, so I can't answer that: ")
    assert "Paris" not in parts[0].text


async def test_failed_providers_are_explained_with_their_reasons(db: Storage) -> None:
    failing = ScriptedProvider(
        "cloud",
        ProviderUnavailableError("The service is down"),
        ProviderUnavailableError("The service is down"),
    )
    parts = await collect(service(db, failing), "hello")
    assert "- Scripted cloud: The service is down" in parts[0].text


async def test_refused_content_is_raised_not_replaced(db: Storage) -> None:
    refusing = ScriptedProvider("cloud", ContentRejectedError("Not allowed"))
    backup = ScriptedProvider("other", Reply(("x",)))
    with pytest.raises(ContentRejectedError):
        await collect(service(db, refusing, backup), "hello")
    assert backup.calls == []


async def test_empty_messages_are_refused(db: Storage) -> None:
    with pytest.raises(ValueError, match="empty"):
        await collect(service(db), "   ")


async def test_local_only_never_calls_a_cloud_provider(db: Storage) -> None:
    cloud = ScriptedProvider("cloud", Reply(("x",)))
    local = ScriptedProvider("local", Reply(("y",)), kind=ProviderKind.LOCAL)
    parts = await collect(service(db, cloud, local, local_only=True), "hello")
    assert [p.provider_id for p in parts] == ["local"]
    assert cloud.calls == []


async def test_requests_are_counted_against_the_allowance(db: Storage) -> None:
    provider = ScriptedProvider("cloud", Reply(("a",)), Reply(("b",)))
    svc = service(db, provider, allowances={"cloud": DailyAllowance(1)})
    assert [p.provider_id for p in await collect(svc, "one")] == ["cloud"]
    second = await collect(svc, "two")
    assert second[0].provider_id is None
    assert "free allowance (1 requests) is used up" in second[0].text
    assert len(provider.calls) == 1


async def test_network_failures_reach_the_monitor_as_passive_signals(db: Storage) -> None:
    monitor = ConnectivityMonitor()
    provider = ScriptedProvider("cloud", NetworkOfflineError("No connection"), Reply(("ok",)))
    svc = service(db, provider, monitor=monitor)
    await collect(svc, "hello")
    assert monitor.state is ConnectivityState.OFFLINE
    # No checks are configured, so nothing would ever probe the state back to ONLINE:
    # the router must not lock cloud AI out on that alone.
    assert [p.provider_id for p in await collect(svc, "again")] == ["cloud"]
    assert monitor.state is ConnectivityState.ONLINE


async def test_an_actively_checked_offline_state_skips_cloud_providers(db: Storage) -> None:
    monitor = ConnectivityMonitor([Target("example.invalid")])
    monitor.report_network_failure()
    cloud = ScriptedProvider("cloud", Reply(("x",)))
    parts = await collect(service(db, cloud, monitor=monitor), "hello")
    assert "This PC is offline" in parts[0].text
    assert cloud.calls == []


def test_health_reflects_the_providers(db: Storage) -> None:
    assert service(db).health() == (
        ServiceState.OK,
        "no AI provider is set up; built-in commands only (/help)",
    )
    assert service(db, ScriptedProvider("cloud")).health() == (
        ServiceState.OK,
        "1 of 1 AI providers ready",
    )
    state, reason = service(db, ScriptedProvider("cloud"), local_only=True).health()
    assert state is ServiceState.OK
    assert reason.startswith("local only: cloud AI is turned off")


async def test_health_is_degraded_when_no_provider_can_answer(db: Storage) -> None:
    provider = ScriptedProvider("cloud", ContentRejectedError("x"))
    svc = service(db, provider)
    svc.router._health["cloud"].key_refused = True  # pyright: ignore[reportPrivateUsage]
    state, reason = svc.health()
    assert state is ServiceState.DEGRADED
    assert reason == (
        "none of the 1 AI providers can answer now (Scripted cloud: Its API key is missing or "
        "was refused); built-in commands only (/help)"
    )


def test_prune_usage_keeps_recent_counts(db: Storage) -> None:
    db.increment_counter("ai.requests.cloud", "2026-12-16")
    assert service(db).prune_usage() == 0  # pruning old counts: see test_ai_quota
    assert db.get_counter("ai.requests.cloud", "2026-12-16") == 1


def test_reply_part_repr_hides_the_text() -> None:
    part = ReplyPart("secret plans", "cloud")
    assert "secret" not in repr(part)
