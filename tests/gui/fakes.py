"""A scripted ``Backend`` for in-process UI tests (no kernel, no storage)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace

from nova.ui.contracts import (
    ConfigEntry,
    ConfigSection,
    ConfigurationView,
    PreferenceState,
    SaveResult,
    StatusListener,
    StatusSnapshot,
    UiPreferences,
)

FAKE_CONFIGURATION = ConfigurationView(
    config_file="C:/Users/test/AppData/Local/NOVA/config.toml",
    config_file_present=False,
    sources=("defaults",),
    problems=(),
    sections=(
        ConfigSection(
            "ui", (ConfigEntry("reduce_motion", "system"), ConfigEntry("tray_icon", "true"))
        ),
        ConfigSection("privacy", (ConfigEntry("local_only", "false"),)),
        ConfigSection(
            "connectivity",
            (ConfigEntry("targets", "none (no network checks, zero network traffic)"),),
        ),
    ),
)


class FakeBackend:
    def __init__(self, latest: StatusSnapshot | None = None) -> None:
        self._latest = latest
        self._listeners: list[StatusListener] = []
        self._lock = threading.Lock()
        self.window_state: str | None = None
        self.quit_requests = 0
        self.prefs = UiPreferences()
        self.saved = False  # True once a preference was saved (source "saved")
        self.fail_saves = False  # simulate a storage failure
        self.saves: list[UiPreferences] = []
        self.config_view = FAKE_CONFIGURATION

    def preferences(self) -> UiPreferences:
        return self.prefs

    def preference_state(self) -> PreferenceState:
        source = "saved" if self.saved else "default"
        return PreferenceState(self.prefs, source, source)

    def save_preferences(self, preferences: UiPreferences) -> SaveResult:
        if self.fail_saves:
            message = "Could not save the setting (Database write failed)."
            return SaveResult(False, message, self.preference_state())
        self.saves.append(preferences)
        self.prefs = replace(preferences)
        self.saved = True
        return SaveResult(True, "Saved.", self.preference_state())

    def reset_preferences(self) -> SaveResult:
        self.prefs = UiPreferences()
        self.saved = False
        return SaveResult(True, "Settings reset.", self.preference_state())

    def configuration(self) -> ConfigurationView:
        return self.config_view

    def latest_status(self) -> StatusSnapshot | None:
        return self._latest

    def watch_status(self, listener: StatusListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    @property
    def listener_count(self) -> int:
        with self._lock:
            return len(self._listeners)

    def publish(self, snapshot: StatusSnapshot) -> None:
        """Like the real backend: store, then notify (from whatever thread calls this)."""
        self._latest = snapshot
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener(snapshot)

    def publish_from_thread(self, snapshot: StatusSnapshot) -> None:
        thread = threading.Thread(target=self.publish, args=(snapshot,), name="fake-kernel")
        thread.start()
        thread.join(5)

    def load_window_state(self) -> str | None:
        return self.window_state

    def save_window_state(self, state: str) -> None:
        self.window_state = state

    def request_quit(self) -> None:
        self.quit_requests += 1
