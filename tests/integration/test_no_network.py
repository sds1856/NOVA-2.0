"""Proof that NOVA makes no network connections with the default configuration."""

from __future__ import annotations

import asyncio
import socket
from typing import Any

import pytest

from nova import app
from tests.conftest import NetworkGuard


@pytest.fixture
def connection_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []
    real_create = socket.create_connection

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> socket.socket:
        log.append(f"create_connection {address!r}")
        return real_create(address, *args, **kwargs)

    async def open_connection(*args: Any, **kwargs: Any) -> Any:
        log.append(f"open_connection {args!r}")
        raise OSError("blocked by test")

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    return log


def test_default_startup_and_diagnose_make_zero_connections(
    connection_log: list[str], network_guard: NetworkGuard, capsys: pytest.CaptureFixture[str]
) -> None:
    app.main([])
    app.main(["--diagnose"])
    out = capsys.readouterr().out
    assert "no network checks" in out
    assert connection_log == []
    assert network_guard.blocked == []
