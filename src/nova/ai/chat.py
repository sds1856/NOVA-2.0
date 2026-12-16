"""Conversations: one user message in, a stored and streamed reply out (ADR-0009).

``ChatEngine`` sits between the chat window and the AI service:

* **History.** Every user message and every reply is saved in NOVA's local database
  (``chat_messages``), so conversations survive a restart. A reply is saved while it
  streams (``streaming``) and finished as ``complete``, ``stopped`` (the user pressed
  Stop), ``interrupted`` (the connection broke, or NOVA stopped) or ``failed``.
* **Who wrote it.** A reply comes from an AI service (its id and display name) or from
  NOVA itself (``role = "nova"``: built-in commands, "AI is unavailable" explanations
  and error notes). NOVA's own text is never presented as an AI answer.
* **Context.** The AI receives the earlier turns of the same conversation that were
  answered completely by an AI, newest last, within a size limit. Commands, NOVA's
  notes and stopped or broken replies are never sent.
* **Keys stay private.** A message that contains a saved API key, or something shaped
  like one, is neither sent nor saved.
* **One reply at a time per conversation.** Retry answers the last question again
  without storing it twice; it never runs by itself.

The engine runs on the kernel's event loop; callers start it as a supervised task.
Cancelling that task is how Stop works: the part already received is kept.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

from nova.ai.errors import AIError, ContentRejectedError, ReplyInterruptedError
from nova.ai.service import AIService
from nova.ai.types import ChatMessage, Role
from nova.core.errors import StorageError
from nova.core.redaction import REDACTOR, Redactor

log = logging.getLogger("nova.ai.chat")

MAX_INPUT_CHARS = 16_000
MAX_CONTEXT_MESSAGES = 20
MAX_CONTEXT_CHARS = 24_000
SAVE_INTERVAL_S = 1.0  # a streaming reply is written to the database at most this often
KEY_IN_MESSAGE_NOTICE = (
    "This message looks like it contains an API key, token or private key, so NOVA did "
    "not send or save it. Keys belong in Settings > AI services (Windows Credential Manager)."
)


class StoredMessage(Protocol):
    @property
    def id(self) -> int: ...
    @property
    def role(self) -> str: ...
    @property
    def content(self) -> str: ...
    @property
    def provider_id(self) -> str | None: ...
    @property
    def state(self) -> str: ...


class HistoryStore(Protocol):
    """The part of :class:`nova.core.storage.Storage` the engine uses."""

    def create_conversation(self, title: str) -> int: ...
    def get_conversation(self, conversation_id: int) -> object | None: ...
    def add_chat_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
        *,
        provider_id: str | None = None,
        state: str = "complete",
    ) -> int: ...
    def update_chat_message(
        self,
        message_id: int,
        *,
        content: str | None = None,
        state: str | None = None,
        provider_id: str | None = None,
    ) -> bool: ...
    def chat_messages(self, conversation_id: int) -> Sequence[StoredMessage]: ...


class EventKind(StrEnum):
    CONVERSATION = "conversation"  # a new conversation was created for this message
    USER = "user"  # the user's message was saved
    REFUSED = "refused"  # not sent and not saved (text says why)
    REPLY_STARTED = "reply_started"
    REPLY_TEXT = "reply_text"  # ``text`` is the new piece
    REPLY_FINISHED = "reply_finished"  # ``state`` and, if it went wrong, ``error``


class ReplyState(StrEnum):
    COMPLETE = "complete"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ChatEvent:
    kind: EventKind
    conversation_id: int
    message_id: int | None = None
    role: str = ""  # "user", "assistant" (an AI) or "nova" (NOVA itself)
    provider_id: str | None = None
    writer: str = ""  # shown to the user: the AI service's name, or "NOVA"
    text: str = field(default="", repr=False)
    state: ReplyState | None = None
    error: str = ""  # safe to show
    saved: bool = True  # False when the database could not record it

    def __repr__(self) -> str:
        return (
            f"ChatEvent({self.kind.value}, conversation={self.conversation_id}, "
            f"message={self.message_id}, role={self.role!r}, provider={self.provider_id!r}, "
            f"state={self.state}, {len(self.text)} chars)"
        )


Listener = Callable[[ChatEvent], None]


class ChatBusyError(RuntimeError):
    """A reply is already being written in this conversation."""


class _Stop:
    """Why a reply task was cancelled: the user's Stop, or NOVA stopping."""

    def __init__(self) -> None:
        self.by_user = False


class ChatEngine:
    def __init__(
        self,
        service: Callable[[], AIService],
        history: HistoryStore,
        *,
        redactor: Redactor = REDACTOR,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service = service  # a getter: the service can be replaced while NOVA runs
        self._history = history
        self._redactor = redactor
        self._clock = clock
        self._active: dict[int, _Stop] = {}

    # ------------------------------------------------------------ public

    def busy(self, conversation_id: int) -> bool:
        return conversation_id in self._active

    def mark_stop_requested(self, conversation_id: int) -> None:
        """Called just before the reply task is cancelled because the user pressed Stop."""
        stop = self._active.get(conversation_id)
        if stop is not None:
            stop.by_user = True

    async def send(self, conversation_id: int | None, text: str, on_event: Listener) -> int:
        """Save ``text`` as the user's message and write the reply. Returns the
        conversation id (a new conversation when ``conversation_id`` is None)."""
        message = text.replace("\r\n", "\n").strip()
        if not message:
            raise ValueError("The message is empty")
        if len(message) > MAX_INPUT_CHARS:
            raise ValueError(f"Messages can be up to {MAX_INPUT_CHARS:,} characters")
        if conversation_id is not None and self.busy(conversation_id):
            raise ChatBusyError("NOVA is still answering in this conversation")
        if self._redactor.contains_secret(message):
            on_event(ChatEvent(EventKind.REFUSED, conversation_id or 0, text=KEY_IN_MESSAGE_NOTICE))
            return conversation_id or 0
        if conversation_id is None or self._history.get_conversation(conversation_id) is None:
            conversation_id = self._history.create_conversation(message)
            on_event(ChatEvent(EventKind.CONVERSATION, conversation_id))
        earlier = list(self._history.chat_messages(conversation_id))
        user_id = self._history.add_chat_message(conversation_id, "user", message)
        on_event(
            ChatEvent(
                EventKind.USER, conversation_id, user_id, role="user", writer="You", text=message
            )
        )
        await self._answer(conversation_id, message, context(earlier), on_event)
        return conversation_id

    async def retry(self, conversation_id: int, on_event: Listener) -> None:
        """Answer the conversation's last question again (after a failure or Stop). The
        question is not stored twice; the earlier answer stays visible above."""
        if self.busy(conversation_id):
            raise ChatBusyError("NOVA is still answering in this conversation")
        messages = list(self._history.chat_messages(conversation_id))
        index = last_question(messages, self._service().responder.is_command)
        if index is None:
            raise ValueError("There is no question to answer again")
        await self._answer(
            conversation_id, messages[index].content, context(messages[:index]), on_event
        )

    # ------------------------------------------------------------ the reply

    async def _answer(
        self,
        conversation_id: int,
        message: str,
        history: Sequence[ChatMessage],
        on_event: Listener,
    ) -> None:
        stop = _Stop()
        self._active[conversation_id] = stop
        reply = _Reply(self, conversation_id, on_event)
        try:
            async for part in self._service().reply(message, history):
                reply.add(part.provider_id, part.text)
            reply.finish(ReplyState.COMPLETE)
        except asyncio.CancelledError:
            reply.finish(ReplyState.STOPPED if stop.by_user else ReplyState.INTERRUPTED)
            raise
        except ReplyInterruptedError as exc:
            reply.finish(ReplyState.INTERRUPTED, f"The reply was cut off: {exc.cause}")
        except ContentRejectedError as exc:
            reply.finish(ReplyState.FAILED, str(exc))
        except AIError as exc:
            reply.finish(ReplyState.FAILED, str(exc))
        except Exception:
            log.exception("Writing a reply failed")
            reply.finish(ReplyState.FAILED, "Something went wrong while writing the reply")
        finally:
            self._active.pop(conversation_id, None)

    def _writer(self, provider_id: str | None) -> str:
        if provider_id is None:
            return "NOVA"
        for status in self._service().status():
            if status.provider_id == provider_id:
                return status.display_name
        return provider_id


class _Reply:
    """The reply being written: one message per writer (an AI service, or NOVA)."""

    def __init__(self, engine: ChatEngine, conversation_id: int, on_event: Listener) -> None:
        self._engine = engine
        self._history = engine._history  # pyright: ignore[reportPrivateUsage]
        self._clock = engine._clock  # pyright: ignore[reportPrivateUsage]
        self._conversation = conversation_id
        self._emit = on_event
        self._message_id: int | None = None
        self._provider: str | None = None
        self._text = ""
        self._saved_at = 0.0
        self._saved = True

    def add(self, provider_id: str | None, text: str) -> None:
        if self._message_id is None or provider_id != self._provider:
            if self._message_id is not None:
                self._close(ReplyState.COMPLETE)
            self._open(provider_id)
        self._text += text
        self._emit(
            ChatEvent(
                EventKind.REPLY_TEXT,
                self._conversation,
                self._message_id,
                role=self._role,
                provider_id=self._provider,
                text=text,
            )
        )
        if self._clock() - self._saved_at >= SAVE_INTERVAL_S:
            self._write(content=self._text)

    def finish(self, state: ReplyState, error: str = "") -> None:
        if self._message_id is not None:
            self._close(state, error)
            return
        if state is ReplyState.COMPLETE:
            return
        # Nothing arrived: NOVA notes what happened, so the conversation shows it.
        note = error or {
            ReplyState.STOPPED: "Stopped before a reply arrived.",
            ReplyState.INTERRUPTED: "NOVA stopped before a reply arrived.",
        }.get(state, "No reply.")
        self._open(None)
        self._text = note
        self._emit(
            ChatEvent(
                EventKind.REPLY_TEXT,
                self._conversation,
                self._message_id,
                role="nova",
                text=note,
            )
        )
        self._close(state, error)

    @property
    def _role(self) -> str:
        return "nova" if self._provider is None else "assistant"

    def _open(self, provider_id: str | None) -> None:
        self._provider = provider_id
        self._text = ""
        role = self._role
        try:
            self._message_id = self._history.add_chat_message(
                self._conversation, role, "", provider_id=provider_id, state="streaming"
            )
        except StorageError as exc:
            log.warning("Could not save a reply: %s", exc)
            self._message_id = -1
            self._saved = False
        self._saved_at = self._clock()
        self._emit(
            ChatEvent(
                EventKind.REPLY_STARTED,
                self._conversation,
                self._message_id,
                role=role,
                provider_id=provider_id,
                writer=self._engine._writer(provider_id),  # pyright: ignore[reportPrivateUsage]
            )
        )

    def _close(self, state: ReplyState, error: str = "") -> None:
        self._write(content=self._text, state=state.value)
        self._emit(
            ChatEvent(
                EventKind.REPLY_FINISHED,
                self._conversation,
                self._message_id,
                role=self._role,
                provider_id=self._provider,
                state=state,
                error=error,
                saved=self._saved,
            )
        )

    def _write(self, *, content: str, state: str | None = None) -> None:
        self._saved_at = self._clock()
        if self._message_id is None or self._message_id < 0:
            return
        try:
            self._history.update_chat_message(self._message_id, content=content, state=state)
        except StorageError as exc:
            log.warning("Could not save a reply: %s", exc)
            self._saved = False


# ---------------------------------------------------------------- context


def context(messages: Sequence[StoredMessage]) -> tuple[ChatMessage, ...]:
    """The earlier turns sent to the AI: each user message that an AI answered
    completely, with that answer. Newest last, at most ``MAX_CONTEXT_MESSAGES`` messages
    and ``MAX_CONTEXT_CHARS`` characters (older turns are dropped first)."""
    pairs: list[tuple[ChatMessage, ChatMessage]] = []
    for question, answer in itertools.pairwise(messages):
        if (
            question.role == "user"
            and answer.role == "assistant"
            and answer.state == "complete"
            and answer.content
        ):
            pairs.append(
                (
                    ChatMessage(Role.USER, question.content),
                    ChatMessage(Role.ASSISTANT, answer.content),
                )
            )
    chosen: list[tuple[ChatMessage, ChatMessage]] = []
    size = 0
    for pair in reversed(pairs):
        size += len(pair[0].content) + len(pair[1].content)
        if size > MAX_CONTEXT_CHARS or len(chosen) * 2 + 2 > MAX_CONTEXT_MESSAGES:
            break
        chosen.append(pair)
    return tuple(m for pair in reversed(chosen) for m in pair)


def last_question(
    messages: Sequence[StoredMessage], is_command: Callable[[str], bool]
) -> int | None:
    """The index of the conversation's last user message, if it is not a command."""
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role == "user":
            return None if is_command(messages[index].content) else index
    return None
