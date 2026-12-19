"""Worker network layers (ADR-0011): what NOVA does, and does not, guarantee.

- **L1 design** is in ``processes.py``: pinned binaries, a fixed command line without
  download options, no inherited proxy settings, no input or output pipes.
- **L2, Python audit hook** (:func:`install_network_guard`): for NOVA's own *Python*
  workers only. Installed first thing in the worker, it refuses every non-loopback
  ``connect``, ``sendto``, ``sendmsg``, ``bind`` and every name lookup. It cannot be
  removed once installed, but native code and C extensions bypass it, and it **does not
  apply to llama-server at all**. It is never installed in NOVA's main process.
- **L3, connection monitor** (:class:`ConnectionMonitor`): every
  :data:`MONITOR_INTERVAL_S` seconds, while at least one worker runs, it lists each
  worker's sockets (and its children's). Any socket with a non-loopback local or remote
  address kills the worker at once, writes an audit entry and fails the worker; a second
  one in the same session blocks it until the user allows it. **This is detection, not
  prevention**: see :data:`STANDARD_LIMITS`.
- **L4, Windows Firewall rules**: optional "Hardened" mode, created by ``elevation.py``
  after consent in NOVA and one UAC prompt. :func:`check_firewall` verifies them at each
  start; if any is missing or the firewall is off, NOVA says so and falls back to
  Standard.
- **L5, AppContainer**: research only (``docs/research/appcontainer-spike.md``). Nothing
  here claims it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import sys
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import psutil

from nova.core.audit import AuditLog
from nova.core.errors import NovaError
from nova.platform.processes import (
    ProcessSupervisor,
    WorkerError,
    WorkerState,
    WorkerStatus,
    run_powershell,
)

logger = logging.getLogger(__name__)

MONITOR_INTERVAL_S = 2.0
FIREWALL_GROUP = "NOVA 2.0 workers"
FIREWALL_RULE_PREFIX = "NOVA 2.0 worker block: "


class NetworkMode(StrEnum):
    STANDARD = "standard"
    HARDENED = "hardened"


# The exact claims each mode makes (ADR-0011 section 2a). L1-L3 never claim zero network.
STANDARD_CLAIM = (
    "Workers are built and checked to make no network connections. NOVA watches for "
    "connections and stops any worker that makes one. This is detection, not a guarantee."
)
HARDENED_CLAIM = "Windows Firewall blocks these programs from the network."
STANDARD_LIMITS = (
    "Nothing at the operating-system level stops a worker program from connecting out.",
    "Sampling gap: NOVA looks every 2 seconds. A connection that opens, sends and closes "
    "between two looks, or a single UDP datagram, is not seen; data could leave in that "
    "time.",
    "DNS gap: name lookups made for a worker by the Windows DNS Client service are "
    "attributed to that service, not to the worker, and are not seen.",
)
HARDENED_LIMITS = (
    "Name lookups through the Windows DNS Client service are not blocked by per-program "
    "firewall rules; a compromised worker could leak small amounts of data through DNS.",
    "If the firewall is turned off or a rule is deleted, NOVA notices at its next start "
    "and falls back to Standard.",
)
COMMON_LIMITS = (
    "Malware running as your Windows user is out of scope: it does not need NOVA's "
    "workers to reach the network.",
)


# ---------------------------------------------------------------------------- L2


def _is_loopback_host(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False  # a name: resolving it may reach a DNS server
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback  # ::ffff:127.0.0.1 (dual-stack sockets)
    return address.is_loopback


def _address_allowed(address: object) -> bool:
    if isinstance(address, str | bytes):
        return True  # AF_UNIX path: local by definition
    if isinstance(address, tuple) and address:
        items: tuple[object, ...] = address  # pyright: ignore[reportUnknownVariableType]
        return _is_loopback_host(items[0])
    return False


_SOCKET_ADDRESS_EVENTS = frozenset(
    {"socket.connect", "socket.sendto", "socket.sendmsg", "socket.bind"}
)
_SOCKET_NAME_EVENTS = frozenset(
    {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}
)


def network_guard_hook(event: str, args: tuple[Any, ...]) -> None:
    """The L2 audit hook. Raises PermissionError for anything but loopback."""
    if event in _SOCKET_ADDRESS_EVENTS and len(args) > 1:
        if not _address_allowed(args[1]):
            raise PermissionError(f"NOVA worker network guard: {event} refused")
    elif event in _SOCKET_NAME_EVENTS and args:
        target: object = args[0]
        if event == "socket.getnameinfo":
            target = _first(target)
        if not _is_loopback_host(target):
            raise PermissionError(f"NOVA worker network guard: {event} refused")


def _first(value: object) -> object:
    if isinstance(value, tuple) and value:
        items: tuple[object, ...] = value  # pyright: ignore[reportUnknownVariableType]
        return items[0]
    return None


_installed = False


def install_network_guard() -> None:
    """Install the L2 hook in this process. For NOVA's Python **workers** only: it can
    never be removed, so it must never run in NOVA's main process."""
    global _installed
    if _installed:
        return
    sys.addaudithook(network_guard_hook)
    _installed = True


# ---------------------------------------------------------------------------- L3


@dataclass(frozen=True, slots=True)
class SocketInfo:
    pid: int
    kind: str  # "tcp" or "udp"
    local: tuple[str, int] | None
    remote: tuple[str, int] | None
    status: str


@dataclass(frozen=True, slots=True)
class Violation:
    worker: str
    socket: SocketInfo

    def describe(self) -> str:
        where = self.socket.remote or self.socket.local
        address = f"{where[0]}:{where[1]}" if where else "unknown address"
        return f"{self.socket.kind.upper()} {address} ({self.socket.status or 'open'})"


SocketLister = Callable[[int], list[SocketInfo]]


def _endpoint(addr: object) -> tuple[str, int] | None:
    if not addr:
        return None
    ip = getattr(addr, "ip", None)
    port = getattr(addr, "port", None)
    if isinstance(ip, str) and isinstance(port, int):
        return (ip, port)
    return None


def psutil_sockets(pid: int) -> list[SocketInfo]:
    """The inet sockets of a process and all its children. A process that has ended has
    none; one NOVA may not inspect raises ``psutil.AccessDenied``."""
    try:
        root = psutil.Process(pid)
        processes = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return []
    found: list[SocketInfo] = []
    for proc in processes:
        try:
            connections = proc.net_connections(kind="inet")
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        for conn in connections:
            kind = "udp" if conn.type == 2 else "tcp"  # SOCK_DGRAM
            found.append(
                SocketInfo(
                    proc.pid, kind, _endpoint(conn.laddr), _endpoint(conn.raddr), conn.status
                )
            )
    return found


def is_violation(sock: SocketInfo) -> bool:
    """Any non-loopback remote address, or a socket bound to a non-loopback local
    address (a listener reachable from the network, or a UDP endpoint). Windows' UDP
    table records no destination, so there a UDP socket is caught by its local address."""
    if sock.remote is not None and not _is_loopback_host(sock.remote[0]):
        return True
    if sock.local is None:
        return False
    host, port = sock.local
    if port == 0 and sock.remote is None:
        return False  # not bound yet
    return not _is_loopback_host(host)


class WorkerControl(Protocol):
    """The Process Supervisor, as far as the monitor needs it."""

    def running_pids(self) -> dict[str, int]: ...

    def kill(self, name: str, reason: str, *, block: bool) -> None: ...


class Spawner(Protocol):
    def spawn(
        self, coro: Coroutine[Any, Any, None], *, owner: str, name: str
    ) -> asyncio.Task[None]: ...


class ConnectionMonitor:
    """L3: detection and response. Runs only while a worker runs (:meth:`wake`)."""

    def __init__(
        self,
        workers: WorkerControl,
        spawner: Spawner,
        *,
        audit: AuditLog | None = None,
        interval_s: float = MONITOR_INTERVAL_S,
        lister: SocketLister = psutil_sockets,
    ) -> None:
        self._workers = workers
        self._spawner = spawner
        self._audit = audit
        self._interval = interval_s
        self._lister = lister
        self._task: asyncio.Task[None] | None = None
        self._offences: dict[str, int] = {}
        self.unchecked: dict[str, str] = {}  # worker -> why it could not be checked
        self.checks = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def wake(self) -> None:
        """Call when a worker starts: the monitor runs until no worker is left."""
        if not self.running:
            self._task = self._spawner.spawn(self._run(), owner="netguard", name="monitor")

    async def _run(self) -> None:
        while self._workers.running_pids():
            self.check_once()
            await asyncio.sleep(self._interval)

    def check_once(self) -> list[Violation]:
        """Look at every running worker once; kill the ones with an external socket."""
        self.checks += 1
        violations: list[Violation] = []
        for name, pid in self._workers.running_pids().items():
            try:
                sockets = self._lister(pid)
            except psutil.AccessDenied:
                self.unchecked[name] = "Windows did not allow NOVA to list its sockets"
                logger.error("Cannot check worker %s for network connections", name)
                continue
            self.unchecked.pop(name, None)
            bad = [s for s in sockets if is_violation(s)]
            if bad:
                violation = Violation(name, bad[0])
                violations.append(violation)
                self._respond(violation)
        return violations

    def _respond(self, violation: Violation) -> None:
        name = violation.worker
        count = self._offences.get(name, 0) + 1
        self._offences[name] = count
        block = count > 1
        reason = f"stopped: it opened a network connection ({violation.describe()})" + (
            "; blocked until you allow it" if block else ""
        )
        self._workers.kill(name, reason, block=block)
        logger.error("Worker %s %s", name, reason)
        if self._audit is not None:
            try:
                self._audit.record(
                    actor="system",
                    action="network.violation",
                    target=f"{name} {violation.describe()}",
                    decision="denied",
                    outcome="blocked" if block else "killed",
                )
            except NovaError as exc:
                logger.error("Audit entry for a network violation failed: %s", exc.message)


def monitor_workers(
    supervisor: ProcessSupervisor,
    spawner: Spawner,
    *,
    audit: AuditLog | None = None,
    interval_s: float = MONITOR_INTERVAL_S,
    lister: SocketLister = psutil_sockets,
) -> ConnectionMonitor:
    """The L3 monitor for this supervisor: it wakes whenever a worker starts running."""
    monitor = ConnectionMonitor(
        supervisor, spawner, audit=audit, interval_s=interval_s, lister=lister
    )

    def on_status(status: WorkerStatus) -> None:
        if status.state is WorkerState.RUNNING:
            monitor.wake()

    supervisor.add_listener(on_status)
    return monitor


# ---------------------------------------------------------------------------- L4 check


class FirewallError(NovaError):
    """The firewall state could not be read or changed."""


@dataclass(frozen=True, slots=True)
class FirewallRule:
    name: str
    program: str
    enabled: bool
    direction: str
    action: str

    @property
    def blocks_outbound(self) -> bool:
        return self.enabled and self.direction == "Outbound" and self.action == "Block"


@dataclass(frozen=True, slots=True)
class FirewallState:
    profiles: Mapping[str, bool]  # profile name -> firewall on
    rules: tuple[FirewallRule, ...]


@dataclass(frozen=True, slots=True)
class NetworkStatus:
    mode: NetworkMode
    claim: str
    limits: tuple[str, ...]
    problem: str = ""  # why Hardened was requested but is not in force

    def summary(self) -> str:
        text = f"{self.mode.value.capitalize()}: {self.claim}"
        return f"{text} ({self.problem})" if self.problem else text


def standard_status(problem: str = "") -> NetworkStatus:
    return NetworkStatus(
        NetworkMode.STANDARD, STANDARD_CLAIM, (*STANDARD_LIMITS, *COMMON_LIMITS), problem
    )


def hardened_status() -> NetworkStatus:
    return NetworkStatus(NetworkMode.HARDENED, HARDENED_CLAIM, (*HARDENED_LIMITS, *COMMON_LIMITS))


def parse_firewall_state(text: str) -> FirewallState:
    """Read the JSON printed by :data:`FIREWALL_QUERY` (locale-independent enum names)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FirewallError("The firewall state could not be read") from exc
    if not isinstance(data, dict):
        raise FirewallError("The firewall state could not be read")
    root: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    profiles: dict[str, bool] = {}
    for item in _as_list(root.get("profiles")):
        if isinstance(item, dict):
            entry: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
            profiles[str(entry.get("name", "?"))] = entry.get("enabled") is True
    rules: list[FirewallRule] = []
    for item in _as_list(root.get("rules")):
        if isinstance(item, dict):
            entry = item  # pyright: ignore[reportUnknownVariableType]
            rules.append(
                FirewallRule(
                    name=str(entry.get("name", "")),
                    program=str(entry.get("program", "")),
                    enabled=str(entry.get("enabled", "")) == "True",
                    direction=str(entry.get("direction", "")),
                    action=str(entry.get("action", "")),
                )
            )
    return FirewallState(profiles, tuple(rules))


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)  # pyright: ignore[reportUnknownArgumentType]
    return [value]  # ConvertTo-Json writes a single item without brackets


def evaluate_firewall(state: FirewallState, programs: Iterable[Path]) -> NetworkStatus:
    """Hardened only if every profile's firewall is on and every worker program has an
    enabled outbound block rule; otherwise Standard, saying what is missing."""
    off = sorted(name for name, enabled in state.profiles.items() if not enabled)
    if not state.profiles:
        return standard_status("the firewall state could not be read")
    if off:
        return standard_status(f"Windows Firewall is off for: {', '.join(off)}")
    blocked = {_norm(rule.program) for rule in state.rules if rule.blocks_outbound and rule.program}
    missing = [p.name for p in programs if _norm(str(p)) not in blocked]
    if missing:
        return standard_status(f"firewall rule missing or disabled for: {', '.join(missing)}")
    return hardened_status()


def _norm(path: str) -> str:
    return path.replace("/", "\\").rstrip("\\").casefold()


# PowerShell (no profile, non-interactive) prints the firewall profiles and NOVA's rules.
FIREWALL_QUERY = (
    "$ErrorActionPreference = 'Stop'; "
    "$p = @(Get-NetFirewallProfile | ForEach-Object { @{ name = [string]$_.Name; "
    "enabled = ([string]$_.Enabled -eq 'True') } }); "
    f"$r = @(Get-NetFirewallRule -Group '{FIREWALL_GROUP}' -ErrorAction SilentlyContinue | "
    "ForEach-Object { $a = $_ | Get-NetFirewallApplicationFilter; @{ name = $_.DisplayName; "
    "program = [string]$a.Program; enabled = [string]$_.Enabled; "
    "direction = [string]$_.Direction; action = [string]$_.Action } }); "
    "@{ profiles = $p; rules = $r } | ConvertTo-Json -Depth 4 -Compress"
)


def firewall_rule_script(programs: Mapping[str, Path]) -> str:
    """The script the elevated helper runs: replace NOVA's rules with one outbound
    block rule per worker program. Names and paths are validated, then quoted."""
    lines = [
        "$ErrorActionPreference = 'Stop'",
        f"Remove-NetFirewallRule -Group '{FIREWALL_GROUP}' -ErrorAction SilentlyContinue",
    ]
    for name, path in sorted(programs.items()):
        lines.append(
            "New-NetFirewallRule "
            f"-DisplayName {_ps_quote(FIREWALL_RULE_PREFIX + name)} "
            f"-Group '{FIREWALL_GROUP}' -Direction Outbound -Action Block "
            f"-Program {_ps_quote(_checked_program(path))} -Profile Any -Enabled True | Out-Null"
        )
    return "; ".join(lines)


def firewall_removal_script() -> str:
    """Remove NOVA's worker rules; nothing to remove is success, not an error.

    PowerShell exits with code 1 when its last command reported an error, even one
    silenced with ``-ErrorAction SilentlyContinue`` (seen in Windows CI when the rules
    were already gone), so the rules are looked up first and removed only if present.
    """
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"$rules = @(Get-NetFirewallRule -Group '{FIREWALL_GROUP}' -ErrorAction SilentlyContinue); "
        "if ($rules.Count -gt 0) { $rules | Remove-NetFirewallRule }; exit 0"
    )


def _checked_program(path: Path) -> str:
    text = str(path)
    if not path.is_absolute() or any(ord(ch) < 32 for ch in text) or len(text) > 400:
        raise FirewallError("A worker path cannot be used in a firewall rule")
    return text


# PowerShell treats the typographic single quotes as quote characters too.
_PS_QUOTES = frozenset("\u2018\u2019\u201a\u201b")


def _ps_quote(text: str) -> str:
    if any(ord(ch) < 32 or ch in _PS_QUOTES for ch in text):
        raise FirewallError("A firewall rule value contains a character it cannot hold")
    return "'" + text.replace("'", "''") + "'"


async def check_firewall(
    programs: Iterable[Path], *, query: Callable[[str], str] | None = None
) -> NetworkStatus:
    """Read the firewall (not elevated) and decide the mode for these worker programs."""
    if query is None:
        if sys.platform != "win32":
            return standard_status("firewall rules exist only on Windows")
        query = run_powershell
    try:
        text = await asyncio.to_thread(query, FIREWALL_QUERY)
        state = parse_firewall_state(text)
    except (WorkerError, FirewallError) as exc:
        return standard_status(f"the firewall state could not be read: {exc.message}")
    return evaluate_firewall(state, list(programs))


async def network_status(
    hardened_requested: bool,
    programs: Iterable[Path],
    *,
    query: Callable[[str], str] | None = None,
) -> NetworkStatus:
    """The mode in force at start: Standard unless Hardened was turned on *and* its rules
    are verified now (plan test N5)."""
    if not hardened_requested:
        return standard_status()
    return await check_firewall(programs, query=query)
