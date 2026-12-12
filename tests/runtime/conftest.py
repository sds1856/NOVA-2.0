"""Fixtures for the Qt-free runtime: real core services and a real kernel."""

from __future__ import annotations

import io
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from nova import app
from nova.core.module import Module
from nova.runtime.kernel_thread import KernelThread
from nova.runtime.ui_backend import CoreUiBackend
from tests.fakes import memory_store_factory


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    svc = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )
    yield svc
    svc.close()


def make_backend(
    services: app.CoreServices, modules: Sequence[type[Module]] = (), interval: float = 0.05
) -> tuple[CoreUiBackend, KernelThread]:
    kernel = app.create_kernel(services, modules)
    host = KernelThread(kernel, tick_interval_s=interval)
    backend = CoreUiBackend(
        health=services.health,
        kernel=kernel,
        connectivity=services.connectivity,
        settings=services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=app.APP_NAME,
        version="test",
        phase=lambda: host.phase,
    )
    host.on_tick = backend.refresh
    return backend, host
