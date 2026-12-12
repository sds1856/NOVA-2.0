"""EventBus: delivery, overflow isolation, failure handling, reserved namespaces, payloads."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator

import pytest

from nova.core.errors import EventBusError
from nova.core.events import (
    RESERVED_NAMESPACES,
    Event,
    EventBus,
    pattern_matches,
    validate_pattern,
    validate_topic,
)
from nova.core.secret_store import SecretValue
from nova.core.tasks import TaskSupervisor

SECRET_TEXT = "evt-secret-value-0987654321"


@pytest.fixture
async def bus() -> AsyncIterator[EventBus]:
    supervisor = TaskSupervisor()
    event_bus = EventBus(supervisor, queue_size=10, handler_timeout_s=0.2, failure_limit=3)
    yield event_bus
    await event_bus.close()
    await supervisor.cancel_all(timeout=1)


async def settle(bus: EventBus) -> None:
    assert await bus.drain(timeout=2)


# ---------------------------------------------------------------- topics


@pytest.mark.parametrize("topic", ["chat", "chat.message", "a1.b_2.c3", "x" * 128])
def test_valid_topics(topic: str) -> None:
    assert validate_topic(topic) == topic


@pytest.mark.parametrize(
    "topic", ["", "Chat", "chat.", ".chat", "chat..x", "chat.*", "1chat", "chat-x", "x" * 129]
)
def test_invalid_topics(topic: str) -> None:
    with pytest.raises(EventBusError):
        validate_topic(topic)


def test_patterns() -> None:
    assert validate_pattern("*") == "*"
    assert validate_pattern("chat.*") == "chat.*"
    with pytest.raises(EventBusError):
        validate_pattern("chat*")
    assert pattern_matches("*", "a.b")
    assert pattern_matches("chat.*", "chat.message.new")
    assert not pattern_matches("chat.*", "chat")
    assert not pattern_matches("chat.*", "chatter.x")
    assert pattern_matches("chat.message", "chat.message")
    assert not pattern_matches("chat.message", "chat.message.new")


# ---------------------------------------------------------------- delivery


async def test_publish_delivers_to_matching_subscribers(bus: EventBus) -> None:
    got: list[tuple[str, Event]] = []

    async def async_handler(event: Event) -> None:
        got.append(("async", event))

    bus.subscribe("chat.message", async_handler, owner="a")
    bus.subscribe("chat.*", lambda e: got.append(("sync", e)), owner="b")
    bus.subscribe("other", lambda e: got.append(("other", e)), owner="c")

    assert bus.publish("chat.message", {"text": "hi"}, source="chat") == 2
    await settle(bus)
    assert sorted(kind for kind, _ in got) == ["async", "sync"]
    event = got[0][1]
    assert event.payload["text"] == "hi"
    assert event.source == "chat"
    assert len(event.event_id) == 32
    stats = bus.stats()
    assert stats.published == 1
    assert stats.delivered == 2


async def test_payload_is_a_read_only_copy(bus: EventBus) -> None:
    got: list[Event] = []
    bus.subscribe("a", got.append, owner="x")
    original = {"n": 1}
    bus.publish("a", original, source="t")
    original["n"] = 2
    await settle(bus)
    assert got[0].payload["n"] == 1
    with pytest.raises(TypeError):
        got[0].payload["n"] = 3  # type: ignore[index]


async def test_event_order_is_preserved_per_subscriber(bus: EventBus) -> None:
    got: list[int] = []
    bus.subscribe("n", lambda e: got.append(e.payload["i"]), owner="x")
    for i in range(10):
        bus.publish("n", {"i": i}, source="t")
    await settle(bus)
    assert got == list(range(10))


async def test_publish_without_subscribers(bus: EventBus) -> None:
    assert bus.publish("nobody.listens", source="t") == 0


async def test_publish_threadsafe(bus: EventBus) -> None:
    got: list[Event] = []
    bus.subscribe("from.thread", got.append, owner="x")
    thread = threading.Thread(
        target=lambda: bus.publish_threadsafe("from.thread", {"ok": True}, source="worker")
    )
    thread.start()
    thread.join()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if got:
            break
    assert got[0].source == "worker"


async def test_publish_threadsafe_logs_rejections(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    bus.subscribe("x", lambda e: None, owner="x")
    bus.publish_threadsafe("kernel.fake", source="worker")
    await asyncio.sleep(0.05)
    assert "rejected" in caplog.text


async def test_publish_threadsafe_needs_a_running_bus() -> None:
    bus = EventBus(TaskSupervisor())
    with pytest.raises(EventBusError, match="not running"):
        bus.publish_threadsafe("x", source="t")


# ---------------------------------------------------------------- overflow (isolation)


async def test_overflow_drops_new_events_only_for_the_full_subscriber(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    release = asyncio.Event()
    slow_got: list[int] = []
    fast_got: list[int] = []

    async def slow(event: Event) -> None:
        await release.wait()
        slow_got.append(event.payload["i"])

    bus.subscribe(
        "load",
        slow,
        owner="slow",
    )
    bus.subscribe("load", lambda e: fast_got.append(e.payload["i"]), owner="fast")
    await asyncio.sleep(0)

    with caplog.at_level(logging.INFO, logger="nova.core.events"):
        for i in range(30):
            bus.publish("load", {"i": i}, source="t")
            await asyncio.sleep(0)  # let consumers run
        # The fast subscriber got everything, unaffected by the slow one.
        await asyncio.sleep(0.01)
        assert fast_got == list(range(30))

        stats = {s.owner: s for s in bus.stats().subscriptions}
        assert stats["fast"].dropped == 0
        assert stats["slow"].dropped > 0
        assert stats["slow"].queue_depth == 10
        assert stats["slow"].high_water_mark == 10
        assert bus.stats().dropped == stats["slow"].dropped
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1  # one WARNING per burst, not one per event
        assert "slow" in warnings[0].getMessage()

        release.set()
        await settle(bus)
    # The oldest events were kept, the newest dropped.
    assert slow_got[0] == 0
    assert slow_got == sorted(slow_got)
    assert len(slow_got) + stats["slow"].dropped == 30
    recovered = [r for r in caplog.records if "recovered" in r.getMessage()]
    assert len(recovered) == 1
    assert recovered[0].levelno == logging.INFO
    assert str(stats["slow"].dropped) in recovered[0].getMessage()


async def test_drops_are_never_published_as_events(bus: EventBus) -> None:
    release = asyncio.Event()
    seen_topics: list[str] = []

    async def slow(event: Event) -> None:
        await release.wait()

    bus.subscribe("load", slow, owner="slow")
    bus.subscribe("*", lambda e: seen_topics.append(e.topic), owner="spy")
    await asyncio.sleep(0)
    for _ in range(20):
        bus.publish("load", source="t")
    release.set()
    await settle(bus)
    assert set(seen_topics) == {"load"}


async def test_second_burst_warns_again(bus: EventBus, caplog: pytest.LogCaptureFixture) -> None:
    gate = asyncio.Event()

    async def slow(event: Event) -> None:
        await gate.wait()

    bus.subscribe("load", slow, owner="slow")
    await asyncio.sleep(0)
    for _ in range(2):
        gate.clear()
        for _ in range(15):
            bus.publish("load", source="t")
        gate.set()
        await settle(bus)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2


# ---------------------------------------------------------------- failures


async def test_failing_handler_does_not_affect_others(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    good: list[Event] = []

    def bad(event: Event) -> None:
        raise ValueError(SECRET_TEXT)

    bus.subscribe("x", bad, owner="bad")
    bus.subscribe("x", good.append, owner="good")
    bus.publish("x", {"value": SECRET_TEXT}, source="t")
    await settle(bus)
    assert len(good) == 1
    stats = {s.owner: s for s in bus.stats().subscriptions}
    assert stats["bad"].handler_errors == 1
    assert "ValueError at test_events.py" in caplog.text
    assert SECRET_TEXT not in caplog.text  # neither payload nor exception text at ERROR


async def test_handler_timeout(bus: EventBus, caplog: pytest.LogCaptureFixture) -> None:
    async def hang(event: Event) -> None:
        await asyncio.sleep(10)

    bus.subscribe("x", hang, owner="hang")
    bus.publish("x", source="t")
    await settle(bus)
    assert bus.stats().handler_errors == 1
    assert "timed out after 0.2s" in caplog.text


async def test_subscriber_removed_after_consecutive_failures(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []

    def bad(event: Event) -> None:
        calls.append(1)
        raise RuntimeError("x")

    bus.subscribe("x", bad, owner="bad")
    for _ in range(6):
        bus.publish("x", source="t")
    await settle(bus)
    assert len(calls) == 3  # failure_limit=3
    (sub,) = bus.stats().subscriptions
    assert not sub.active
    assert "removed after 3 consecutive failures" in caplog.text
    assert bus.publish("x", source="t") == 0


async def test_success_resets_the_failure_count(bus: EventBus) -> None:
    def flaky(event: Event) -> None:
        if event.payload["fail"]:
            raise RuntimeError("x")

    bus.subscribe("x", flaky, owner="f")
    for fail in [True, True, False, True, True, False]:
        bus.publish("x", {"fail": fail}, source="t")
    await settle(bus)
    (sub,) = bus.stats().subscriptions
    assert sub.active
    assert sub.handler_errors == 4


# ---------------------------------------------------------------- reserved namespaces


@pytest.mark.parametrize("namespace", sorted(RESERVED_NAMESPACES))
async def test_reserved_namespaces_only_for_kernel(bus: EventBus, namespace: str) -> None:
    with pytest.raises(EventBusError, match="reserved for the kernel"):
        bus.publish(f"{namespace}.fake", source="chat")
    with pytest.raises(EventBusError):
        bus.publish(namespace, source="chat")
    assert bus.publish(f"{namespace}.real", source="kernel") == 0
    # a look-alike namespace is not reserved
    assert bus.publish(f"{namespace}x.event", source="chat") == 0


# ---------------------------------------------------------------- payload rules


async def test_secret_objects_refused_anywhere_in_payload(bus: EventBus) -> None:
    got: list[Event] = []
    bus.subscribe("x", got.append, owner="x")
    secret = SecretValue("p/k", SECRET_TEXT)
    for payload in ({"k": secret}, {"a": [1, {"b": (secret,)}]}):
        with pytest.raises(EventBusError, match="Secrets cannot be sent") as info:
            bus.publish("x", payload, source="t")
        assert SECRET_TEXT not in str(info.value)
    await settle(bus)
    assert got == []


@pytest.mark.parametrize("payload", [[1, 2], "text", 5])
async def test_payload_must_be_a_mapping(bus: EventBus, payload: object) -> None:
    with pytest.raises(EventBusError, match="mapping"):
        bus.publish("x", payload, source="t")  # type: ignore[arg-type]


async def test_payload_keys_must_be_strings(bus: EventBus) -> None:
    with pytest.raises(EventBusError, match="keys"):
        bus.publish("x", {1: "a"}, source="t")  # type: ignore[dict-item]


def test_event_repr_never_shows_payload() -> None:
    event = Event("x", {"api_key": SECRET_TEXT}, "t")
    assert SECRET_TEXT not in repr(event)
    assert "payload=<1 keys>" in repr(event)


async def test_payloads_never_logged(bus: EventBus, caplog: pytest.LogCaptureFixture) -> None:
    gate = asyncio.Event()

    async def slow(event: Event) -> None:
        await gate.wait()
        raise RuntimeError("fail")

    bus.subscribe("x", slow, owner="s")
    with caplog.at_level(logging.DEBUG):
        for _ in range(15):
            bus.publish("x", {"text": SECRET_TEXT}, source="t")
        gate.set()
        await settle(bus)
    assert SECRET_TEXT not in caplog.text


# ---------------------------------------------------------------- lifecycle


async def test_unsubscribe_and_unsubscribe_owner(bus: EventBus) -> None:
    got: list[str] = []
    handle = bus.subscribe("x", lambda e: got.append("a"), owner="mod")
    bus.subscribe("x", lambda e: got.append("b"), owner="mod")
    bus.subscribe("x", lambda e: got.append("c"), owner="other")
    await bus.unsubscribe(handle)
    bus.publish("x", source="t")
    await settle(bus)
    assert sorted(got) == ["b", "c"]
    assert await bus.unsubscribe_owner("mod") == 1
    got.clear()
    bus.publish("x", source="t")
    await settle(bus)
    assert got == ["c"]


async def test_unsubscribe_discards_queued_events_so_drain_finishes(bus: EventBus) -> None:
    gate = asyncio.Event()

    async def slow(event: Event) -> None:
        await gate.wait()

    bus.subscribe("x", slow, owner="s")
    for _ in range(5):
        bus.publish("x", source="t")
    await bus.unsubscribe_owner("s")
    assert await bus.drain(timeout=0.5)


async def test_drain_times_out(bus: EventBus) -> None:
    gate = asyncio.Event()

    async def slow(event: Event) -> None:
        await gate.wait()

    bus.subscribe("x", slow, owner="s")
    bus.publish("x", source="t")
    assert not await bus.drain(timeout=0.05)
    gate.set()
    assert await bus.drain(timeout=1)


async def test_closed_bus(bus: EventBus) -> None:
    got: list[Event] = []
    bus.subscribe("x", got.append, owner="x")
    await bus.close()
    assert bus.closed
    assert bus.publish("x", source="t") == 0
    with pytest.raises(EventBusError, match="closed"):
        bus.subscribe("x", got.append, owner="x")
    # validation still applies after close
    with pytest.raises(EventBusError):
        bus.publish("kernel.x", source="mod")


def test_queue_size_must_be_positive() -> None:
    with pytest.raises(ValueError, match="queue_size"):
        EventBus(TaskSupervisor(), queue_size=0)


async def test_consumer_tasks_are_supervised_under_the_owner(bus: EventBus) -> None:
    bus.subscribe("x", lambda e: None, owner="chat")
    assert any(t.get_name().startswith("nova.chat.events.sub") for t in asyncio.all_tasks())
