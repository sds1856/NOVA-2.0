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
from dataclasses import dataclass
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
