"""ChatViewModel: the M7 conversation, without Qt (deterministic, injected clock).

The backend is a scripted fake: a reply exists only when a test publishes one, so
these tests also show that the view model never makes one up."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nova.ui.contracts import ChatMessageView, ChatUpdate, ChatUpdateKind, ProviderView
from nova.ui.viewmodels import chat
from nova.ui.viewmodels.chat import (
    MAX_MESSAGE_CHARS,
    NEW_TITLE,
    NOVA_LABEL,
    ChatChange,
    ChatViewModel,
    Sender,
    SubmitResult,
    ai_notice,
)
from tests.gui.fakes import FAKE_PROVIDERS, FakeBackend

START = datetime(2026, 12, 13, 14, 2, 30, tzinfo=UTC)


class FakeWallClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def vm(backend: FakeBackend) -> ChatViewModel:
    model = ChatViewModel(backend, FakeWallClock())
    backend.watch_chat(model.apply)  # the Qt bridge does this in the app
    return model


def record(vm: ChatViewModel) -> list[ChatChange]:
    changes: list[ChatChange] = []
    vm.subscribe(changes.append)
    return changes


def reply(
    backend: FakeBackend,
    cid: int,
    mid: int,
    text: str,
    *,
    writer: str = "Alpha AI",
    role: str = "assistant",
    state: str = "complete",
    error: str = "",
) -> None:
    """Play a whole reply: started, text, finished, idle."""
    view = ChatMessageView(mid, role, writer, "", "streaming", "alpha")  # type: ignore[arg-type]
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, view))
    streaming = ChatMessageView(mid, role, writer, text, "streaming", "alpha")  # type: ignore[arg-type]
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_TEXT, cid, streaming))
    done = ChatMessageView(mid, role, writer, text, state, "alpha")  # type: ignore[arg-type]
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, done, error))
    backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))


# ------------------------------------------------------------------ sending


def test_a_message_goes_to_the_backend_and_appears_once_saved(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    changes = record(vm)
    assert vm.submit("  Hello\nthere  ") is SubmitResult.SENT
    assert backend.sent == [(vm.conversation_id, "Hello\nthere")]
    assert [(m.sender, m.text) for m in vm.messages] == [(Sender.USER, "Hello\nthere")]
    assert vm.title == "Hello"
    assert vm.busy
    assert vm.writing_label == "Waiting for the reply..."
    assert any(c.added for c in changes)


def test_nothing_answers_until_the_backend_replies(vm: ChatViewModel) -> None:
    vm.submit("question")
    assert [m.sender for m in vm.messages] == [Sender.USER]  # no reply is simulated
    assert vm.busy


@pytest.mark.parametrize("text", ["", "   ", "\n\t\n"])
def test_empty_messages_are_ignored(vm: ChatViewModel, backend: FakeBackend, text: str) -> None:
    assert vm.submit(text) is SubmitResult.EMPTY
    assert backend.sent == []


def test_message_length_limit(vm: ChatViewModel, backend: FakeBackend) -> None:
    assert vm.submit("x" * (MAX_MESSAGE_CHARS + 1)) is SubmitResult.TOO_LONG
    assert backend.sent == []
    assert chat.check("x" * MAX_MESSAGE_CHARS) is SubmitResult.SENT
    notice = chat.too_long_notice("y" * 20_000)
    assert f"{MAX_MESSAGE_CHARS:,}" in notice
    assert "20,000" in notice


def test_a_refusal_is_explained_and_nothing_is_shown(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    from nova.ui.contracts import ActionResult

    backend.send_message = lambda cid, text: ActionResult(False, "Not sent: key-shaped text.")  # type: ignore[method-assign]
    changes = record(vm)
    assert vm.submit("anything") is SubmitResult.REFUSED
    assert vm.problem == "Not sent: key-shaped text."
    assert changes[-1].notice == "Not sent: key-shaped text."
    assert vm.messages == ()
    assert not vm.busy


def test_one_reply_at_a_time(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("first")
    assert vm.submit("second") is SubmitResult.BUSY
    assert len(backend.sent) == 1


# ------------------------------------------------------------------ replies


def test_a_streamed_reply_grows_in_place_and_says_who_wrote_it(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    vm.submit("question")
    cid = vm.conversation_id
    assert cid is not None
    changes = record(vm)
    started = ChatMessageView(50, "assistant", "Alpha AI", "", "streaming", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, started))
    assert vm.writing_label == "Alpha AI is writing..."
    for text in ("Par", "Paris"):
        view = ChatMessageView(50, "assistant", "Alpha AI", text, "streaming", "alpha")
        backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_TEXT, cid, view))
    assert [c.updated for c in changes[1:]] == [(1,), (1,)]  # updated, not appended
    done = ChatMessageView(50, "assistant", "Alpha AI", "Paris", "complete", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, done))
    backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))

    last = vm.messages[-1]
    assert (last.sender, last.sender_label, last.text, last.state) == (
        Sender.AI,
        "Alpha AI",
        "Paris",
        "complete",
    )
    assert last.meta_label == "Alpha AI  ·  14:02"
    assert any(c.announcement == "Alpha AI: Paris" for c in changes)
    assert not vm.busy
    assert not vm.can_retry  # a complete AI answer


def test_nova_answers_are_never_labelled_as_ai(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("hello")
    cid = vm.conversation_id
    assert cid is not None
    reply(backend, cid, 60, "No AI service is set up.", writer="NOVA", role="nova")
    message = vm.messages[-1]
    assert message.sender is Sender.NOVA
    assert message.sender_label == NOVA_LABEL == "NOVA (not AI)"
    assert vm.can_retry  # answered by NOVA, so it can be asked again (e.g. after setup)


@pytest.mark.parametrize(
    ("state", "label"), [("stopped", "stopped"), ("interrupted", "cut off"), ("failed", "failed")]
)
def test_unfinished_replies_say_so_and_can_be_retried(
    vm: ChatViewModel, backend: FakeBackend, state: str, label: str
) -> None:
    vm.submit("question")
    cid = vm.conversation_id
    assert cid is not None
    changes = record(vm)
    reply(backend, cid, 70, "Half", state=state, error="The connection broke.")
    assert vm.messages[-1].state_label == label
    assert label in vm.messages[-1].accessible_text
    assert any(c.notice == "The connection broke." for c in changes)
    assert vm.can_retry
    assert vm.retry()
    assert backend.retries == [cid]
    assert vm.busy
    assert not vm.can_retry


def test_commands_are_not_retried(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("/help")
    cid = vm.conversation_id
    assert cid is not None
    reply(backend, cid, 80, "Commands: ...", writer="NOVA", role="nova")
    assert not vm.can_retry
    assert not vm.retry()


def test_an_unsaved_reply_is_reported(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("q")
    cid = vm.conversation_id
    assert cid is not None
    changes = record(vm)
    view = ChatMessageView(90, "assistant", "Alpha AI", "text", "complete", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, view, saved=False))
    assert "could not be saved" in changes[-1].notice


def test_stop_asks_the_backend(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.stop()  # nothing to stop
    assert backend.stops == []
    vm.submit("q")
    vm.stop()
    assert backend.stops == [vm.conversation_id]


def test_updates_for_other_conversations_are_ignored(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    vm.submit("mine")
    other = backend.add_conversation("other")
    view = ChatMessageView(99, "assistant", "Alpha AI", "not here", "complete", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, other, view))
    assert [m.text for m in vm.messages] == ["mine"]


def test_errors_from_the_backend_are_shown(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("q")
    cid = vm.conversation_id
    assert cid is not None
    changes = record(vm)
    backend.publish_chat(ChatUpdate(ChatUpdateKind.ERROR, cid, error="There is no question."))
    assert changes[-1].notice == "There is no question."


# ------------------------------------------------------------------ conversations


def test_opening_a_saved_conversation_shows_its_messages_and_times(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    cid = backend.add_conversation(
        "Trip plans",
        ChatMessageView(1, "user", "You", "Where?", created_at="2026-12-01T09:30:00+00:00"),
        ChatMessageView(2, "assistant", "Alpha AI", "Rome", created_at="2026-12-01T09:30:05+00:00"),
    )
    changes = record(vm)
    assert vm.open(cid)
    assert changes[-1].reset
    assert vm.title == "Trip plans"
    assert [m.text for m in vm.messages] == ["Where?", "Rome"]
    assert vm.messages[0].sent_at == datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    assert not vm.busy


def test_opening_a_conversation_still_being_answered_shows_it_busy(
    vm: ChatViewModel, backend: FakeBackend
) -> None:
    cid = backend.add_conversation("busy", ChatMessageView(1, "user", "You", "q"))
    backend.replying.add(cid)
    vm.open(cid)
    assert vm.busy


def test_a_missing_conversation_is_explained(vm: ChatViewModel) -> None:
    assert not vm.open(12345)
    assert "no longer exists" in vm.problem


def test_new_conversation_keeps_the_old_one_saved(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("first chat")
    cid = vm.conversation_id
    vm.new_conversation()
    assert (vm.conversation_id, vm.title, vm.messages) == (None, NEW_TITLE, ())
    assert cid in backend.titles


def test_delete_current_and_delete_all(vm: ChatViewModel, backend: FakeBackend) -> None:
    vm.submit("one")
    cid = vm.conversation_id
    assert cid is not None
    backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
    backend.add_conversation("two")
    assert vm.delete_current().ok
    assert cid not in backend.titles
    assert vm.messages == ()
    assert vm.delete_all().message == "Deleted 1 conversation(s)."
    assert vm.conversations() == ()


def test_the_view_keeps_only_the_newest_messages(backend: FakeBackend) -> None:
    views = [ChatMessageView(i, "user", "You", f"m{i}") for i in range(1, 11)]
    cid = backend.add_conversation("long", *views)
    vm = ChatViewModel(backend, FakeWallClock(), max_messages=4)
    vm.open(cid)
    assert [m.text for m in vm.messages] == ["m7", "m8", "m9", "m10"]
    with pytest.raises(ValueError, match="at least 2"):
        ChatViewModel(backend, max_messages=1)


def test_message_text_stays_out_of_reprs(vm: ChatViewModel) -> None:
    vm.submit("private words")
    assert "private words" not in repr(vm)
    assert "private words" not in repr(vm.messages[0])


def test_unsubscribe(vm: ChatViewModel) -> None:
    changes: list[ChatChange] = []
    unsubscribe = vm.subscribe(changes.append)
    unsubscribe()
    unsubscribe()  # twice is harmless
    vm.submit("a")
    assert changes == []


def test_the_default_clock_is_local_time(backend: FakeBackend) -> None:
    vm = ChatViewModel(backend)
    backend.watch_chat(vm.apply)
    vm.submit("a")
    sent_at = vm.messages[0].sent_at
    assert sent_at.tzinfo is not None
    assert abs(sent_at - datetime.now(UTC)) < timedelta(minutes=1)


# ------------------------------------------------------------------ the AI notice


def _with(*providers: ProviderView, local_only: bool = False):
    from dataclasses import replace

    return replace(FAKE_PROVIDERS, providers=providers, local_only=local_only)


def test_the_ai_notice_is_honest_about_where_replies_come_from() -> None:
    from dataclasses import replace

    ready, idle = FAKE_PROVIDERS.providers
    assert "built-in commands only" in ai_notice(None)
    assert ai_notice(_with(ready)) == "Replies come from Alpha AI; every reply shows who wrote it."
    assert "No AI service is set up" in ai_notice(_with(idle))
    assert "Local only is on" in ai_notice(_with(ready, local_only=True))
    not_ready = replace(ready, state="not_set_up", reason="No key saved.")
    assert ai_notice(_with(not_ready)) == (
        "Alpha AI is not ready (No key saved.). Until then NOVA answers built-in "
        "commands only (type /help)."
    )
