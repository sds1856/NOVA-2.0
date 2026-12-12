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
from pathlib import Path

from nova.core.config import NovaSettings
from nova.core.connectivity import ConnectivityMonitor
from nova.core.errors import NovaError
from nova.core.health import HealthReport
from nova.core.kernel import Kernel
from nova.core.redaction import REDACTOR
from nova.core.storage import Storage
from nova.ui.contracts import (
    Health,
    KernelStatus,
    ModuleInfo,
    NetworkState,
    NetworkStatus,
    Phase,
    ServiceStatus,
    StatusListener,
    StatusSnapshot,
    UiPreferences,
)

logger = logging.getLogger("nova.runtime")

WINDOW_STATE_KEY = "ui:window_geometry"
MAX_WINDOW_STATE_CHARS = 8_192


def _text(value: str) -> str:
    return REDACTOR.redact(value)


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
        return UiPreferences()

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
