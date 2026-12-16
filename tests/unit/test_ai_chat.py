"""M7.2: the chat engine (history, streaming, writer labels, Stop, retry, context).

Every provider here is a scripted test double; NOVA itself never fakes a reply."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence

import pytest

from nova.ai import chat as chat_module
from nova.ai.chat import (
    KEY_IN_MESSAGE_NOTICE,
    MAX_CONTEXT_CHARS,
    MAX_CONTEXT_MESSAGES,
    MAX_INPUT_CHARS,
    ChatBusyError,
    ChatEngine,
    ChatEvent,
    EventKind,
    ReplyState,
    context,
    last_question,
)
from nova.ai.errors import ContentRejectedError, ProviderUnavailableError
from nova.ai.provider import AIProvider
from nova.ai.service import AIService, create_ai_service
from nova.ai.types import ChatChunk, ChatMessage, ChatOptions, ProviderHealth, ProviderKind, Role
from nova.core.connectivity import ConnectivityMonitor
from nova.core.errors import StorageError
from nova.core.redaction import Redactor
from nova.core.storage import MessageRecord, Storage
from tests.ai_fakes import Reply, ScriptedProvider


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


async def _no_sleep(_: float) -> None:
    return None


def make_service(db: Storage, *providers: AIProvider) -> AIService:
    built = create_ai_service(
        providers=providers, local_only=False, connectivity=ConnectivityMonitor(), store=db
    )
    built.router._sleep = _no_sleep  # pyright: ignore[reportPrivateUsage]
    return built


class Recorder:
    def __init__(self) -> None:
        self.events: list[ChatEvent] = []

    def __call__(self, event: ChatEvent) -> None:
        self.events.append(event)

    def kinds(self) -> list[EventKind]:
        return [e.kind for e in self.events]

    def of(self, kind: EventKind) -> list[ChatEvent]:
        return [e for e in self.events if e.kind is kind]


def engine_for(db: Storage, *providers: AIProvider, **kwargs: object) -> ChatEngine:
    svc = make_service(db, *providers)
    return ChatEngine(lambda: svc, db, **kwargs)  # pyright: ignore[reportArgumentType]


class BlockingProvider(AIProvider):
    """Streams ``first`` and then waits until cancelled."""

    def __init__(self, first: str = "Partial") -> None:
        super().__init__("slow", display_name="Slow AI", kind=ProviderKind.CLOUD)
        self.first = first
        self.started = asyncio.Event()

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(self.first)
        self.started.set()
        await asyncio.Event().wait()

    async def health_check(self) -> ProviderHealth:
        return ProviderHealth.AVAILABLE


# ------------------------------------------------------------------ streaming


async def test_a_reply_streams_and_is_saved_with_its_provider(db: Storage) -> None:
    provider = ScriptedProvider("cloud", Reply(("Hel", "lo", "!")))
    engine = engine_for(db, provider)
    rec = Recorder()
    cid = await engine.send(None, "  Hi there  ", rec)

    assert rec.kinds() == [
        EventKind.CONVERSATION,
        EventKind.USER,
        EventKind.REPLY_STARTED,
        EventKind.REPLY_TEXT,
        EventKind.REPLY_TEXT,
        EventKind.REPLY_TEXT,
        EventKind.REPLY_FINISHED,
    ]
    started = rec.of(EventKind.REPLY_STARTED)[0]
    assert started.role == "assistant"
    assert started.provider_id == "cloud"
    assert started.writer == "Scripted cloud"
    assert "".join(e.text for e in rec.of(EventKind.REPLY_TEXT)) == "Hello!"
    finished = rec.of(EventKind.REPLY_FINISHED)[0]
    assert finished.state is ReplyState.COMPLETE
    assert finished.saved

    messages = db.chat_messages(cid)
    assert [(m.role, m.content, m.provider_id, m.state) for m in messages] == [
        ("user", "Hi there", None, "complete"),
        ("assistant", "Hello!", "cloud", "complete"),
    ]
    conversation = db.get_conversation(cid)
    assert conversation is not None
    assert conversation.title == "Hi there"
    assert not engine.busy(cid)


async def test_a_second_message_continues_the_same_conversation_with_context(
    db: Storage,
) -> None:
    provider = ScriptedProvider("cloud", Reply(("Paris",)), Reply(("About 2 million",)))
    engine = engine_for(db, provider)
    cid = await engine.send(None, "Capital of France?", Recorder())
    rec = Recorder()
    assert await engine.send(cid, "Population?", rec) == cid
    assert EventKind.CONVERSATION not in rec.kinds()
    sent = provider.calls[1].messages
    assert [(m.role, m.content) for m in sent] == [
        (Role.USER, "Capital of France?"),
        (Role.ASSISTANT, "Paris"),
        (Role.USER, "Population?"),
    ]
    assert len(db.chat_messages(cid)) == 4


async def test_a_streaming_reply_is_saved_while_it_arrives(
    db: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str]] = []
    original = db.update_chat_message

    def spy(message_id: int, **kwargs: str | None) -> bool:
        seen.append((str(kwargs.get("content")), str(kwargs.get("state"))))
        return original(message_id, **kwargs)  # pyright: ignore[reportArgumentType]

    monkeypatch.setattr(db, "update_chat_message", spy)
    monkeypatch.setattr(chat_module, "SAVE_INTERVAL_S", 0.0)
    engine = engine_for(db, ScriptedProvider("cloud", Reply(("a", "b"))))
    await engine.send(None, "go", Recorder())
    assert seen == [("a", "None"), ("ab", "None"), ("ab", "complete")]


async def test_without_providers_nova_explains_honestly_and_labels_itself(db: Storage) -> None:
    engine = engine_for(db)
    rec = Recorder()
    cid = await engine.send(None, "What is the weather?", rec)
    started = rec.of(EventKind.REPLY_STARTED)[0]
    assert started.role == "nova"
    assert started.provider_id is None
    assert started.writer == "NOVA"
    text = "".join(e.text for e in rec.of(EventKind.REPLY_TEXT))
    assert text  # an explanation, not an answer to the question
    assert "/help" in text
    last = db.chat_messages(cid)[-1]
    assert (last.role, last.provider_id, last.state) == ("nova", None, "complete")


async def test_commands_are_answered_by_nova_and_never_reach_a_provider(db: Storage) -> None:
    provider = ScriptedProvider("cloud")
    engine = engine_for(db, provider)
    rec = Recorder()
    await engine.send(None, "/help", rec)
    assert provider.calls == []
    assert rec.of(EventKind.REPLY_STARTED)[0].writer == "NOVA"


async def test_a_fallback_reply_is_labelled_with_the_provider_that_wrote_it(
    db: Storage,
) -> None:
    first = ScriptedProvider("one", ProviderUnavailableError("down"))
    second = ScriptedProvider("two", Reply(("from two",)))
    engine = engine_for(db, first, second)
    rec = Recorder()
    cid = await engine.send(None, "hello", rec)
    assert [e.provider_id for e in rec.of(EventKind.REPLY_STARTED)] == ["two"]
    assert rec.of(EventKind.REPLY_STARTED)[0].writer == "Scripted two"
    assert db.chat_messages(cid)[-1].provider_id == "two"


# ------------------------------------------------------------------ refusals


async def test_empty_and_too_long_messages_are_rejected(db: Storage) -> None:
    engine = engine_for(db)
    with pytest.raises(ValueError, match="empty"):
        await engine.send(None, " \r\n ", Recorder())
    with pytest.raises(ValueError, match="characters"):
        await engine.send(None, "x" * (MAX_INPUT_CHARS + 1), Recorder())
    assert db.list_conversations() == []


@pytest.mark.parametrize(
    "text",
    [
        "my key is gsk_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4",
        "use sk-" + "proj-abcdefghijklmnopqrstuvwxyz0123",
        "registered-value-xyz",
    ],
)
async def test_a_message_with_a_key_is_neither_sent_nor_saved(db: Storage, text: str) -> None:
    redactor = Redactor()
    redactor.register("registered-value-xyz", "test")
    provider = ScriptedProvider("cloud")
    engine = engine_for(db, provider, redactor=redactor)
    rec = Recorder()
    assert await engine.send(None, text, rec) == 0
    assert rec.kinds() == [EventKind.REFUSED]
    assert rec.events[0].text == KEY_IN_MESSAGE_NOTICE
    assert text not in repr(rec.events[0])
    assert provider.calls == []
    assert db.list_conversations() == []


async def test_a_conversation_answers_one_message_at_a_time(db: Storage) -> None:
    provider = BlockingProvider()
    engine = engine_for(db, provider)
    cid = db.create_conversation("busy")
    task = asyncio.ensure_future(engine.send(cid, "first", Recorder()))
    await provider.started.wait()
    assert engine.busy(cid)
    with pytest.raises(ChatBusyError):
        await engine.send(cid, "second", Recorder())
    with pytest.raises(ChatBusyError):
        await engine.retry(cid, Recorder())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not engine.busy(cid)
    assert [m.content for m in db.chat_messages(cid) if m.role == "user"] == ["first"]


# ------------------------------------------------------------------ Stop and failures


async def test_stop_keeps_the_part_received_and_marks_it_stopped(db: Storage) -> None:
    provider = BlockingProvider("Half an ans")
    engine = engine_for(db, provider)
    cid = db.create_conversation("stop")
    rec = Recorder()
    task = asyncio.ensure_future(engine.send(cid, "question", rec))
    await provider.started.wait()
    engine.mark_stop_requested(cid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    finished = rec.of(EventKind.REPLY_FINISHED)[0]
    assert finished.state is ReplyState.STOPPED
    last = db.chat_messages(cid)[-1]
    assert (last.role, last.content, last.state) == ("assistant", "Half an ans", "stopped")


async def test_nova_stopping_marks_the_reply_interrupted(db: Storage) -> None:
    provider = BlockingProvider()
    engine = engine_for(db, provider)
    cid = db.create_conversation("shutdown")
    rec = Recorder()
    task = asyncio.ensure_future(engine.send(cid, "question", rec))
    await provider.started.wait()
    task.cancel()  # no Stop request: NOVA is shutting down
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rec.of(EventKind.REPLY_FINISHED)[0].state is ReplyState.INTERRUPTED
    assert db.chat_messages(cid)[-1].state == "interrupted"


async def test_stop_before_anything_arrived_leaves_a_nova_note(db: Storage) -> None:
    started = asyncio.Event()

    class Silent(BlockingProvider):
        async def chat(
            self, messages: Sequence[ChatMessage], options: ChatOptions
        ) -> AsyncIterator[ChatChunk]:
            started.set()
            await asyncio.Event().wait()
            yield ChatChunk("never")

    engine = engine_for(db, Silent())
    cid = db.create_conversation("silent")
    task = asyncio.ensure_future(engine.send(cid, "question", Recorder()))
    await started.wait()
    engine.mark_stop_requested(cid)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    last = db.chat_messages(cid)[-1]
    assert (last.role, last.state) == ("nova", "stopped")
    assert "Stopped" in last.content


async def test_a_reply_cut_off_midway_keeps_its_part_and_says_so(db: Storage) -> None:
    provider = ScriptedProvider(
        "cloud", Reply(("The answer is",), then_fail=ProviderUnavailableError("server went away"))
    )
    engine = engine_for(db, provider)
    rec = Recorder()
    cid = await engine.send(None, "question", rec)
    finished = rec.of(EventKind.REPLY_FINISHED)[0]
    assert finished.state is ReplyState.INTERRUPTED
    assert finished.error.startswith("The reply was cut off")
    last = db.chat_messages(cid)[-1]
    assert (last.role, last.content, last.state) == ("assistant", "The answer is", "interrupted")


async def test_a_refused_message_is_shown_as_failed_by_nova(db: Storage) -> None:
    provider = ScriptedProvider("cloud", ContentRejectedError("The provider refused this message"))
    engine = engine_for(db, provider)
    rec = Recorder()
    cid = await engine.send(None, "question", rec)
    finished = rec.of(EventKind.REPLY_FINISHED)[0]
    assert finished.state is ReplyState.FAILED
    assert finished.role == "nova"
    assert "refused" in finished.error
    assert db.chat_messages(cid)[-1].state == "failed"


async def test_an_unexpected_error_is_a_generic_failure_without_details(
    db: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(BlockingProvider):
        async def chat(
            self, messages: Sequence[ChatMessage], options: ChatOptions
        ) -> AsyncIterator[ChatChunk]:
            yield ChatChunk("x")
            raise KeyError("internal detail")

    engine = engine_for(db, Broken())
    rec = Recorder()
    await engine.send(None, "question", rec)
    finished = rec.of(EventKind.REPLY_FINISHED)[-1]
    assert finished.state in {ReplyState.FAILED, ReplyState.INTERRUPTED}
    assert "internal detail" not in finished.error


async def test_a_database_failure_does_not_lose_the_reply_on_screen(
    db: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = db.add_chat_message

    def broken(conversation_id: int, role: str, content: str, **kwargs: str | None) -> int:
        if role == "user":
            return original(conversation_id, role, content)
        raise StorageError("disk full")

    engine = engine_for(db, ScriptedProvider("cloud", Reply(("shown anyway",))))
    cid = db.create_conversation("disk")
    db.add_chat_message(cid, "user", "earlier")
    monkeypatch.setattr(db, "add_chat_message", broken)
    rec = Recorder()
    await engine.send(cid, "question", rec)
    assert "".join(e.text for e in rec.of(EventKind.REPLY_TEXT)) == "shown anyway"
    assert rec.of(EventKind.REPLY_FINISHED)[0].saved is False


# ------------------------------------------------------------------ retry


async def test_retry_answers_the_last_question_without_storing_it_twice(db: Storage) -> None:
    provider = ScriptedProvider(
        "cloud",
        Reply(("first",)),
        ContentRejectedError("The provider refused this message"),
        Reply(("again",)),
    )
    engine = engine_for(db, provider)
    cid = await engine.send(None, "earlier", Recorder())
    await engine.send(cid, "the question", Recorder())
    assert db.chat_messages(cid)[-1].state == "failed"

    rec = Recorder()
    await engine.retry(cid, rec)
    assert EventKind.USER not in rec.kinds()
    assert [m.content for m in db.chat_messages(cid) if m.role == "user"] == [
        "earlier",
        "the question",
    ]
    assert db.chat_messages(cid)[-1].content == "again"
    sent = provider.calls[-1].messages
    assert [m.content for m in sent] == ["earlier", "first", "the question"]


async def test_retry_needs_a_question_that_is_not_a_command(db: Storage) -> None:
    engine = engine_for(db)
    cid = db.create_conversation("x")
    with pytest.raises(ValueError, match="no question"):
        await engine.retry(cid, Recorder())
    await engine.send(cid, "/time", Recorder())
    with pytest.raises(ValueError, match="no question"):
        await engine.retry(cid, Recorder())


# ------------------------------------------------------------------ context


def msg(role: str, content: str, state: str = "complete", mid: int = 0) -> MessageRecord:
    return MessageRecord(
        id=mid,
        conversation_id=1,
        role=role,
        content=content,
        provider_id="p" if role == "assistant" else None,
        state=state,
        created_at="",
    )


def test_context_sends_only_completely_answered_ai_turns() -> None:
    history = [
        msg("user", "q1"),
        msg("assistant", "a1"),
        msg("user", "/help"),
        msg("nova", "help text"),
        msg("user", "q2"),
        msg("assistant", "partial", state="stopped"),
        msg("user", "q3"),
        msg("nova", "AI unavailable"),
        msg("user", "q4"),
        msg("assistant", "a4"),
    ]
    assert [(m.role, m.content) for m in context(history)] == [
        (Role.USER, "q1"),
        (Role.ASSISTANT, "a1"),
        (Role.USER, "q4"),
        (Role.ASSISTANT, "a4"),
    ]


def test_context_keeps_the_newest_turns_within_the_limits() -> None:
    many = [m for i in range(40) for m in (msg("user", f"q{i}"), msg("assistant", f"a{i}"))]
    sent = context(many)
    assert len(sent) == MAX_CONTEXT_MESSAGES
    assert sent[-1].content == "a39"
    big = "x" * (MAX_CONTEXT_CHARS // 2)
    sent = context(
        [msg("user", big), msg("assistant", "a"), msg("user", "q"), msg("assistant", big)]
    )
    assert [m.content for m in sent] == ["q", big]


def test_last_question_skips_commands() -> None:
    def is_command(text: str) -> bool:
        return text.startswith("/")

    assert last_question([msg("user", "q"), msg("assistant", "a")], is_command) == 0
    assert last_question([msg("user", "q"), msg("user", "/help")], is_command) is None
    assert last_question([], is_command) is None


def test_events_never_show_text_in_their_repr() -> None:
    event = ChatEvent(EventKind.REPLY_TEXT, 1, 2, text="private words")
    assert "private words" not in repr(event)


# ------------------------------------------------------------------ reconfigure


async def test_the_service_can_switch_providers_while_nova_runs(db: Storage) -> None:
    svc = make_service(db)
    engine = ChatEngine(lambda: svc, db)
    rec = Recorder()
    await engine.send(None, "hello", rec)
    assert rec.of(EventKind.REPLY_STARTED)[0].role == "nova"

    svc.reconfigure([ScriptedProvider("cloud", Reply(("now an AI",)))])
    svc.router._sleep = _no_sleep  # pyright: ignore[reportPrivateUsage]
    rec = Recorder()
    await engine.send(None, "hello", rec)
    assert rec.of(EventKind.REPLY_STARTED)[0].writer == "Scripted cloud"
    assert [s.provider_id for s in svc.status()] == ["cloud"]
    assert "cloud" in svc.responder.respond("/providers").text.lower()
