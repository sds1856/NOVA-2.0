"""A bounded asyncio loop runner, shared by ``nova --run`` and the GUI's kernel thread."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from typing import Any

LOOP_CLOSE_TIMEOUT_S = 1.0

logger = logging.getLogger("nova.runtime")


def run_event_loop[T](main: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Like ``asyncio.run()``, but closing never waits forever.

    ``asyncio.run()`` waits without limit for leftover tasks after cancelling them, so one
    task that ignores cancellation would hang NOVA at exit. Here leftovers get
    ``LOOP_CLOSE_TIMEOUT_S`` and are then abandoned (and logged).
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(main())
    finally:
        try:
            _cancel_leftovers(loop)
        finally:
            loop.close()


def _cancel_leftovers(loop: asyncio.AbstractEventLoop) -> None:
    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        loop.run_until_complete(asyncio.wait(pending, timeout=LOOP_CLOSE_TIMEOUT_S))
    for task in pending:
        if not task.done():
            logger.warning("Task %s ignored cancellation; abandoned at exit", task.get_name())
    with contextlib.suppress(Exception):
        loop.run_until_complete(asyncio.wait_for(loop.shutdown_asyncgens(), LOOP_CLOSE_TIMEOUT_S))
