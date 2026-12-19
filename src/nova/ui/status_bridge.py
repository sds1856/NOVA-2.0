"""Carries status snapshots and chat updates from the kernel thread to the UI thread.

The backend calls listeners on the kernel thread. ``StatusBridge`` lives on the UI
thread; emitting its Qt signal from another thread queues the call, so widgets are only
ever touched on the UI thread.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from nova.ui.contracts import Backend, ChatUpdate, StatusSnapshot


class StatusBridge(QObject):
    status = Signal(object)  # StatusSnapshot, delivered on the UI thread

    def __init__(self, backend: Backend) -> None:
        super().__init__()
        self._closed = False
        self._unsubscribe = backend.watch_status(self._post)

    def _post(self, snapshot: StatusSnapshot) -> None:  # any thread
        if not self._closed:
            self.status.emit(snapshot)

    def close(self) -> None:
        self._closed = True
        self._unsubscribe()


class ChatBridge(QObject):
    """Carries chat updates (replies arriving on the kernel thread) to the UI thread."""

    update = Signal(object)  # ChatUpdate, delivered on the UI thread

    def __init__(self, backend: Backend, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._closed = False
        self._unsubscribe = backend.watch_chat(self._post)

    def _post(self, update: ChatUpdate) -> None:  # any thread
        if not self._closed:
            self.update.emit(update)

    def close(self) -> None:
        self._closed = True
        self._unsubscribe()
