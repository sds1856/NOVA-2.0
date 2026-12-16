"""The conversation on the Chat page, independent of Qt (ADR-0006, ADR-0009).

* **Real replies only.** Messages come from NOVA's backend: the user's own, replies
  from an AI service (labelled with that service's name), and NOVA's built-in answers
  (labelled "NOVA (not AI)"), e.g. when no AI service is set up. Nothing here makes up
  a reply, a typing indicator or a "thinking" state: "writing" is shown only while a
  real reply is arriving.
* **Saved history.** Conversations live in NOVA's local database; this object shows
  one of them (or a new one) and asks the backend to send, stop, retry, open and
  delete. Updates arrive through :meth:`ChatViewModel.apply` on the UI thread.
* Message text is kept out of ``repr()`` (and so out of tracebacks).

Time comes from an injected clock, so tests are deterministic.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from nova.ui.contracts import (
    ActionResult,
    ChatMessageView,
    ChatUpdate,
    ChatUpdateKind,
    ConversationSummary,
    ProvidersView,
)

VOICE_NOTICE = "Voice input arrives in a later milestone."
NEW_TITLE = "New conversation"
MAX_MESSAGE_CHARS = 16_000  # the backend's limit too
# A conversation shows at most this many of its newest messages.
MAX_MESSAGES = 400
REPLY_ANNOUNCE_CHARS = 600  # a finished reply is read out up to this length
NOVA_LABEL = "NOVA (not AI)"

WallClock = Callable[[], datetime]
# Text is shown as typed except for line breaks, which become "\n" everywhere.
_LINE_BREAKS = str.maketrans({"\u2028": "\n", "\u2029": "\n", "\r": "\n"})
_STATE_LABELS = {
    "streaming": "writing...",
    "stopped": "stopped",
    "interrupted": "cut off",
    "failed": "failed",
}


def _local_now() -> datetime:
    return datetime.now().astimezone()


class Sender(StrEnum):
    USER = "user"
    AI = "assistant"  # an AI service; ``writer`` is its name
    NOVA = "nova"  # NOVA itself (built-in commands, explanations): never an AI


class SubmitResult(StrEnum):
    SENT = "sent"
    EMPTY = "empty"  # nothing but white space: ignored
    TOO_LONG = "too_long"  # kept in the input; the user is told the limit
    BUSY = "busy"  # a reply is still arriving in this conversation
    REFUSED = "refused"  # the backend did not send it; ``ChatViewModel.problem`` says why


@dataclass(frozen=True, slots=True)
class ChatMessage:
    id: int
    sender: Sender
    text: str = field(repr=False)
    sent_at: datetime
    writer: str = ""
    state: str = "complete"
    provider_id: str | None = None

    @property
    def time_label(self) -> str:
        return self.sent_at.strftime("%H:%M")

    @property
    def sender_label(self) -> str:
        if self.sender is Sender.USER:
            return "You"
        if self.sender is Sender.NOVA:
            return NOVA_LABEL
        return self.writer or "AI"

    @property
    def state_label(self) -> str:
        return _STATE_LABELS.get(self.state, "")

    @property
    def meta_label(self) -> str:
        parts = [self.sender_label, self.time_label]
        if self.state_label:
            parts.append(self.state_label)
        return "  ·  ".join(parts)

    @property
    def accessible_text(self) -> str:
        """What a screen reader says for this message."""
        return f"{self.meta_label.replace('  ·  ', ', ')}: {self.text}"


@dataclass(frozen=True, slots=True)
class ChatChange:
    """One change, in order: with ``reset`` the whole list was replaced; otherwise
    ``removed`` messages were dropped from the start, the rows in ``updated`` changed
    (indexes after the removal), then ``added`` were appended. ``notice`` is something
    to tell the user, ``announcement`` something for screen readers."""

    reset: bool = False
    added: tuple[ChatMessage, ...] = ()
    removed: int = 0
    updated: tuple[int, ...] = ()
    notice: str = ""
    announcement: str = ""


ChatListener = Callable[[ChatChange], None]


class ChatCommands(Protocol):
    """The part of the backend the conversation uses."""

    def conversations(self) -> tuple[ConversationSummary, ...]: ...
    def conversation_messages(self, conversation_id: int) -> tuple[ChatMessageView, ...]: ...
    def send_message(self, conversation_id: int | None, text: str) -> ActionResult: ...
    def retry_reply(self, conversation_id: int) -> ActionResult: ...
    def stop_reply(self, conversation_id: int) -> None: ...
    def is_replying(self, conversation_id: int) -> bool: ...
    def delete_conversation(self, conversation_id: int) -> ActionResult: ...
    def delete_all_conversations(self) -> ActionResult: ...


def normalize(text: str) -> str:
    """The text that would be sent: unified line breaks, outer white space removed."""
    return text.replace("\r\n", "\n").translate(_LINE_BREAKS).strip()


def check(text: str) -> SubmitResult:
    """Whether ``text`` could be sent (without sending it)."""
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
    def __init__(
        self,
        backend: ChatCommands,
        clock: WallClock = _local_now,
        *,
        max_messages: int = MAX_MESSAGES,
    ) -> None:
        if max_messages < 2:
            raise ValueError("max_messages must be at least 2")
        self._backend = backend
        self._clock = clock
        self._max = max_messages
        self._messages: list[ChatMessage] = []
        self._listeners: list[ChatListener] = []
        self._conversation: int | None = None
        self._title = NEW_TITLE
        self._busy = False
        self._adopting = False  # inside send_message for a new conversation
        self.problem = ""  # why the last command did not happen (safe to show)

    def __repr__(self) -> str:
        return (
            f"ChatViewModel(conversation={self._conversation}, "
            f"messages={len(self._messages)}, busy={self._busy})"
        )

    # ------------------------------------------------------------ state

    @property
    def messages(self) -> tuple[ChatMessage, ...]:
        return tuple(self._messages)

    @property
    def has_messages(self) -> bool:
        return bool(self._messages)

    @property
    def conversation_id(self) -> int | None:
        return self._conversation

    @property
    def title(self) -> str:
        return self._title

    @property
    def busy(self) -> bool:
        """True while a reply is on its way in this conversation."""
        return self._busy

    @property
    def writing_label(self) -> str:
        """Who is writing now, for the status line ("" when nobody is)."""
        if not self._busy:
            return ""
        last = self._messages[-1] if self._messages else None
        if last is not None and last.state == "streaming":
            return f"{last.sender_label} is writing..."
        return "Waiting for the reply..."

    @property
    def can_retry(self) -> bool:
        """The last question can be answered again: nothing is arriving, and it did
        not get a complete AI answer (stopped, cut off, failed or answered by NOVA)."""
        if self._busy or self._conversation is None or not self._messages:
            return False
        question = next((m for m in reversed(self._messages) if m.sender is Sender.USER), None)
        if question is None or question.text.startswith("/"):
            return False
        last = self._messages[-1]
        return not (last.sender is Sender.AI and last.state == "complete")

    def subscribe(self, listener: ChatListener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    # ------------------------------------------------------------ commands

    def submit(self, text: str) -> SubmitResult:
        """Send the message. It appears once the backend has saved it."""
        result = check(text)
        if result is not SubmitResult.SENT:
            return result
        if self._busy:
            self.problem = "NOVA is still answering. Stop the reply or wait."
            return SubmitResult.BUSY
        new = self._conversation is None
        self._adopting = new
        try:
            outcome = self._backend.send_message(self._conversation, normalize(text))
        finally:
            self._adopting = False
        if not outcome.ok:
            if new:
                self._conversation = None
            self.problem = outcome.message
            self._emit(ChatChange(notice=outcome.message))
            return SubmitResult.REFUSED
        self._conversation = outcome.conversation_id
        if new:
            self._title = normalize(text).split("\n", 1)[0][:80] or NEW_TITLE
        self._busy = True
        self.problem = ""
        self._emit(ChatChange())
        return SubmitResult.SENT

    def stop(self) -> None:
        if self._busy and self._conversation is not None:
            self._backend.stop_reply(self._conversation)

    def retry(self) -> bool:
        if not self.can_retry or self._conversation is None:
            return False
        outcome = self._backend.retry_reply(self._conversation)
        if not outcome.ok:
            self.problem = outcome.message
            self._emit(ChatChange(notice=outcome.message))
            return False
        self._busy = True
        self._emit(ChatChange())
        return True

    def conversations(self) -> tuple[ConversationSummary, ...]:
        return self._backend.conversations()

    def new_conversation(self) -> None:
        """Start an empty conversation (the current one stays saved)."""
        self._show(None, NEW_TITLE, ())

    def open(self, conversation_id: int) -> bool:
        summary = next(
            (c for c in self._backend.conversations() if c.conversation_id == conversation_id),
            None,
        )
        if summary is None:
            self.problem = "That conversation no longer exists."
            self._emit(ChatChange(notice=self.problem))
            return False
        views = self._backend.conversation_messages(conversation_id)
        self._show(conversation_id, summary.title, views)
        return True

    def delete_current(self) -> ActionResult:
        if self._conversation is None:
            self.clear()
            return ActionResult(True, "Cleared.")
        result = self._backend.delete_conversation(self._conversation)
        if result.ok:
            self.new_conversation()
        self._emit(ChatChange(notice=result.message))
        return result

    def delete_all(self) -> ActionResult:
        result = self._backend.delete_all_conversations()
        if result.ok:
            self.new_conversation()
        self._emit(ChatChange(notice=result.message))
        return result

    def clear(self) -> None:
        """Stop showing the conversation (it stays saved), e.g. when the window closes."""
        self._show(None, NEW_TITLE, ())

    # ------------------------------------------------------------ updates from the backend

    def apply(self, update: ChatUpdate) -> None:
        if update.conversation_id != self._conversation:
            if not (self._adopting and self._conversation is None):
                return  # another conversation (it is saved; it shows when opened)
            self._conversation = update.conversation_id
        kind = update.kind
        if kind is ChatUpdateKind.IDLE:
            if self._busy:
                self._busy = False
                self._emit(ChatChange())
            return
        if kind in (ChatUpdateKind.REFUSED, ChatUpdateKind.ERROR):
            self.problem = update.error
            self._emit(ChatChange(notice=update.error))
            return
        view = update.message
        if view is None:
            return
        message = self._from_view(view)
        index = next((i for i, m in enumerate(self._messages) if m.id == message.id), None)
        if index is not None:
            existing = self._messages[index]
            message = ChatMessage(
                message.id,
                message.sender,
                message.text,
                existing.sent_at,
                message.writer,
                message.state,
                message.provider_id,
            )
            self._messages[index] = message
            change = ChatChange(updated=(index,))
        else:
            self._messages.append(message)
            removed = self._trim()
            change = ChatChange(added=(message,), removed=removed)
        if kind is ChatUpdateKind.REPLY_FINISHED:
            notice = update.error
            if not update.saved:
                notice = (notice + " " if notice else "") + "This reply could not be saved."
            change = ChatChange(
                added=change.added,
                removed=change.removed,
                updated=change.updated,
                notice=notice,
                announcement=_reply_announcement(message),
            )
        self._emit(change)

    # ------------------------------------------------------------ helpers

    def _show(
        self, conversation_id: int | None, title: str, views: tuple[ChatMessageView, ...]
    ) -> None:
        self._conversation = conversation_id
        self._title = title or NEW_TITLE
        self._messages = [self._from_view(v) for v in views[-self._max :]]
        self._busy = conversation_id is not None and self._backend.is_replying(conversation_id)
        self.problem = ""
        self._emit(ChatChange(reset=True))

    def _from_view(self, view: ChatMessageView) -> ChatMessage:
        return ChatMessage(
            view.message_id,
            Sender(view.role),
            view.text,
            self._time(view.created_at),
            view.writer,
            view.state,
            view.provider_id,
        )

    def _time(self, stamp: str) -> datetime:
        if stamp:
            try:
                return datetime.fromisoformat(stamp).astimezone()
            except ValueError:
                pass
        return self._clock()

    def _trim(self) -> int:
        drop = max(len(self._messages) - self._max, 0)
        del self._messages[:drop]
        return drop

    def _emit(self, change: ChatChange) -> None:
        for listener in list(self._listeners):
            listener(change)


def _reply_announcement(message: ChatMessage) -> str:
    text = message.text
    if len(text) > REPLY_ANNOUNCE_CHARS:
        text = text[:REPLY_ANNOUNCE_CHARS] + "... (the rest is in the conversation)"
    state = f" ({message.state_label})" if message.state_label else ""
    return f"{message.sender_label}{state}: {text}"


def ai_notice(view: ProvidersView | None) -> str:
    """One honest line about where replies come from, shown with an empty conversation."""
    commands_only = "NOVA answers built-in commands only (type /help)"
    if view is None:
        return f"{commands_only}."
    in_use = sorted((p for p in view.providers if p.in_use), key=lambda p: p.position or 0)
    if view.local_only:
        return f"Local only is on: nothing is sent to cloud AI services, so {commands_only}."
    if not in_use:
        return (
            f"No AI service is set up, so {commands_only}. "
            "You can add a free one in Settings > AI services."
        )
    ready = [p.display_name for p in in_use if p.state == "ready"]
    if ready:
        return f"Replies come from {', '.join(ready)}; every reply shows who wrote it."
    first = in_use[0]
    why = f" ({first.reason})" if first.reason else ""
    return f"{first.display_name} is not ready{why}. Until then {commands_only}."
