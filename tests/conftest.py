"""Shared test fixtures.

* Every test gets its own temporary ``NOVA_HOME``, so tests never touch the real
  ``%LOCALAPPDATA%\\NOVA``.
* A network guard records any connection or DNS lookup that is not loopback and fails
  the test. NOVA must make no hidden network calls. Only tests marked ``live`` are
  exempt, and those run only with LIVE_AI_TESTS=1 (never in CI).
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from nova.core.redaction import REDACTOR

_LOCAL_NAMES = {"localhost", "localhost.localdomain", ""}


def _is_loopback_host(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if not isinstance(host, str):
        return False
    if host.lower() in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class NetworkGuard:
    def __init__(self) -> None:
        self.blocked: list[str] = []

    def check_address(self, family: int, address: Any) -> None:
        if family == getattr(socket, "AF_UNIX", object()):
            return
        host: object = address
        if isinstance(address, tuple):
            items: tuple[object, ...] = address  # pyright: ignore[reportUnknownVariableType]
            host = items[0] if items else None
        if not _is_loopback_host(host):
            self.blocked.append(f"connect {address!r}")
            raise OSError(f"network guard: blocked connection to {address!r}")

    def check_lookup(self, host: Any) -> None:
        if not _is_loopback_host(host):
            self.blocked.append(f"dns {host!r}")
            raise socket.gaierror(f"network guard: blocked DNS lookup of {host!r}")


LIVE_TESTS_ENV = "LIVE_AI_TESTS"  # not NOVA_*: those are cleared for every test


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Tests marked ``live`` call real AI services: they run only when the person running
    them sets LIVE_AI_TESTS=1 (never in CI) and has saved keys with ``nova --set-key``."""
    import os

    if os.environ.get(LIVE_TESTS_ENV) == "1":
        return
    skip = pytest.mark.skip(reason=f"live test: set {LIVE_TESTS_ENV}=1 to run it")
    for item in items:
        if item.get_closest_marker("live"):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def network_guard(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[NetworkGuard]:
    guard = NetworkGuard()
    if request.node.get_closest_marker("live"):  # opted in: real requests are the point
        yield guard
        return
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def connect(self: socket.socket, address: Any) -> None:
        guard.check_address(self.family, address)
        return real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        guard.check_address(self.family, address)
        return real_connect_ex(self, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        guard.check_lookup(host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield guard
    assert not guard.blocked, f"Unexpected network access: {guard.blocked}"


@pytest.fixture(autouse=True)
def nova_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "nova-home"
    monkeypatch.setenv("NOVA_HOME", str(home))
    # Never let a developer's real environment change test results.
    import os

    for key in list(os.environ):
        if key.startswith("NOVA_") and key != "NOVA_HOME":
            monkeypatch.delenv(key)
    monkeypatch.delenv("PYTHON_KEYRING_BACKEND", raising=False)
    return home


@pytest.fixture(autouse=True)
def _clean_global_state() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """Reset process-wide state that NOVA's startup changes (redactor, logging, hooks)."""
    import sys
    import threading

    from nova.core import logs

    REDACTOR.clear()
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook
    yield
    REDACTOR.clear()
    logs.shutdown_logging()
    logs._content_logging_enabled = False  # pyright: ignore[reportPrivateUsage]
    sys.excepthook, threading.excepthook = old_hook, old_thread_hook


@pytest.fixture(autouse=True)
def _release_fixture_modules() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """Deliberately stuck test modules always get released, so no test leaves work behind."""
    from tests.fixtures.modules import RELEASE

    RELEASE.clear()
    yield
    RELEASE.set()


@pytest.fixture
def allow_test_reveal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in: let test code call reveal_for_request(). Denied by default, as in NOVA."""
    from nova.core import secret_store

    monkeypatch.setattr(
        secret_store,
        "REVEAL_APPROVED_PREFIXES",
        (*secret_store.REVEAL_APPROVED_PREFIXES, "tests."),
    )
