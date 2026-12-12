"""In-process publish/subscribe event bus (see ADR-0004).

* Topics are dotted lowercase names (``chat.message.received``). Subscriptions match one
  exact topic, a prefix (``chat.*``) or everything (``*``).
* Each subscription has its own bounded queue and consumer task, so a slow subscriber
  never delays the publisher or any other subscriber.
* Overflow policy: when a subscriber's queue is full the NEW event is dropped *for that
  subscriber only*. Every drop is counted (``stats()``). A WARNING is logged when a burst
  of drops starts and an INFO line with the burst's total when the queue is back to half
  full. Drops are never published as events (that could cause a feedback loop).
* Handlers run with a timeout. After ``failure_limit`` consecutive failures a subscription
  is removed and that is logged.
* The namespaces ``kernel``, ``module``, ``connectivity`` and ``health`` are reserved:
  only the kernel may publish there.
* Payloads are plain mappings; secret objects are refused anywhere inside them. Payloads
  are never logged (only topic, source and event id).
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
import re
import traceback
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from nova.core.errors import EventBusError
from nova.core.guards import find_secret_objects
from nova.core.tasks import TaskSupervisor

logger = logging.getLogger("nova.core.events")

KERNEL_SOURCE = "kernel"
RESERVED_NAMESPACES = frozenset({"kernel", "module", "connectivity", "health"})
TOPIC_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
MAX_TOPIC_LENGTH = 128

Handler = Callable[["Event"], Awaitable[None] | None]


def validate_topic(topic: str) -> str:
    if len(topic) > MAX_TOPIC_LENGTH or not TOPIC_PATTERN.fullmatch(topic):
        raise EventBusError(
            f"Invalid event topic {topic[:MAX_TOPIC_LENGTH]!r}",
            detail="use dotted lowercase names like 'chat.message.received'",
        )
    return topic


def validate_pattern(pattern: str) -> str:
    if pattern == "*":
        return pattern
    if pattern.endswith(".*"):
        validate_topic(pattern[:-2])
        return pattern
    return validate_topic(pattern)


def pattern_matches(pattern: str, topic: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return topic.startswith(pattern[:-1])
    return topic == pattern


@dataclass(frozen=True, slots=True)
class Event:
    topic: str
    payload: Mapping[str, Any]
    source: str
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __repr__(self) -> str:  # never shows the payload
        return (
            f"Event(topic={self.topic!r}, source={self.source!r}, id={self.event_id}, "
            f"payload=<{len(self.payload)} keys>)"
        )


@dataclass(frozen=True, slots=True)
class SubscriptionStats:
    subscription_id: int
    owner: str
    pattern: str
    active: bool
    delivered: int
    dropped: int
    handler_errors: int
    queue_depth: int
    high_water_mark: int
    queue_size: int


@dataclass(frozen=True, slots=True)
class BusStats:
    published: int
    delivered: int
    dropped: int
    handler_errors: int
    subscriptions: tuple[SubscriptionStats, ...]


@dataclass(eq=False)
class _Subscription:
    sub_id: int
    owner: str
    pattern: str
    handler: Handler
    queue: asyncio.Queue[Event]
    active: bool = True
    delivered: int = 0
    dropped: int = 0
    handler_errors: int = 0
    consecutive_failures: int = 0
    high_water_mark: int = 0
    burst_dropped: int = 0
    task: asyncio.Task[None] | None = None

    def label(self) -> str:
        return f"{self.owner} ({self.pattern}, #{self.sub_id})"


@dataclass(frozen=True, slots=True)
class Subscription:
    """Handle returned by :meth:`EventBus.subscribe`."""

    subscription_id: int
    owner: str
    pattern: str


def _where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown"
    last = frames[-1]
    return f"{Path(last.filename).name}:{last.lineno}"


class EventBus:
    def __init__(
        self,
        supervisor: TaskSupervisor,
        *,
        queue_size: int = 1000,
        handler_timeout_s: float = 5.0,
        failure_limit: int = 5,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be at least 1")
        self._supervisor = supervisor
        self._queue_size = queue_size
        self._handler_timeout = handler_timeout_s
        self._failure_limit = failure_limit
        self._subs: list[_Subscription] = []
        self._ids = itertools.count(1)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False
        self._published = 0
        self._removed: list[_Subscription] = []

    # ------------------------------------------------------------------ subscribe

    def subscribe(self, pattern: str, handler: Handler, *, owner: str) -> Subscription:
        """Subscribe ``handler`` to a topic, a ``prefix.*`` or ``*`` (needs a running loop)."""
        if self._closed:
            raise EventBusError("Cannot subscribe: the event bus is closed")
        validate_pattern(pattern)
        self._loop = asyncio.get_running_loop()
        sub = _Subscription(
            next(self._ids), owner, pattern, handler, asyncio.Queue(self._queue_size)
        )
        sub.task = self._supervisor.spawn(
            self._consume(sub), owner=owner, name=f"events.sub{sub.sub_id}"
        )
        self._subs.append(sub)
        return Subscription(sub.sub_id, owner, pattern)

    async def unsubscribe(self, subscription: Subscription, timeout: float = 1.0) -> None:
        subs = [s for s in self._subs if s.sub_id == subscription.subscription_id]
        await self._remove(subs, timeout)

    async def unsubscribe_owner(self, owner: str, timeout: float = 1.0) -> int:
        """Remove every subscription of ``owner``. Returns how many were removed."""
        subs = [s for s in self._subs if s.owner == owner]
        await self._remove(subs, timeout)
        return len(subs)

    async def _remove(self, subs: list[_Subscription], timeout: float) -> None:
        tasks: list[asyncio.Task[None]] = []
        for sub in subs:
            self._deactivate(sub)
            if sub.task is not None and not sub.task.done():
                sub.task.cancel()
                tasks.append(sub.task)
        if tasks:
            # A handler that ignores cancellation is reported by the supervisor later.
            await asyncio.wait(tasks, timeout=max(timeout, 0.01))

    def _deactivate(self, sub: _Subscription) -> None:
        sub.active = False
        if sub in self._subs:
            self._subs.remove(sub)
            self._removed.append(sub)
        while True:  # discard queued events so drain() never waits for them
            try:
                sub.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            sub.queue.task_done()

    # ------------------------------------------------------------------ publish

    def publish(self, topic: str, payload: Mapping[str, Any] | None = None, *, source: str) -> int:
        """Queue an event for every matching subscriber. Never blocks.

        Must be called on the event loop's thread (see :meth:`publish_threadsafe`).
        Returns the number of subscribers the event was queued for.
        """
        validate_topic(topic)
        namespace = topic.split(".", 1)[0]
        if namespace in RESERVED_NAMESPACES and source != KERNEL_SOURCE:
            raise EventBusError(
                f"'{source}' cannot publish '{topic}'",
                detail=f"the '{namespace}' namespace is reserved for the kernel",
            )
        data = self._check_payload(payload)
        if self._closed:
            logger.debug("Event %s from %s ignored: the bus is closed", topic, source)
            return 0
        event = Event(topic, data, source)
        self._published += 1
        queued = 0
        for sub in list(self._subs):
            if not sub.active or not pattern_matches(sub.pattern, topic):
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                self._record_drop(sub, event)
            else:
                queued += 1
                sub.high_water_mark = max(sub.high_water_mark, sub.queue.qsize())
        return queued

    def publish_threadsafe(
        self, topic: str, payload: Mapping[str, Any] | None = None, *, source: str
    ) -> None:
        """Publish from another thread. Problems are logged (there is no caller to raise to)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            raise EventBusError("Cannot publish from a thread: the event bus is not running")

        def deliver() -> None:
            try:
                self.publish(topic, payload, source=source)
            except EventBusError as exc:
                logger.error("Event from another thread rejected: %s", exc)

        loop.call_soon_threadsafe(deliver)

    @staticmethod
    def _check_payload(payload: Mapping[str, Any] | None) -> Mapping[str, Any]:
        if payload is None:
            return MappingProxyType({})
        if not isinstance(payload, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise EventBusError("Event payload must be a mapping (dict)")
        if not all(isinstance(k, str) for k in payload):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise EventBusError("Event payload keys must be strings")
        found = find_secret_objects(payload)
        if found:
            raise EventBusError(
                "Secrets cannot be sent in events",
                detail=f"secret object at {', '.join(found)}",
            )
        return MappingProxyType(dict(payload))

    def _record_drop(self, sub: _Subscription, event: Event) -> None:
        sub.dropped += 1
        if sub.burst_dropped == 0:
            logger.warning(
                "Event subscriber %s is full (%d queued); dropping new events for it "
                "(first dropped: %s)",
                sub.label(),
                sub.queue.qsize(),
                event.topic,
            )
        sub.burst_dropped += 1

    # ------------------------------------------------------------------ consume

    async def _consume(self, sub: _Subscription) -> None:
        while sub.active:
            event = await sub.queue.get()
            try:
                if sub.active:
                    await self._deliver(sub, event)
            finally:
                sub.queue.task_done()
            if sub.burst_dropped and sub.queue.qsize() <= self._queue_size // 2:
                logger.info(
                    "Event subscriber %s recovered; %d events were dropped for it",
                    sub.label(),
                    sub.burst_dropped,
                )
                sub.burst_dropped = 0

    async def _deliver(self, sub: _Subscription, event: Event) -> None:
        try:
            async with asyncio.timeout(self._handler_timeout):
                result = sub.handler(event)
                if inspect.isawaitable(result):
                    await result
        except TimeoutError:
            problem = f"timed out after {self._handler_timeout:g}s"
        except Exception as exc:
            problem = f"{type(exc).__name__} at {_where(exc)}"
            logger.debug("Handler traceback for %s", sub.label(), exc_info=exc)
        else:
            sub.delivered += 1
            sub.consecutive_failures = 0
            return
        sub.handler_errors += 1
        sub.consecutive_failures += 1
        logger.error(
            "Event handler of %s failed for %s (event %s): %s",
            sub.label(),
            event.topic,
            event.event_id,
            problem,
        )
        if sub.consecutive_failures >= self._failure_limit:
            logger.error(
                "Event subscriber %s removed after %d consecutive failures",
                sub.label(),
                sub.consecutive_failures,
            )
            self._deactivate(sub)

    # ------------------------------------------------------------------ lifecycle

    async def drain(self, timeout: float) -> bool:
        """Wait until every queued event has been handled. False if the timeout expired."""
        try:
            async with asyncio.timeout(max(timeout, 0.0)):
                for sub in list(self._subs):
                    await sub.queue.join()
        except TimeoutError:
            return False
        return True

    async def close(self, timeout: float = 1.0) -> None:
        """Stop accepting events and remove every subscription."""
        self._closed = True
        await self._remove(list(self._subs), timeout)

    @property
    def closed(self) -> bool:
        return self._closed

    # ------------------------------------------------------------------ stats

    def stats(self) -> BusStats:
        subs = tuple(
            SubscriptionStats(
                s.sub_id,
                s.owner,
                s.pattern,
                s.active,
                s.delivered,
                s.dropped,
                s.handler_errors,
                s.queue.qsize(),
                s.high_water_mark,
                self._queue_size,
            )
            for s in self._subs + self._removed
        )
        return BusStats(
            self._published,
            sum(s.delivered for s in subs),
            sum(s.dropped for s in subs),
            sum(s.handler_errors for s in subs),
            subs,
        )
