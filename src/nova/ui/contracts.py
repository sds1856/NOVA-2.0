"""Everything the desktop UI may know about NOVA: frozen snapshots and one small protocol.

The UI never touches core services or the kernel. It receives immutable status
snapshots, built from the real backend state by ``nova.runtime.ui_backend``, and sends
a few commands through :class:`Backend`. This module imports neither Qt nor
``nova.core`` (an architecture test enforces it), so it is shared by the Qt-free runtime
and by the UI without either depending on the other's internals.

Snapshots never carry secret values: they hold names, states and short descriptions
only, and a test passes every snapshot field through the secret guards.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, Protocol

ReduceMotion = Literal["system", "on", "off"]


class Health(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"  # no report yet (for example while starting)


class Phase(StrEnum):
    """Where the backend is in its lifecycle."""

    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"  # the kernel could not be started


class NetworkState(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"  # checks configured, no result yet
    NOT_CHECKED = "NOT_CHECKED"  # no targets configured: zero network traffic


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    name: str
    health: Health
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    name: str
    state: str  # the kernel's module state, e.g. RUNNING, DISABLED, FAILED
    reason: str = ""


@dataclass(frozen=True, slots=True)
class KernelStatus:
    running: bool
    modules: tuple[ModuleInfo, ...]
    events_published: int
    events_dropped: int
    active_tasks: int
    busy_threads: int
    max_workers: int
    max_loop_lag_ms: float
    warnings: tuple[str, ...] = ()

    @property
    def modules_running(self) -> int:
        return sum(1 for m in self.modules if m.state == "RUNNING")


@dataclass(frozen=True, slots=True)
class NetworkStatus:
    state: NetworkState
    detail: str
    targets: int


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    """The backend's state at one moment. ``sequence`` increases with every snapshot."""

    sequence: int
    phase: Phase
    overall: Health
    services: tuple[ServiceStatus, ...]
    kernel: KernelStatus | None  # None until the kernel has started
    network: NetworkStatus
    local_only: bool
    app_name: str
    version: str
    data_folder: str
    uptime_s: float


REDUCE_MOTION_CHOICES: tuple[ReduceMotion, ...] = ("system", "on", "off")
PreferenceSource = Literal["default", "config", "saved"]


@dataclass(frozen=True, slots=True)
class UiPreferences:
    """The ``[ui]`` settings: the only two preferences the window may change."""

    reduce_motion: ReduceMotion = "system"
    tray_icon: bool = True


@dataclass(frozen=True, slots=True)
class PreferenceState:
    """The preferences in effect and where each one comes from: a choice saved from the
    Settings page (``saved``), ``config.toml`` / environment (``config``) or the
    built-in default. ``problems`` explains anything that was ignored."""

    preferences: UiPreferences
    reduce_motion_source: PreferenceSource = "default"
    tray_icon_source: PreferenceSource = "default"
    problems: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SaveResult:
    """The outcome of a preference change. ``ok`` False: nothing changed, and
    ``message`` says why (never a raw exception or a secret)."""

    ok: bool
    message: str
    state: PreferenceState


@dataclass(frozen=True, slots=True)
class ConfigEntry:
    key: str
    value: str  # display text; lists of hosts are summarised, never echoed


@dataclass(frozen=True, slots=True)
class ConfigSection:
    name: str  # the [section] name in config.toml
    entries: tuple[ConfigEntry, ...]


@dataclass(frozen=True, slots=True)
class ConfigurationView:
    """The configuration in effect, read-only, for display. Built from the validated
    settings and passed through NOVA's redactor; secrets are never in configuration."""

    config_file: str
    config_file_present: bool
    sources: tuple[str, ...]
    problems: tuple[str, ...]
    sections: tuple[ConfigSection, ...]


StatusListener = Callable[[StatusSnapshot], None]


# ---------------------------------------------------------------------- chat (M7)

MessageRole = Literal["user", "assistant", "nova"]  # assistant = an AI; nova = NOVA itself
MessageState = Literal["complete", "streaming", "stopped", "interrupted", "failed"]


class ChatUpdateKind(StrEnum):
    USER = "user"  # the user's message was saved (``message``)
    REFUSED = "refused"  # not sent, not saved; ``error`` says why
    REPLY_STARTED = "reply_started"  # a new reply message (``message``, empty text)
    REPLY_TEXT = "reply_text"  # ``message`` holds the whole text received so far
    REPLY_FINISHED = "reply_finished"  # ``message.state`` is final; ``error`` if it failed
    IDLE = "idle"  # no reply is being written in this conversation any more
    ERROR = "error"  # the request could not be carried out; ``error`` says why


@dataclass(frozen=True, slots=True)
class ConversationSummary:
    conversation_id: int
    title: str = field(repr=False)
    updated_at: str  # ISO 8601 UTC
    message_count: int


@dataclass(frozen=True, slots=True)
class ChatMessageView:
    message_id: int
    role: MessageRole
    writer: str  # "You", "NOVA" or the AI service's name: shown with every reply
    text: str = field(repr=False)
    state: MessageState = "complete"
    provider_id: str | None = None
    created_at: str = ""  # ISO 8601 UTC when saved; "" for a reply still arriving


@dataclass(frozen=True, slots=True)
class ChatUpdate:
    kind: ChatUpdateKind
    conversation_id: int
    message: ChatMessageView | None = None
    error: str = ""  # safe to show
    saved: bool = True  # False: the database could not record it


ChatListener = Callable[[ChatUpdate], None]


@dataclass(frozen=True, slots=True)
class ActionResult:
    """The outcome of a command. ``ok`` False: nothing changed; ``message`` says why
    (never a raw exception or a secret)."""

    ok: bool
    message: str
    conversation_id: int | None = None


# ---------------------------------------------------------------------- AI providers (M7)


@dataclass(frozen=True, slots=True)
class ProviderView:
    """One AI service NOVA knows. Never holds a key: only whether one is saved."""

    provider_id: str
    display_name: str
    in_use: bool  # listed in the provider order
    position: int | None  # 1-based place in the order, None when not in use
    model: str  # "" = the service's default model
    default_model: str
    key_saved: bool
    state: str  # "ready", "not_set_up", "local_only", ... or "not_in_use"
    reason: str  # safe to show
    privacy_note: str
    key_page: str  # where a free key is created
    last_check: str = ""  # the result of the last "Check" (an explicit request)


@dataclass(frozen=True, slots=True)
class ProvidersView:
    providers: tuple[ProviderView, ...]
    local_only: bool
    keys_available: bool  # Windows Credential Manager can be used
    keys_unavailable_reason: str
    source: Literal["default", "config", "saved"]  # where the order comes from
    problems: tuple[str, ...] = ()


class UiUnavailableError(RuntimeError):
    """The desktop UI cannot be shown (for example Qt cannot be loaded, no display)."""


class Backend(Protocol):
    """Commands and data the UI may use. Every method is safe to call from the GUI thread."""

    def preferences(self) -> UiPreferences:
        """The UI preferences in effect."""
        ...

    def preference_state(self) -> PreferenceState:
        """The preferences in effect, with where each one comes from."""
        ...

    def save_preferences(self, preferences: UiPreferences) -> SaveResult:
        """Validate and save (in NOVA's database, ``ui:`` keys). Never raises for bad
        input or a storage failure: the result says what happened."""
        ...

    def reset_preferences(self) -> SaveResult:
        """Forget the saved choices: ``config.toml`` or the defaults apply again."""
        ...

    def configuration(self) -> ConfigurationView:
        """The configuration in effect, read-only."""
        ...

    def latest_status(self) -> StatusSnapshot | None:
        """The most recent snapshot, or None before the first one."""
        ...

    def watch_status(self, listener: StatusListener) -> Callable[[], None]:
        """Call ``listener`` with every new snapshot, on ANY thread; returns an unsubscribe.

        The UI's bridge moves each call onto the GUI thread.
        """
        ...

    def load_window_state(self) -> str | None:
        """The saved window geometry (opaque text), if any."""
        ...

    def save_window_state(self, state: str) -> None:
        """Remember the window geometry (opaque text) for the next start."""
        ...

    def request_quit(self) -> None:
        """Ask NOVA to shut down (bounded). Returns at once."""
        ...

    # ------------------------------------------------------------ chat

    def conversations(self) -> tuple[ConversationSummary, ...]:
        """Saved conversations, most recently used first."""
        ...

    def conversation_messages(self, conversation_id: int) -> tuple[ChatMessageView, ...]:
        """A conversation's messages, oldest first (a reply being written included)."""
        ...

    def send_message(self, conversation_id: int | None, text: str) -> ActionResult:
        """Save the message and start the reply; returns at once. ``conversation_id``
        None starts a new conversation (its id is in the result). Progress arrives
        through :meth:`watch_chat`."""
        ...

    def retry_reply(self, conversation_id: int) -> ActionResult:
        """Answer the conversation's last question again. Only when the user asks."""
        ...

    def stop_reply(self, conversation_id: int) -> None:
        """Stop the reply being written; the part received is kept."""
        ...

    def is_replying(self, conversation_id: int) -> bool: ...

    def delete_conversation(self, conversation_id: int) -> ActionResult: ...

    def delete_all_conversations(self) -> ActionResult: ...

    def watch_chat(self, listener: ChatListener) -> Callable[[], None]:
        """Call ``listener`` with every chat update, on ANY thread; returns an unsubscribe."""
        ...

    # ------------------------------------------------------------ AI providers

    def providers(self) -> ProvidersView: ...

    def set_provider_order(self, provider_ids: tuple[str, ...]) -> ActionResult:
        """The services NOVA may use, in the order it tries them (empty: none)."""
        ...

    def set_provider_model(self, provider_id: str, model: str) -> ActionResult: ...

    def save_provider_key(self, provider_id: str, key: str) -> ActionResult:
        """Save a key in Windows Credential Manager. The key is never shown, logged or
        stored anywhere else."""
        ...

    def remove_provider_key(self, provider_id: str) -> ActionResult: ...

    def check_provider(self, provider_id: str) -> ActionResult:
        """Send one request to check the key works (only when the user asks). The
        result appears in :meth:`providers` as ``last_check``."""
        ...

    def reset_providers(self) -> ActionResult:
        """Forget the order and models saved here: ``config.toml`` applies again."""
        ...
