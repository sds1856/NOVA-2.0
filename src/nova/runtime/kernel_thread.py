"""Run the kernel on its own thread and asyncio loop, so the GUI thread is never blocked.

The GUI (Qt) owns the main thread. :class:`KernelThread` starts the kernel on a daemon
thread named ``nova-kernel``, calls ``on_tick`` on that thread about once a second (the
backend builds a status snapshot there, where the kernel's state lives), and stops the
kernel with the bounded shutdown of ADR-0004. Every public method is thread-safe.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable

from nova.core.kernel import Kernel, ShutdownSummary
from nova.runtime.loop import run_event_loop
from nova.ui.contracts import Phase

logger = logging.getLogger("nova.runtime")

JOIN_POLL_S = 0.05


class KernelThread:
    def __init__(
        self,
        kernel: Kernel,
        *,
        on_tick: Callable[[], object] | None = None,
        tick_interval_s: float = 1.0,
    ) -> None:
        self._kernel = kernel
        self.on_tick = on_tick
        self._interval = tick_interval_s
        self._phase = Phase.STARTING
        self._loop: asyncio.AbstractEventLoop | None = None
        self._summary: ShutdownSummary | None = None
        self._started = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="nova-kernel", daemon=True)

    # ------------------------------------------------------------------ state

    @property
    def phase(self) -> Phase:
        if self._phase is Phase.RUNNING and self._kernel.shutdown_requested:
            return Phase.STOPPING
        return self._phase

    @property
    def summary(self) -> ShutdownSummary | None:
        return self._summary

    @property
    def done(self) -> bool:
        return self._done.is_set()

    # ------------------------------------------------------------------ control

    def start(self, wait_s: float = 0.0) -> bool:
        """Start the thread; wait up to ``wait_s`` for the kernel. True once it is running."""
        self._thread.start()
        return self._started.wait(wait_s) and self._phase is Phase.RUNNING

    def call_soon(self, callback: Callable[[], object]) -> bool:
        """Run ``callback`` on the kernel thread's loop. Thread-safe. False when the
        kernel is not running (the callback is not run)."""
        loop = self._loop
        if loop is None or loop.is_closed() or self.phase is not Phase.RUNNING:
            return False
        try:
            loop.call_soon_threadsafe(callback)
        except RuntimeError:  # the loop closed in the meantime
            return False
        return True

    def request_stop(self, reason: str) -> None:
        """Ask the kernel to shut down. Thread-safe, no logging (callable from signals)."""
        self._kernel.request_shutdown(reason)

    def join(
        self, timeout_s: float, interrupted: Callable[[], bool] = lambda: False
    ) -> ShutdownSummary | None:
        """Wait for the kernel thread to finish; None if it did not within ``timeout_s``.

        Waits in short steps, so a signal handler on the calling (main) thread can run and
        ``interrupted()`` can end the wait early.
        """
        end = time.monotonic() + timeout_s
        while not self._done.wait(JOIN_POLL_S):
            if interrupted() or time.monotonic() >= end:
                return None
        return self._summary

    # ------------------------------------------------------------------ kernel thread

    def _run(self) -> None:
        try:
            self._summary = run_event_loop(self._serve)
            self._phase = Phase.STOPPED
        except BaseException:
            logger.exception("The kernel thread failed")
            self._phase = Phase.FAILED
        finally:
            self._started.set()
            self._tick_once()  # final snapshot: STOPPED or FAILED
            self._done.set()

    async def _serve(self) -> ShutdownSummary:
        self._loop = asyncio.get_running_loop()
        try:
            await self._kernel.start()
        except BaseException:
            await self._kernel.stop("start-up error")
            raise
        self._phase = Phase.RUNNING
        self._started.set()
        self._tick()
        return await self._kernel.run_until_shutdown()

    def _tick(self) -> None:
        self._tick_once()
        loop = self._loop
        if loop is not None and not loop.is_closed() and self._phase is Phase.RUNNING:
            loop.call_later(self._interval, self._tick)

    def _tick_once(self) -> None:
        if self.on_tick is None:
            return
        try:
            self.on_tick()
        except Exception:
            logger.exception("Status update failed")
