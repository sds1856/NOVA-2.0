"""The conversation on the Chat page, independent of Qt (ADR-0006).

M4 has no AI. The conversation is UI only:

* A message the user sends is shown. The first one in a conversation is followed by
  one honest local notice (``SYSTEM_NOTICE``), once: whenever the conversation holds
  no notice (it started, was cleared, or the notice was dropped with the oldest
  messages), the next message brings it back. Nothing ever answers: there is no
  reply, typing indicator or "thinking" state, because nothing could produce one.
* Nothing leaves this object. It holds no backend, kernel or storage reference, so a
  message cannot reach the kernel, the database, a log or the network; the conversation
  lives in memory only and is gone when NOVA closes (``clear`` is also called then).
* Message text is kept out of ``repr()`` (and so out of tracebacks): people paste all
  kinds of things into a chat box.

Time comes from an injected clock, so tests are deterministic.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

SYSTEM_NOTICE = "NOVA is not connected to an AI yet. AI functionality arrives in M5."
VOICE_NOTICE = "Voice input arrives in a later milestone."
MAX_MESSAGE_CHARS = 4000
# Older messages are dropped beyond this, so a long session cannot grow without bound.
MAX_MESSAGES = 400

WallClock = Callable[[], datetime]
# Text is shown as typed except for line breaks, which become "\n" everywhere.
_LINE_BREAKS = str.maketrans({"\u2028": "\n", "\u2029": "\n", "\r": "\n"})


def _local_now() -> datetime:
    return datetime.now().astimezone()


class Sender(StrEnum):
    USER = "user"
    SYSTEM = "system"  # NOVA's own local notice; never an AI reply


class SubmitResult(StrEnum):
    SENT = "sent"
    EMPTY = "empty"  # nothing but white space: ignored
    TOO_LONG = "too_long"  # kept in the input; the user is told the limit


@dataclass(frozen=True, slots=True)
class ChatMessage:
    id: int
    sender: Sender
    text: str = field(repr=False)
    sent_at: datetime

    @property
    def time_label(self) -> str:
        return self.sent_at.strftime("%H:%M")

    @property
    def sender_label(self) -> str:
        return "You" if self.sender is Sender.USER else "System notice"

    @property
    def accessible_text(self) -> str:
        """What a screen reader says for this message."""
        return f"{self.sender_label}, {self.time_label}: {self.text}"


@dataclass(frozen=True, slots=True)
class ChatChange:
    """One change to the conversation, in order: ``removed`` messages were dropped from
    the start (oldest first), then ``added`` were appended at the end."""

    added: tuple[ChatMessage, ...] = ()
    removed: int = 0


ChatListener = Callable[[ChatChange], None]


def normalize(text: str) -> str:
    """The text that would be sent: unified line breaks, outer white space removed."""
    return text.replace("\r\n", "\n").translate(_LINE_BREAKS).strip()


def check(text: str) -> SubmitResult:
    """Whether ``text`` would be sent (without sending it)."""
    clean = normalize(text)
    if not clean:
        return SubmitResult.EMPTY
    if len(clean) > MAX_MESSAGE_CHARS:
        return SubmitResult.TOO_LONG
    return SubmitResult.SENT


def too_long_notice(text: str) -> str:
    return (
        f"Messages can be up to {MAX_MESSAGE_CHARS:,} characters; "
        f"this one has {len(normalize(text)):,}."
    )


class ChatViewModel:
    def __init__(self, clock: WallClock = _local_now, *, max_messages: int = MAX_MESSAGES):
        if max_messages < 2:
            raise ValueError("max_messages must be at least 2")
        self._clock = clock
        self._max = max_messages
        self._messages: list[ChatMessage] = []
        self._listeners: list[ChatListener] = []
        self._next_id = 1

    def __repr__(self) -> str:
        return f"ChatViewModel(messages={len(self._messages)})"

    @property
    def messages(self) -> tuple[ChatMessage, ...]:
        return tuple(self._messages)

    @property
    def has_messages(self) -> bool:
        return bool(self._messages)

    @property
    def notice_shown(self) -> bool:
        """True while the conversation holds the AI-not-connected notice."""
        return any(message.sender is Sender.SYSTEM for message in self._messages)

    def subscribe(self, listener: ChatListener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def submit(self, text: str) -> SubmitResult:
        """Show the user's message (and the local notice, if the conversation has none
        yet). Nothing else happens: no reply is generated and the text goes nowhere."""
        result = check(text)
        if result is not SubmitResult.SENT:
            return result
        now = self._clock()
        added = [self._new(Sender.USER, normalize(text), now)]
        if not self.notice_shown:
            added.append(self._new(Sender.SYSTEM, SYSTEM_NOTICE, now))
        self._messages.extend(added)
        removed = self._trim()
        self._emit(ChatChange(added=tuple(added), removed=removed))
        return SubmitResult.SENT

    def clear(self) -> None:
        """Forget the whole conversation (called when the window closes)."""
        count = len(self._messages)
        self._messages.clear()
        if count:
            self._emit(ChatChange(removed=count))

    def _new(self, sender: Sender, text: str, sent_at: datetime) -> ChatMessage:
        message = ChatMessage(self._next_id, sender, text, sent_at)
        self._next_id += 1
        return message

    def _trim(self) -> int:
        """Drop the oldest messages beyond the limit; never leave a notice at the top
        without the message it belongs to."""
        drop = max(len(self._messages) - self._max, 0)
        while drop < len(self._messages) and self._messages[drop].sender is Sender.SYSTEM:
            drop += 1
        del self._messages[:drop]
        return drop

    def _emit(self, change: ChatChange) -> None:
        for listener in list(self._listeners):
            listener(change)
