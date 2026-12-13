"""ChatViewModel: the M4 conversation, without Qt (deterministic, injected clock)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nova.ui.viewmodels import chat
from nova.ui.viewmodels.chat import (
    MAX_MESSAGE_CHARS,
    SYSTEM_NOTICE,
    ChatChange,
    ChatViewModel,
    Sender,
    SubmitResult,
)

START = datetime(2026, 12, 13, 14, 2, 30, tzinfo=UTC)


class FakeWallClock:
    def __init__(self) -> None:
        self.now = START
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return self.now


@pytest.fixture
def clock() -> FakeWallClock:
    return FakeWallClock()


@pytest.fixture
def vm(clock: FakeWallClock) -> ChatViewModel:
    return ChatViewModel(clock)


def record(vm: ChatViewModel) -> list[ChatChange]:
    changes: list[ChatChange] = []
    vm.subscribe(changes.append)
    return changes


def test_the_notice_says_exactly_what_was_approved() -> None:
    assert SYSTEM_NOTICE == "NOVA is not connected to an AI yet. AI functionality arrives in M5."
    assert chat.VOICE_NOTICE == "Voice input arrives in a later milestone."


def test_a_message_is_shown_followed_by_the_notice(vm: ChatViewModel) -> None:
    changes = record(vm)
    assert vm.submit("Hello NOVA") is SubmitResult.SENT
    user, notice = vm.messages
    assert (user.sender, user.text) == (Sender.USER, "Hello NOVA")
    assert (notice.sender, notice.text) == (Sender.SYSTEM, SYSTEM_NOTICE)
    assert changes == [ChatChange(added=(user, notice))]
    assert vm.has_messages


@pytest.mark.parametrize("text", ["", " ", "\n", " \n\t \r\n ", "\u2028", "\u3000"])
def test_empty_messages_are_ignored(vm: ChatViewModel, clock: FakeWallClock, text: str) -> None:
    changes = record(vm)
    assert vm.submit(text) is SubmitResult.EMPTY
    assert vm.messages == ()
    assert changes == []
    assert clock.calls == 0
    assert not vm.has_messages


def test_text_keeps_inner_lines_and_loses_outer_white_space(vm: ChatViewModel) -> None:
    vm.submit("  \n first line\r\nsecond\u2028third\u2029\n\n fourth  \n")
    assert vm.messages[0].text == "first line\nsecond\nthird\n\n\n fourth"


def test_message_length_limit(vm: ChatViewModel) -> None:
    changes = record(vm)
    assert vm.submit("x" * (MAX_MESSAGE_CHARS + 1)) is SubmitResult.TOO_LONG
    assert vm.messages == ()
    assert changes == []
    # The limit counts the text that would be sent, without outer white space.
    assert vm.submit("  " + "x" * MAX_MESSAGE_CHARS + "\n") is SubmitResult.SENT
    assert len(vm.messages[0].text) == MAX_MESSAGE_CHARS


def test_check_never_changes_anything(vm: ChatViewModel) -> None:
    assert chat.check("hi") is SubmitResult.SENT
    assert chat.check("  ") is SubmitResult.EMPTY
    assert chat.check("x" * (MAX_MESSAGE_CHARS + 1)) is SubmitResult.TOO_LONG
    assert vm.messages == ()


def test_too_long_notice_names_the_limit_and_the_length() -> None:
    assert chat.too_long_notice("x" * 4213) == (
        "Messages can be up to 4,000 characters; this one has 4,213."
    )


def test_no_reply_is_ever_simulated(vm: ChatViewModel, clock: FakeWallClock) -> None:
    """Only the user's own messages and the fixed local notice ever appear; nothing
    arrives later (the model has no timer, task or thread)."""
    texts = ["hi", "are you there?", "what is 2 + 2?", "hello?"]
    for text in texts:
        vm.submit(text)
        clock.now += timedelta(minutes=5)
    users = [m for m in vm.messages if m.sender is Sender.USER]
    others = [m for m in vm.messages if m.sender is not Sender.USER]
    assert [m.text for m in users] == texts
    assert [m.text for m in others] == [SYSTEM_NOTICE]  # the notice, once
    assert {m.sender for m in others} == {Sender.SYSTEM}
    assert set(Sender) == {Sender.USER, Sender.SYSTEM}  # no assistant / AI sender exists
    before = vm.messages
    clock.now += timedelta(hours=1)
    assert vm.messages == before


def test_messages_carry_their_time_from_the_clock(vm: ChatViewModel, clock: FakeWallClock) -> None:
    vm.submit("first")
    clock.now = START.replace(hour=9, minute=5)
    vm.submit("second")
    assert [m.time_label for m in vm.messages] == ["14:02", "14:02", "09:05"]
    assert vm.messages[0].accessible_text == "You, 14:02: first"
    assert vm.messages[1].accessible_text == f"System notice, 14:02: {SYSTEM_NOTICE}"


def test_ids_are_unique_and_increasing(vm: ChatViewModel) -> None:
    for text in ("a", "b", "c"):
        vm.submit(text)
    ids = [m.id for m in vm.messages]
    assert ids == sorted(set(ids))


def test_message_text_stays_out_of_reprs(vm: ChatViewModel) -> None:
    vm.submit("my password is hunter2")
    assert "hunter2" not in repr(vm.messages[0])
    assert "hunter2" not in repr(vm)
    assert "hunter2" not in repr(vm.messages)


def test_the_notice_is_shown_once_per_conversation(vm: ChatViewModel) -> None:
    changes = record(vm)
    for text in ("one", "two", "three"):
        vm.submit(text)
    assert [m.text for m in vm.messages] == ["one", SYSTEM_NOTICE, "two", "three"]
    assert [len(change.added) for change in changes] == [2, 1, 1]
    assert vm.notice_shown


def test_a_new_conversation_shows_the_notice_again(vm: ChatViewModel) -> None:
    vm.submit("one")
    vm.clear()
    assert not vm.notice_shown
    vm.submit("two")
    vm.submit("three")
    assert [m.text for m in vm.messages] == ["two", SYSTEM_NOTICE, "three"]


def test_old_messages_are_dropped_oldest_first(clock: FakeWallClock) -> None:
    vm = ChatViewModel(clock, max_messages=4)
    changes = record(vm)
    for text in ("one", "two", "three", "four"):
        vm.submit(text)
    # "one" goes; its notice would be left at the top without it, so it goes too.
    assert [m.text for m in vm.messages] == ["two", "three", "four"]
    assert changes[-1] == ChatChange(added=changes[-1].added, removed=2)
    assert not vm.notice_shown


def test_a_dropped_notice_comes_back_with_the_next_message(clock: FakeWallClock) -> None:
    """With the notice gone from the kept history, the next message brings it back, so
    a long conversation never loses the explanation."""
    vm = ChatViewModel(clock, max_messages=4)
    for text in ("one", "two", "three", "four", "five"):
        vm.submit(text)
    assert vm.notice_shown
    assert [m.text for m in vm.messages] == ["three", "four", "five", SYSTEM_NOTICE]
    assert len(vm.messages) <= 4


@pytest.mark.parametrize("limit", [2, 3, 5, 400])
def test_the_cap_holds_and_the_top_is_never_an_orphan_notice(
    clock: FakeWallClock, limit: int
) -> None:
    vm = ChatViewModel(clock, max_messages=limit)
    for number in range(limit * 3):
        vm.submit(f"message {number}")
        messages = list(vm.messages)
        assert len(messages) <= limit
        assert messages[0].sender is Sender.USER
        assert sum(m.sender is Sender.SYSTEM for m in messages) <= 1


def test_the_default_cap_is_400() -> None:
    assert chat.MAX_MESSAGES == 400
    assert MAX_MESSAGE_CHARS == 4000


def test_an_odd_limit_never_leaves_an_orphan_notice(clock: FakeWallClock) -> None:
    vm = ChatViewModel(clock, max_messages=3)
    for text in ("one", "two", "three"):
        vm.submit(text)
        messages = list(vm.messages)
        assert messages[0].sender is Sender.USER
        assert len(messages) <= 3


def test_the_limit_must_hold_a_message_and_its_notice(clock: FakeWallClock) -> None:
    with pytest.raises(ValueError, match="at least 2"):
        ChatViewModel(clock, max_messages=1)


def test_clear_forgets_everything(vm: ChatViewModel) -> None:
    vm.submit("a")
    vm.submit("b")
    changes = record(vm)
    vm.clear()
    assert vm.messages == ()
    assert changes == [ChatChange(removed=3)]
    vm.clear()  # nothing to clear: no change event
    assert len(changes) == 1


def test_unsubscribe(vm: ChatViewModel) -> None:
    changes: list[ChatChange] = []
    unsubscribe = vm.subscribe(changes.append)
    unsubscribe()
    unsubscribe()  # twice is harmless
    vm.submit("a")
    assert changes == []


def test_a_new_model_starts_empty(clock: FakeWallClock) -> None:
    """The conversation lives in one object in memory: a new one (a new NOVA window or a
    restart) starts with nothing."""
    first = ChatViewModel(clock)
    first.submit("remember this")
    assert ChatViewModel(clock).messages == ()


def test_the_default_clock_is_local_time() -> None:
    vm = ChatViewModel()
    vm.submit("a")
    sent_at = vm.messages[0].sent_at
    assert sent_at.tzinfo is not None
    assert abs(sent_at - datetime.now(UTC)) < timedelta(minutes=1)
