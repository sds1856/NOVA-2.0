"""Proof that NOVA makes no network connections with the default configuration."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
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


def test_kernel_with_modules_makes_zero_connections(
    connection_log: list[str], network_guard: NetworkGuard, capsys: pytest.CaptureFixture[str]
) -> None:
    """The kernel, the event bus and module lifecycle (incl. the connectivity bridge with
    no targets) open no connections."""
    from tests.fixtures.modules import Recorder, make_module

    modules = [Recorder, make_module("plain", permissions=("network",))]
    assert app.run(diagnose=True, modules=modules) in (app.EXIT_OK, app.EXIT_DEGRADED)
    out = capsys.readouterr().out
    assert "[STOPPED ] recorder" in out
    assert connection_log == []
    assert network_guard.blocked == []


def test_secret_values_never_reach_events_logs_or_diagnostics(
    nova_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A module that tries to put a secret into an event payload or log is refused/masked."""
    from nova.core.module import ModuleContext
    from nova.core.redaction import REDACTOR
    from nova.core.secret_store import SecretValue
    from tests.fixtures.modules import make_module

    secret_text = "kernel-leak-check-secret-0123456789"
    REDACTOR.register(secret_text, "provider/demo")

    async def misbehave(ctx: ModuleContext) -> None:
        try:
            ctx.bus.publish("leaky.event", {"key": SecretValue("provider/demo", secret_text)})
        except Exception as exc:
            ctx.logger.warning("publish refused: %s", exc)
        ctx.logger.warning("about to fail with %s", secret_text)
        raise RuntimeError(f"failure mentioning {secret_text}")

    code = app.run(diagnose=True, modules=[make_module("leaky", setup=misbehave)])
    assert code == app.EXIT_DEGRADED
    captured = capsys.readouterr()
    log = (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")
    assert "Secrets cannot be sent in events" in log
    assert "[REDACTED:provider/demo]" in log
    assert "[REDACTED:provider/demo]" in captured.out  # module reason in diagnostics
    for text in (log, captured.out, captured.err):
        assert secret_text not in text
