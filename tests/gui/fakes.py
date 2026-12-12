"""A scripted ``Backend`` for in-process UI tests (no kernel, no storage)."""

from __future__ import annotations

import threading
from collections.abc import Callable

from nova.ui.contracts import StatusListener, StatusSnapshot, UiPreferences


class FakeBackend:
    def __init__(self, latest: StatusSnapshot | None = None) -> None:
        self._latest = latest
        self._listeners: list[StatusListener] = []
        self._lock = threading.Lock()
        self.window_state: str | None = None
        self.quit_requests = 0
        self.prefs = UiPreferences()

    def preferences(self) -> UiPreferences:
        return self.prefs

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
