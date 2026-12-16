"""The status panel's content built from the REAL core services and kernel (M4.7):
every field is mapped from live state, and no secret reaches the panel."""

from __future__ import annotations

from nova import app
from nova.core.health import ServiceState
from nova.core.redaction import REDACTOR
from nova.ui.viewmodels.status_panel import CORE_SERVICES, NOT_REPORTED, Tone, status_panel_model
from tests.fixtures.modules import Recorder
from tests.runtime.conftest import make_backend
from tests.ui.test_status_panel_model import all_text, rows


def test_a_running_nova_fills_every_row(services: app.CoreServices) -> None:
    backend, host = make_backend(services, [Recorder])
    assert host.start(wait_s=10)
    try:
        model = status_panel_model(backend.refresh())
        for name, _ in CORE_SERVICES:  # all of them, reported by the real core and kernel
            row = model.row(f"service:{name}")
            assert row.value != NOT_REPORTED, name
            expected = services.health.services[name].state.value
            assert row.value == {"OK": "OK", "DEGRADED": "Degraded", "FAILED": "Failed"}[expected]
        assert model.row("kernel").value == "Running"
        assert model.row("modules").value == "1 of 1 running"
        assert model.row("events").value.endswith(" published")
        assert model.row("dropped").value == "0"
        assert model.row("network").value == "No network traffic"  # zero traffic by default
        local_only = services.config.settings.privacy.local_only
        privacy = "Local only" if local_only else "Cloud allowed by settings"
        assert model.row("privacy").value == privacy
        assert model.row("version").value == f"{app.APP_NAME} test"
        assert all(row.value for row in rows(model))
    finally:
        host.request_stop("test")
        assert host.join(10) is not None
    stopped = status_panel_model(backend.latest_status())
    assert stopped.row("phase").value == "Stopped"
    assert stopped.row("kernel").value == "Stopped"


def test_a_degraded_service_is_shown_with_its_reason(services: app.CoreServices) -> None:
    services.health.set("storage", ServiceState.DEGRADED, "database is read-only")
    backend, _ = make_backend(services)
    model = status_panel_model(backend.refresh())
    row = model.row("service:storage")
    assert (row.value, row.tone, row.detail) == ("Degraded", Tone.WARNING, "database is read-only")
    assert model.row("overall").value == "Degraded"


def test_secret_values_never_reach_the_panel(services: app.CoreServices) -> None:
    secret = "sk-test-panel-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    services.health.set("secrets", ServiceState.DEGRADED, f"key {secret} rejected")
    services.health.set("config", ServiceState.OK, f"token={secret}")
    backend, _ = make_backend(services)
    model = status_panel_model(backend.refresh())
    text = all_text(model)
    assert secret not in text
    assert "sk-test-panel" not in text
    assert secret not in repr(model)
    assert "rejected" in model.row("service:secrets").detail  # the reason is still shown
