"""Internet connectivity monitoring (privacy-first; see ADR-0003).

* No targets configured (the default): state ``UNKNOWN`` and **zero network traffic**.
  NOVA never probes public servers on its own.
* Targets configured: a plain TCP connect (no data sent) to ``host:port``.
  Online: re-check every ``interval``. Offline: exponential backoff up to a maximum.
* Passive signals: other code (the AI router, from M5) can report real network
  failures/successes, so the state changes without waiting for the next probe.
* Nothing here can crash the app: probe and listener errors are caught and logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nova.core.config import ConnectivitySettings

logger = logging.getLogger("nova.core.connectivity")

DEFAULT_PORT = 443


@dataclass(frozen=True, slots=True)
class Target:
    host: str
    port: int = DEFAULT_PORT

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


def parse_target(text: str) -> Target:
    """Parse ``host``, ``host:port`` or ``[ipv6]:port``. URLs are rejected on purpose."""
    raw = text.strip()
    if not raw:
        raise ValueError("connectivity target must not be empty")
    if "://" in raw or "/" in raw or "@" in raw:
        raise ValueError(f"connectivity target must be 'host' or 'host:port', not a URL: {raw!r}")
    host, port_text = raw, ""
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            raise ValueError(f"invalid IPv6 connectivity target: {raw!r}")
        host, rest = raw[1:end], raw[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError(f"invalid connectivity target: {raw!r}")
            port_text = rest[1:]
    elif raw.count(":") == 1:
        host, port_text = raw.split(":")
    elif raw.count(":") > 1:
        raise ValueError(f"IPv6 connectivity targets must use [brackets]: {raw!r}")
    if not host or any(c.isspace() for c in host):
        raise ValueError(f"invalid connectivity target host: {raw!r}")
    has_port = raw.endswith(":") or bool(port_text)
    port = DEFAULT_PORT
    if has_port:
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"invalid connectivity target port: {raw!r}")
        port = int(port_text)
    return Target(host, port)


class ConnectivityState(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


Probe = Callable[[Target, float], Awaitable[bool]]
Listener = Callable[[ConnectivityState], None]


async def tcp_probe(target: Target, timeout: float) -> bool:
    """True if a TCP connection to the target opens within ``timeout``. Sends no data."""
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(target.host, target.port), timeout
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


class ConnectivityMonitor:
    def __init__(
        self,
        targets: Sequence[Target] = (),
        *,
        enabled: bool = True,
        interval_s: float = 30.0,
        timeout_s: float = 3.0,
        backoff_initial_s: float = 5.0,
        backoff_max_s: float = 60.0,
        probe: Probe = tcp_probe,
    ) -> None:
        self._targets = tuple(targets)
        self._enabled = enabled
        self._interval = interval_s
        self._timeout = timeout_s
        self._backoff_initial = backoff_initial_s
        self._backoff_max = max(backoff_max_s, backoff_initial_s)
        self._probe = probe
        self._state = ConnectivityState.UNKNOWN
        self._offline_streak = 0
        self._listeners: list[Listener] = []
        self._task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None

    @classmethod
    def from_settings(
        cls, settings: ConnectivitySettings, probe: Probe = tcp_probe
    ) -> ConnectivityMonitor:
        return cls(
            [parse_target(t) for t in settings.targets],
            enabled=settings.enabled,
            interval_s=settings.check_interval_s,
            timeout_s=settings.timeout_s,
            backoff_initial_s=settings.offline_backoff_initial_s,
            backoff_max_s=settings.offline_backoff_max_s,
            probe=probe,
        )

    # ---------------------------------------------------------------- state

    @property
    def state(self) -> ConnectivityState:
        return self._state

    @property
    def targets(self) -> tuple[Target, ...]:
        return self._targets

    @property
    def active(self) -> bool:
        """True only if checks are enabled AND at least one target is configured."""
        return self._enabled and bool(self._targets)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def describe(self) -> str:
        if not self._enabled:
            return "connectivity checks disabled in settings; no network checks"
        if not self._targets:
            return "no targets configured; no network checks (by design)"
        return f"{self._state.value} (targets: {', '.join(str(t) for t in self._targets)})"

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)

        return unsubscribe

    def _set_state(self, new: ConnectivityState) -> None:
        if new is self._state:
            return
        old, self._state = self._state, new
        logger.info("Connectivity %s -> %s", old.value, new.value)
        for listener in list(self._listeners):
            try:
                listener(new)
            except Exception:
                logger.exception("A connectivity listener failed; ignoring")

    # ---------------------------------------------------------------- checks

    async def check_now(self) -> ConnectivityState:
        """Probe the targets once. Without targets: returns UNKNOWN and touches no network."""
        if not self.active:
            return self._state
        for target in self._targets:
            try:
                ok = await self._probe(target, self._timeout)
            except Exception:
                logger.debug("Connectivity probe of %s raised; treating as failure", target)
                ok = False
            if ok:
                self._offline_streak = 0
                self._set_state(ConnectivityState.ONLINE)
                return self._state
        self._offline_streak += 1
        self._set_state(ConnectivityState.OFFLINE)
        return self._state

    def report_network_failure(self) -> None:
        """Passive signal: a real request failed because of the network."""
        self._offline_streak = max(self._offline_streak, 1)
        self._set_state(ConnectivityState.OFFLINE)
        self.request_check()

    def report_network_success(self) -> None:
        """Passive signal: a real request reached the internet."""
        self._offline_streak = 0
        self._set_state(ConnectivityState.ONLINE)

    def next_delay(self) -> float:
        if self._state is ConnectivityState.OFFLINE and self._offline_streak > 0:
            exponent = min(self._offline_streak - 1, 30)
            return float(min(self._backoff_initial * (2**exponent), self._backoff_max))
        return self._interval

    # ---------------------------------------------------------------- background loop

    def start(self) -> None:
        """Start periodic checks on the running event loop. No-op without targets."""
        if not self.active or self.running:
            return
        self._wake = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(
            self._run(self._wake), name="nova-connectivity"
        )

    def request_check(self) -> None:
        """Ask the background loop to check immediately (e.g. the user pressed retry)."""
        if self._wake is not None:
            self._wake.set()

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _run(self, wake: asyncio.Event) -> None:
        while True:
            try:
                await self.check_now()
            except Exception:  # pragma: no cover - check_now already guards probes
                logger.exception("Connectivity check failed unexpectedly")
            wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), self.next_delay())
