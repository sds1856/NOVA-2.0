"""The UI's view of NOVA, built from the real backend state (``nova.ui.contracts.Backend``).

Snapshots come only from live objects: the health report, the kernel's diagnostics and
the connectivity monitor. Nothing is hard-coded or simulated. Every text field passes
through the redactor, and snapshots hold no references to core objects.

``refresh()`` must run where the kernel's state lives: on the kernel thread (or before
that thread starts). The UI-facing methods are thread-safe.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel

from nova.core.config import NovaSettings
from nova.core.connectivity import ConnectivityMonitor
from nova.core.errors import NovaError
from nova.core.health import HealthReport
from nova.core.kernel import Kernel
from nova.core.redaction import REDACTOR
from nova.core.storage import Storage
from nova.runtime.chat_runtime import ChatRuntime
from nova.ui.contracts import (
    REDUCE_MOTION_CHOICES,
    ActionResult,
    ChatListener,
    ChatMessageView,
    ConfigEntry,
    ConfigSection,
    ConfigurationView,
    ConversationSummary,
    Health,
    KernelStatus,
    ModuleInfo,
    NetworkState,
    NetworkStatus,
    Phase,
    PreferenceSource,
    PreferenceState,
    ProvidersView,
    SaveResult,
    ServiceStatus,
    StatusListener,
    StatusSnapshot,
    UiPreferences,
)

logger = logging.getLogger("nova.runtime")

WINDOW_STATE_KEY = "ui:window_geometry"
MAX_WINDOW_STATE_CHARS = 8_192
REDUCE_MOTION_KEY = "ui:reduce_motion"
TRAY_ICON_KEY = "ui:tray_icon"
# The configuration sections shown read-only in the Settings page, in this order.
CONFIG_SECTIONS = ("ui", "privacy", "history", "connectivity", "logging", "storage", "kernel")
SAVE_FAILED = "Could not save the setting ({reason}). The previous value stays in effect."
CHAT_UNAVAILABLE = "Chat is not available."
INVALID_VALUE = "That is not a valid value for this setting; nothing was changed."


def _text(value: str) -> str:
    return REDACTOR.redact(value)


def _valid_preferences(preferences: object) -> bool:
    return (
        isinstance(preferences, UiPreferences)
        and preferences.reduce_motion in REDUCE_MOTION_CHOICES
        and type(preferences.tray_icon) is bool
    )


def _valid_saved(name: str, value: object) -> bool:
    if name == "reduce_motion":
        return isinstance(value, str) and value in REDUCE_MOTION_CHOICES
    return isinstance(value, bool)


def _with(
    state: PreferenceState, name: str, value: object, source: PreferenceSource
) -> PreferenceState:
    if name == "reduce_motion":
        prefs = replace(state.preferences, reduce_motion=value)  # type: ignore[arg-type]
        return replace(state, preferences=prefs, reduce_motion_source=source)
    prefs = replace(state.preferences, tray_icon=bool(value))
    return replace(state, preferences=prefs, tray_icon_source=source)


def _display(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return _text(str(value))


def _entries(section: BaseModel) -> tuple[ConfigEntry, ...]:
    entries: list[ConfigEntry] = []
    for key, value in section:
        if key == "targets" and isinstance(value, tuple):
            count = len(value)  # pyright: ignore[reportUnknownArgumentType]
            text = (
                "none (no network checks, zero network traffic)"
                if count == 0
                else f"{count} configured (hosts are not shown)"
            )
        else:
            text = _display(value)
        entries.append(ConfigEntry(key, text))
    return tuple(entries)


def _module_entries(settings: NovaSettings) -> tuple[ConfigEntry, ...]:
    """Module names and on/off only: module options are never shown."""
    if not settings.modules:
        return (ConfigEntry("(none)", "no module settings"),)
    entries: list[ConfigEntry] = []
    for name, module in settings.modules.items():
        state = {True: "on", False: "off", None: "module default"}[module.enabled]
        if module.options:
            state += f"; {len(module.options)} option(s), not shown"
        entries.append(ConfigEntry(_text(name), state))
    return tuple(entries)


class CoreUiBackend:
    def __init__(
        self,
        *,
        health: HealthReport,
        kernel: Kernel,
        connectivity: ConnectivityMonitor,
        settings: NovaSettings,
        storage: Storage,
        data_folder: Path,
        app_name: str,
        version: str,
        phase: Callable[[], Phase],
        clock: Callable[[], float] = time.monotonic,
        config_file: Path | None = None,
        config_sources: tuple[str, ...] = (),
        config_problems: tuple[str, ...] = (),
        chat: ChatRuntime | None = None,
    ) -> None:
        self._health = health
        self._kernel = kernel
        self._connectivity = connectivity
        self._settings = settings
        self._storage = storage
        self._data_folder = str(data_folder)
        self._app_name = app_name
        self._version = version
        self._phase = phase
        self._clock = clock
        self._started_at = clock()
        self._lock = threading.Lock()
        self._sequence = 0
        self._latest: StatusSnapshot | None = None
        self._listeners: list[StatusListener] = []
        self._config_file = config_file
        self._config_sources = config_sources
        self._config_problems = config_problems
        self._preferences = self._load_preferences()
        self._chat = chat

    # ------------------------------------------------------------------ snapshots

    def build(self) -> StatusSnapshot:
        """A snapshot of the current state. Call on the kernel thread."""
        services = tuple(
            ServiceStatus(s.name, Health(s.state.value), _text(s.reason))
            for s in self._health.services.values()
        )
        overall = Health(self._health.overall.value) if services else Health.UNKNOWN
        diag = self._kernel.diagnostics()
        kernel = KernelStatus(
            running=diag.running,
            modules=tuple(ModuleInfo(m.name, m.state.value, _text(m.reason)) for m in diag.modules),
            events_published=diag.bus.published,
            events_dropped=diag.bus.dropped,
            active_tasks=diag.supervisor.active_tasks,
            busy_threads=diag.supervisor.busy_threads,
            max_workers=diag.supervisor.max_workers,
            max_loop_lag_ms=diag.supervisor.max_loop_lag_ms,
            warnings=tuple(_text(w) for w in diag.warnings),
        )
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
        return StatusSnapshot(
            sequence=sequence,
            phase=self._phase(),
            overall=overall,
            services=services,
            kernel=kernel,
            network=self._network(),
            local_only=self._settings.privacy.local_only,
            app_name=self._app_name,
            version=self._version,
            data_folder=_text(self._data_folder),
            uptime_s=max(self._clock() - self._started_at, 0.0),
        )

    def _network(self) -> NetworkStatus:
        targets = len(self._settings.connectivity.targets)
        detail = _text(self._connectivity.describe())
        if not self._connectivity.active:
            return NetworkStatus(NetworkState.NOT_CHECKED, detail, targets)
        return NetworkStatus(NetworkState(self._connectivity.state.value), detail, targets)

    def refresh(self) -> StatusSnapshot:
        """Build a snapshot, keep it as the latest and tell every listener."""
        snapshot = self.build()
        with self._lock:
            self._latest = snapshot
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(snapshot)
            except Exception:
                logger.exception("A status listener failed")
        return snapshot

    # ------------------------------------------------------------------ Backend protocol

    def preferences(self) -> UiPreferences:
        with self._lock:
            return self._preferences.preferences

    def preference_state(self) -> PreferenceState:
        with self._lock:
            return self._preferences

    def save_preferences(self, preferences: UiPreferences) -> SaveResult:
        """Validate, then save only what changed under ``ui:`` keys. A storage failure
        leaves the previous values in effect; the result explains it."""
        if not _valid_preferences(preferences):
            logger.warning("A UI preference change was refused: invalid value")
            return SaveResult(False, INVALID_VALUE, self.preference_state())
        with self._lock:
            current = self._preferences
            changes: list[tuple[str, str, object]] = []
            if preferences.reduce_motion != current.preferences.reduce_motion:
                changes.append(("reduce_motion", REDUCE_MOTION_KEY, preferences.reduce_motion))
            if preferences.tray_icon != current.preferences.tray_icon:
                changes.append(("tray_icon", TRAY_ICON_KEY, preferences.tray_icon))
            if not changes:
                return SaveResult(True, "No change.", current)
            state = current
            for name, key, value in changes:
                try:
                    self._storage.set_setting(key, value)
                except NovaError as exc:
                    logger.warning("UI preference %s not saved: %s", name, exc)
                    self._preferences = state
                    return SaveResult(False, SAVE_FAILED.format(reason=_text(str(exc))), state)
                state = _with(state, name, value, "saved")
                logger.info("UI preference saved: %s = %s", name, value)
            self._preferences = state
            return SaveResult(True, "Saved.", state)

    def reset_preferences(self) -> SaveResult:
        with self._lock:
            try:
                for key in (REDUCE_MOTION_KEY, TRAY_ICON_KEY):
                    self._storage.delete_setting(key)
            except NovaError as exc:
                logger.warning("UI preferences not reset: %s", exc)
                self._preferences = self._load_preferences()
                return SaveResult(
                    False,
                    f"Could not reset the settings ({_text(str(exc))}).",
                    self._preferences,
                )
            self._preferences = self._load_preferences()
            logger.info("UI preferences reset to the configuration")
            return SaveResult(True, "Settings reset.", self._preferences)

    def _load_preferences(self) -> PreferenceState:
        """Saved choice > config.toml / environment > built-in default. A saved value
        that cannot be read or is not valid is ignored (and said so), never fatal."""
        config = self._settings.ui
        given = config.model_fields_set
        state = PreferenceState(
            UiPreferences(config.reduce_motion, config.tray_icon),
            "config" if "reduce_motion" in given else "default",
            "config" if "tray_icon" in given else "default",
        )
        problems: list[str] = []
        for name, key in (("reduce_motion", REDUCE_MOTION_KEY), ("tray_icon", TRAY_ICON_KEY)):
            try:
                saved = self._storage.get_setting(key)
            except NovaError as exc:
                logger.warning("Saved UI preference %s could not be read: %s", name, exc)
                problems.append(f"The saved '{name}' choice could not be read; using the config.")
                continue
            if saved is None:
                continue
            if _valid_saved(name, saved):
                state = _with(state, name, saved, "saved")
            else:
                logger.warning("Saved UI preference %s is not valid and is ignored", name)
                problems.append(f"The saved '{name}' choice was not valid and is ignored.")
        return replace(state, problems=tuple(problems))

    def configuration(self) -> ConfigurationView:
        sections = [
            ConfigSection(name, _entries(getattr(self._settings, name))) for name in CONFIG_SECTIONS
        ]
        sections.append(ConfigSection("modules", _module_entries(self._settings)))
        path = self._config_file
        return ConfigurationView(
            config_file=_text(str(path)) if path is not None else "",
            config_file_present=path is not None and path.is_file(),
            sources=tuple(_text(source) for source in self._config_sources),
            problems=tuple(_text(problem) for problem in self._config_problems),
            sections=tuple(sections),
        )

    def latest_status(self) -> StatusSnapshot | None:
        with self._lock:
            return self._latest

    def watch_status(self, listener: StatusListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def load_window_state(self) -> str | None:
        try:
            value = self._storage.get_setting(WINDOW_STATE_KEY)
        except NovaError as exc:
            logger.warning("Could not read the window state: %s", exc)
            return None
        return value if isinstance(value, str) and len(value) <= MAX_WINDOW_STATE_CHARS else None

    def save_window_state(self, state: str) -> None:
        if len(state) > MAX_WINDOW_STATE_CHARS:
            logger.warning("Window state not saved: too large (%d characters)", len(state))
            return
        try:
            self._storage.set_setting(WINDOW_STATE_KEY, state)
        except NovaError as exc:
            logger.warning("Could not save the window state: %s", exc)

    def request_quit(self) -> None:
        self._kernel.request_shutdown("quit from the window")

    # ------------------------------------------------------------------ chat and providers

    def conversations(self) -> tuple[ConversationSummary, ...]:
        return self._chat.conversations() if self._chat else ()

    def conversation_messages(self, conversation_id: int) -> tuple[ChatMessageView, ...]:
        return self._chat.conversation_messages(conversation_id) if self._chat else ()

    def send_message(self, conversation_id: int | None, text: str) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE, conversation_id)
        return self._chat.send_message(conversation_id, text)

    def retry_reply(self, conversation_id: int) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE, conversation_id)
        return self._chat.retry_reply(conversation_id)

    def stop_reply(self, conversation_id: int) -> None:
        if self._chat is not None:
            self._chat.stop_reply(conversation_id)

    def is_replying(self, conversation_id: int) -> bool:
        return self._chat.is_replying(conversation_id) if self._chat else False

    def delete_conversation(self, conversation_id: int) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.delete_conversation(conversation_id)

    def delete_all_conversations(self) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.delete_all_conversations()

    def watch_chat(self, listener: ChatListener) -> Callable[[], None]:
        if self._chat is None:
            return lambda: None
        return self._chat.watch_chat(listener)

    def providers(self) -> ProvidersView:
        if self._chat is None:
            return ProvidersView(
                (), self._settings.privacy.local_only, False, CHAT_UNAVAILABLE, "default"
            )
        return self._chat.providers()

    def set_provider_order(self, provider_ids: tuple[str, ...]) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.set_provider_order(provider_ids)

    def set_provider_model(self, provider_id: str, model: str) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.set_provider_model(provider_id, model)

    def save_provider_key(self, provider_id: str, key: str) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.save_provider_key(provider_id, key)

    def remove_provider_key(self, provider_id: str) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.remove_provider_key(provider_id)

    def check_provider(self, provider_id: str) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.check_provider(provider_id)

    def reset_providers(self) -> ActionResult:
        if self._chat is None:
            return ActionResult(False, CHAT_UNAVAILABLE)
        return self._chat.reset_providers()
