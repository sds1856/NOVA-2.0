"""Loopback ports for NOVA's local AI server (plan finding C1; security test S23).

Two small facts the local server needs, kept here so the AI layer imports no socket or
psutil code:

* :func:`free_loopback_port` asks Windows for a free port on ``127.0.0.1`` by binding to
  port 0 and closing at once. Nothing is sent, and nothing connects anywhere. Another
  program could take the port before ``llama-server`` binds it; that race is why
  :func:`listener_pids` exists.
* :func:`listener_pids` lists the processes listening on a TCP port at an address that
  127.0.0.1 traffic can reach (127.0.0.1 itself or an any-address). The local server is
  used only while that set is exactly its own process, so another local program sitting
  on the port is never sent a request or the per-session key.

A listener whose process cannot be identified (another user's process, or no rights to
read it) appears as ``None``, which never matches a worker's process id, so it fails the
check: an unknown listener is treated as an impostor, never trusted.
"""

from __future__ import annotations

import socket

import psutil

from nova.core.errors import NovaError

LOOPBACK = "127.0.0.1"
# Addresses whose listeners receive connections made to 127.0.0.1.
_REACHES_LOOPBACK = frozenset({"127.0.0.1", "0.0.0.0", "::", "::ffff:127.0.0.1", ""})  # noqa: S104


class LoopbackCheckError(NovaError):
    """The listening sockets could not be read, so the port's owner is unknown."""


def free_loopback_port() -> int:
    """A port that was free on 127.0.0.1 a moment ago (bind to port 0, then close)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((LOOPBACK, 0))
        port: int = probe.getsockname()[1]
    finally:
        probe.close()
    return port


def listener_pids(port: int) -> set[int | None]:
    """Processes listening on ``port`` where 127.0.0.1 traffic can reach them."""
    try:
        connections = psutil.net_connections(kind="tcp")
    except (psutil.AccessDenied, OSError) as exc:
        raise LoopbackCheckError(
            "NOVA could not read which program listens on the local AI port",
            detail=type(exc).__name__,
        ) from exc
    found: set[int | None] = set()
    for conn in connections:
        if conn.status != psutil.CONN_LISTEN or not conn.laddr:
            continue
        ip, listen_port = conn.laddr[0], conn.laddr[1]
        if listen_port == port and ip in _REACHES_LOOPBACK:
            found.add(conn.pid)
    return found
