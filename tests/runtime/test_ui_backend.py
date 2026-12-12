"""Snapshots come from the real backend state; nothing secret or hard-coded reaches the UI."""

from __future__ import annotations

import dataclasses
import threading

import pytest

from nova import app
from nova.core.errors import StorageError
from nova.core.guards import find_secret_objects
from nova.core.health import ServiceState
from nova.core.redaction import REDACTOR
from nova.ui.contracts import Health, NetworkState, Phase, StatusSnapshot
from tests.fixtures.modules import Recorder
from tests.runtime.conftest import make_backend


def test_snapshot_mirrors_the_health_report(services: app.CoreServices) -> None:
    backend, _ = make_backend(services)
    snapshot = backend.refresh()
    assert [s.name for s in snapshot.services] == list(services.health.services)
    assert snapshot.overall.value == services.health.overall.value
    services.health.set("storage", ServiceState.FAILED, "disk gone")
    changed = backend.refresh()
    storage = next(s for s in changed.services if s.name == "storage")
    assert storage.health is Health.FAILED
    assert storage.reason == "disk gone"
    assert changed.overall is Health.FAILED
    assert changed.sequence == snapshot.sequence + 1


def test_snapshot_reflects_the_running_kernel(services: app.CoreServices) -> None:
    backend, host = make_backend(services, [Recorder])
    assert backend.refresh().phase is Phase.STARTING
    assert host.start(wait_s=10)
    snapshot = backend.refresh()
    assert snapshot.phase is Phase.RUNNING
    assert snapshot.kernel is not None
    assert snapshot.kernel.running
    assert [(m.name, m.state) for m in snapshot.kernel.modules] == [("recorder", "RUNNING")]
    assert snapshot.kernel.modules_running == 1
    assert snapshot.kernel.max_workers == services.config.settings.kernel.worker_threads
    host.request_stop("test")
    assert host.join(10) is not None
    final = backend.latest_status()
    assert final is not None
    assert final.phase is Phase.STOPPED
    assert final.kernel is not None
    assert not final.kernel.running


def test_no_targets_means_no_network_checks(services: app.CoreServices) -> None:
    backend, _ = make_backend(services)
    network = backend.refresh().network
    assert network.state is NetworkState.NOT_CHECKED
    assert network.targets == 0
    assert "no network checks" in network.detail


def test_secret_values_never_reach_a_snapshot(services: app.CoreServices) -> None:
    secret = "sk-test-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    services.health.set("secrets", ServiceState.DEGRADED, f"bad key {secret}")
    backend, _ = make_backend(services)
    snapshot = backend.refresh()
    text = repr(snapshot)
    assert secret not in text
    assert find_secret_objects(dataclasses.asdict(snapshot)) == []


def test_listeners_get_every_snapshot_and_can_unsubscribe(services: app.CoreServices) -> None:
    backend, _ = make_backend(services)
    seen: list[StatusSnapshot] = []

    def broken(_: StatusSnapshot) -> None:
        raise RuntimeError("listener bug")

    backend.watch_status(broken)  # a failing listener does not stop the others
    unsubscribe = backend.watch_status(seen.append)
    first = backend.refresh()
    second = backend.refresh()
    unsubscribe()
    backend.refresh()
    assert seen == [first, second]
    assert backend.latest_status() is not None


def test_listeners_may_be_called_from_another_thread(services: app.CoreServices) -> None:
    backend, _ = make_backend(services)
    threads: list[str] = []
    backend.watch_status(lambda _: threads.append(threading.current_thread().name))
    worker = threading.Thread(target=backend.refresh, name="other")
    worker.start()
    worker.join(5)
    assert threads == ["other"]


def test_window_state_round_trip_and_limits(services: app.CoreServices) -> None:
    backend, _ = make_backend(services)
    assert backend.load_window_state() is None
    backend.save_window_state("AdnQywADAAAAAA==")
    assert backend.load_window_state() == "AdnQywADAAAAAA=="
    backend.save_window_state("x" * 100_000)  # refused, the old value is kept
    assert backend.load_window_state() == "AdnQywADAAAAAA=="
    services.storage.set_setting("ui:window_geometry", {"not": "text"})
    assert backend.load_window_state() is None


def test_window_state_errors_are_not_fatal(
    services: app.CoreServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, _ = make_backend(services)

    def fail(*args: object) -> None:
        raise StorageError("Database read failed", detail="test")

    monkeypatch.setattr(services.storage, "get_setting", fail)
    monkeypatch.setattr(services.storage, "set_setting", fail)
    assert backend.load_window_state() is None
    backend.save_window_state("abc")  # logged, not raised


def test_request_quit_asks_the_kernel_to_stop(services: app.CoreServices) -> None:
    backend, host = make_backend(services)
    assert host.start(wait_s=10)
    backend.request_quit()
    assert host.join(10) is not None
