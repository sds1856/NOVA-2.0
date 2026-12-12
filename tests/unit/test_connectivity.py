from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator

import pytest

from nova.core.config import ConnectivitySettings
from nova.core.connectivity import (
    ConnectivityMonitor,
    ConnectivityState,
    Target,
    parse_target,
    tcp_probe,
)
from tests.conftest import NetworkGuard


class FakeProbe:
    def __init__(self, *results: bool | Exception) -> None:
        self.results = list(results)
        self.calls: list[Target] = []

    async def __call__(self, target: Target, timeout: float) -> bool:
        self.calls.append(target)
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
async def local_server() -> AsyncIterator[int]:
    async def handle(_r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    yield port
    server.close()
    await server.wait_closed()


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestParseTarget:
    @pytest.mark.parametrize(
        ("text", "host", "port"),
        [
            ("example.invalid", "example.invalid", 443),
            (" example.invalid:8443 ", "example.invalid", 8443),
            ("10.0.0.1", "10.0.0.1", 443),
            ("[::1]:80", "::1", 80),
            ("[::1]", "::1", 443),
        ],
    )
    def test_valid(self, text: str, host: str, port: int) -> None:
        assert parse_target(text) == Target(host, port)

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "https://x.invalid",
            "x.invalid/path",
            "u@x.invalid",
            "x:0",
            "x:65536",
            "x:",
            "::1",
            "[::1",
            "[::1]x",
            "a b",
            ":443",
        ],
    )
    def test_invalid(self, text: str) -> None:
        with pytest.raises(ValueError, match="connectivity target"):
            parse_target(text)

    def test_str(self) -> None:
        assert str(Target("example.invalid")) == "example.invalid:443"
        assert str(Target("::1", 80)) == "[::1]:80"


class TestNoTargetsMeansNoTraffic:
    async def test_default_is_unknown_and_opens_no_sockets(
        self, network_guard: NetworkGuard, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[object] = []
        monkeypatch.setattr(
            asyncio,
            "open_connection",
            lambda *a, **k: opened.append(a),  # pyright: ignore
        )
        monitor = ConnectivityMonitor.from_settings(ConnectivitySettings())
        assert not monitor.active
        assert await monitor.check_now() is ConnectivityState.UNKNOWN
        monitor.start()
        assert not monitor.running  # no background task at all
        await monitor.stop()
        assert opened == []
        assert network_guard.blocked == []
        assert "no targets configured" in monitor.describe()

    async def test_disabled_with_targets_makes_no_calls(self) -> None:
        probe = FakeProbe(True)
        monitor = ConnectivityMonitor([Target("example.invalid")], enabled=False, probe=probe)
        assert await monitor.check_now() is ConnectivityState.UNKNOWN
        assert probe.calls == []
        assert "disabled" in monitor.describe()


class TestRealTcpProbe:
    async def test_online_against_local_server(self, local_server: int) -> None:
        assert await tcp_probe(Target("127.0.0.1", local_server), 2.0)
        monitor = ConnectivityMonitor([Target("127.0.0.1", local_server)])
        assert await monitor.check_now() is ConnectivityState.ONLINE
        assert "ONLINE" in monitor.describe()

    async def test_offline_against_closed_port(self) -> None:
        port = closed_port()
        assert not await tcp_probe(Target("127.0.0.1", port), 2.0)
        monitor = ConnectivityMonitor([Target("127.0.0.1", port)])
        assert await monitor.check_now() is ConnectivityState.OFFLINE

    async def test_timeout_is_offline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def hang(*_a: object, **_k: object) -> None:
            await asyncio.sleep(10)

        monkeypatch.setattr(asyncio, "open_connection", hang)
        assert not await tcp_probe(Target("127.0.0.1", 9), 0.05)


class TestStateMachine:
    async def test_any_reachable_target_means_online(self) -> None:
        probe = FakeProbe(False, True)
        monitor = ConnectivityMonitor([Target("a.invalid"), Target("b.invalid")], probe=probe)
        assert await monitor.check_now() is ConnectivityState.ONLINE
        assert [t.host for t in probe.calls] == ["a.invalid", "b.invalid"]

    async def test_probe_exception_is_offline_not_a_crash(self) -> None:
        monitor = ConnectivityMonitor([Target("a.invalid")], probe=FakeProbe(RuntimeError("weird")))
        assert await monitor.check_now() is ConnectivityState.OFFLINE

    async def test_listeners_and_failing_listener(self) -> None:
        probe = FakeProbe(True, False, False, True)
        monitor = ConnectivityMonitor([Target("a.invalid")], probe=probe)
        seen: list[ConnectivityState] = []

        def broken(_s: ConnectivityState) -> None:
            raise RuntimeError("listener bug")

        monitor.subscribe(broken)
        unsubscribe = monitor.subscribe(seen.append)
        for _ in range(4):
            await monitor.check_now()
        assert seen == [
            ConnectivityState.ONLINE,
            ConnectivityState.OFFLINE,
            ConnectivityState.ONLINE,
        ]  # only changes are reported
        unsubscribe()
        unsubscribe()  # idempotent
        monitor.report_network_failure()
        assert len(seen) == 3

    async def test_backoff_sequence(self) -> None:
        monitor = ConnectivityMonitor(
            [Target("a.invalid")],
            interval_s=30,
            backoff_initial_s=5,
            backoff_max_s=60,
            probe=FakeProbe(False),
        )
        delays: list[float] = []
        for _ in range(6):
            await monitor.check_now()
            delays.append(monitor.next_delay())
        assert delays == [5, 10, 20, 40, 60, 60]
        monitor.report_network_success()
        assert monitor.state is ConnectivityState.ONLINE
        assert monitor.next_delay() == 30

    async def test_passive_signals(self) -> None:
        monitor = ConnectivityMonitor()
        monitor.report_network_failure()
        assert monitor.state is ConnectivityState.OFFLINE
        monitor.report_network_success()
        assert monitor.state is ConnectivityState.ONLINE


class TestBackgroundLoop:
    async def test_runs_rechecks_on_request_and_stops_cleanly(self) -> None:
        probe = FakeProbe(False, True)
        monitor = ConnectivityMonitor(
            [Target("a.invalid")], backoff_initial_s=3600, backoff_max_s=3600, probe=probe
        )
        changes: list[ConnectivityState] = []
        monitor.subscribe(changes.append)
        monitor.start()
        monitor.start()  # second start is a no-op
        assert monitor.running
        for _ in range(100):
            if changes:
                break
            await asyncio.sleep(0.01)
        assert changes == [ConnectivityState.OFFLINE]
        monitor.request_check()  # e.g. user pressed "retry": no 1-hour wait
        for _ in range(100):
            if len(changes) > 1:
                break
            await asyncio.sleep(0.01)
        assert changes == [ConnectivityState.OFFLINE, ConnectivityState.ONLINE]
        await monitor.stop()
        assert not monitor.running
        await monitor.stop()  # idempotent
        assert all(t.get_name() != "nova-connectivity" or t.done() for t in asyncio.all_tasks())


def test_settings_targets_are_parsed() -> None:
    settings = ConnectivitySettings(targets=("example.invalid:8443",), enabled=True)
    monitor = ConnectivityMonitor.from_settings(settings)
    assert monitor.targets == (Target("example.invalid", 8443),)
    assert monitor.active
