"""UI preferences through the real backend and NOVA storage (``ui:`` keys), and the
read-only configuration view. No Qt."""

from __future__ import annotations

import dataclasses
import io
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from nova import app
from nova.core.config import ConnectivitySettings, ModuleConfig, NovaSettings, UiSettings
from nova.core.errors import StorageError
from nova.core.redaction import REDACTOR
from nova.runtime.ui_backend import REDUCE_MOTION_KEY, TRAY_ICON_KEY, CoreUiBackend
from nova.ui.contracts import ConfigurationView, Phase, UiPreferences
from tests.fakes import memory_store_factory


def backend_for(
    services: app.CoreServices, settings: NovaSettings | None = None, **extra: Any
) -> CoreUiBackend:
    kernel = app.create_kernel(services, ())
    return CoreUiBackend(
        health=services.health,
        kernel=kernel,
        connectivity=services.connectivity,
        settings=settings if settings is not None else services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=app.APP_NAME,
        version="test",
        phase=lambda: Phase.RUNNING,
        **extra,
    )


def restart() -> app.CoreServices:
    return app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )


# --------------------------------------------------------------------- load


def test_defaults_when_nothing_is_configured_or_saved(services: app.CoreServices) -> None:
    state = backend_for(services).preference_state()
    assert state.preferences == UiPreferences("system", True)
    assert (state.reduce_motion_source, state.tray_icon_source) == ("default", "default")
    assert state.problems == ()


def test_config_values_are_used_and_marked_as_config(services: app.CoreServices) -> None:
    settings = NovaSettings(ui=UiSettings(reduce_motion="on"))
    state = backend_for(services, settings).preference_state()
    assert state.preferences == UiPreferences("on", True)
    assert (state.reduce_motion_source, state.tray_icon_source) == ("config", "default")


def test_a_saved_choice_takes_precedence_over_the_config(services: app.CoreServices) -> None:
    services.storage.set_setting(REDUCE_MOTION_KEY, "off")
    services.storage.set_setting(TRAY_ICON_KEY, False)
    settings = NovaSettings(ui=UiSettings(reduce_motion="on", tray_icon=True))
    state = backend_for(services, settings).preference_state()
    assert state.preferences == UiPreferences("off", False)
    assert (state.reduce_motion_source, state.tray_icon_source) == ("saved", "saved")


def test_an_invalid_saved_value_is_ignored_and_reported(
    services: app.CoreServices, caplog: pytest.LogCaptureFixture
) -> None:
    services.storage.set_setting(REDUCE_MOTION_KEY, "sideways")
    services.storage.set_setting(TRAY_ICON_KEY, "yes")  # a string, not a bool
    with caplog.at_level(logging.WARNING, logger="nova"):
        state = backend_for(services).preference_state()
    assert state.preferences == UiPreferences("system", True)
    assert (state.reduce_motion_source, state.tray_icon_source) == ("default", "default")
    assert len(state.problems) == 2
    assert all("not valid and is ignored" in p for p in state.problems)
    assert "sideways" not in caplog.text


def test_an_unreadable_database_falls_back_to_the_config(services: app.CoreServices) -> None:
    services.storage.close()
    state = backend_for(services, NovaSettings(ui=UiSettings(tray_icon=False))).preference_state()
    assert state.preferences == UiPreferences("system", False)
    assert state.tray_icon_source == "config"
    assert any("could not be read" in p for p in state.problems)


# --------------------------------------------------------------------- change and persist


def test_a_change_is_saved_under_ui_keys(services: app.CoreServices) -> None:
    backend = backend_for(services)
    result = backend.save_preferences(UiPreferences("on", False))
    assert result.ok
    assert result.message == "Saved."
    assert result.state.preferences == UiPreferences("on", False)
    assert (result.state.reduce_motion_source, result.state.tray_icon_source) == ("saved", "saved")
    assert backend.preferences() == UiPreferences("on", False)
    assert services.storage.get_setting("ui:reduce_motion") == "on"
    assert services.storage.get_setting("ui:tray_icon") is False


def test_only_the_changed_preference_is_written(services: app.CoreServices) -> None:
    backend = backend_for(services)
    result = backend.save_preferences(UiPreferences("off", True))
    assert result.state.tray_icon_source == "default"
    assert services.storage.get_setting(TRAY_ICON_KEY) is None
    again = backend.save_preferences(UiPreferences("off", True))
    assert again.ok
    assert again.message == "No change."


def test_preferences_survive_a_restart(nova_home: Path) -> None:
    first = restart()
    try:
        assert backend_for(first).save_preferences(UiPreferences("off", False)).ok
    finally:
        first.close()
    second = restart()
    try:
        state = backend_for(second).preference_state()
        assert state.preferences == UiPreferences("off", False)
        assert (state.reduce_motion_source, state.tray_icon_source) == ("saved", "saved")
    finally:
        second.close()


@pytest.mark.parametrize("choice", ["system", "on", "off"])
def test_every_reduce_motion_choice_round_trips(nova_home: Path, choice: str) -> None:
    first = restart()
    try:
        prefs = UiPreferences(cast(Any, "on" if choice != "on" else "off"), True)
        backend = backend_for(first)
        backend.save_preferences(prefs)
        assert backend.save_preferences(UiPreferences(cast(Any, choice), True)).ok
    finally:
        first.close()
    second = restart()
    try:
        assert backend_for(second).preferences().reduce_motion == choice
    finally:
        second.close()


def test_reset_returns_to_the_config(services: app.CoreServices) -> None:
    settings = NovaSettings(ui=UiSettings(reduce_motion="on"))
    backend = backend_for(services, settings)
    backend.save_preferences(UiPreferences("off", False))
    result = backend.reset_preferences()
    assert result.ok
    assert result.message == "Settings reset."
    assert result.state.preferences == UiPreferences("on", True)
    assert (result.state.reduce_motion_source, result.state.tray_icon_source) == (
        "config",
        "default",
    )
    assert services.storage.get_setting(REDUCE_MOTION_KEY) is None
    assert services.storage.get_setting(TRAY_ICON_KEY) is None


# --------------------------------------------------------------------- validation and failure


@pytest.mark.parametrize(
    "bad",
    [
        UiPreferences(cast(Any, "sometimes"), True),
        UiPreferences(cast(Any, ""), True),
        UiPreferences(cast(Any, None), True),
        UiPreferences("on", cast(Any, "true")),
        UiPreferences("on", cast(Any, 1)),
        cast(Any, {"reduce_motion": "on", "tray_icon": True}),
        cast(Any, None),
    ],
)
def test_invalid_values_are_refused_and_nothing_is_written(
    services: app.CoreServices, bad: UiPreferences
) -> None:
    backend = backend_for(services)
    result = backend.save_preferences(bad)
    assert not result.ok
    assert "not a valid value" in result.message
    assert backend.preferences() == UiPreferences("system", True)
    assert services.storage.get_setting(REDUCE_MOTION_KEY) is None
    assert services.storage.get_setting(TRAY_ICON_KEY) is None


def test_a_storage_failure_keeps_the_previous_value(
    services: app.CoreServices, caplog: pytest.LogCaptureFixture
) -> None:
    backend = backend_for(services)
    assert backend.save_preferences(UiPreferences("on", True)).ok
    services.storage.close()
    with caplog.at_level(logging.WARNING, logger="nova"):
        result = backend.save_preferences(UiPreferences("off", False))
    assert not result.ok
    assert result.message.startswith("Could not save the setting")
    assert "previous value stays in effect" in result.message
    assert result.state.preferences == UiPreferences("on", True)
    assert backend.preferences() == UiPreferences("on", True)
    assert "not saved" in caplog.text


def test_a_storage_failure_during_reset_is_reported(services: app.CoreServices) -> None:
    backend = backend_for(services)
    backend.save_preferences(UiPreferences("off", True))
    services.storage.close()
    result = backend.reset_preferences()
    assert not result.ok
    assert result.message.startswith("Could not reset the settings")


def test_storage_errors_never_carry_secrets_into_the_result(
    services: app.CoreServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-test-prefs-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")

    def failing(key: str, value: object) -> None:
        raise StorageError(f"write failed near {secret}")

    backend = backend_for(services)
    monkeypatch.setattr(services.storage, "set_setting", failing)
    result = backend.save_preferences(UiPreferences("on", True))
    assert not result.ok
    assert secret not in result.message
    assert secret not in repr(result)


# --------------------------------------------------------------------- read-only configuration


def all_config_text(view: ConfigurationView) -> str:
    parts = [view.config_file, *view.sources, *view.problems]
    for section in view.sections:
        parts.append(section.name)
        for entry in section.entries:
            parts += [entry.key, entry.value]
    return "\n".join(parts)


def test_configuration_lists_the_core_sections(services: app.CoreServices) -> None:
    view = backend_for(services, config_file=services.paths.config_file).configuration()
    names = [s.name for s in view.sections]
    assert names == [
        "ui",
        "privacy",
        "history",
        "connectivity",
        "logging",
        "storage",
        "kernel",
        "modules",
    ]
    ui = {e.key: e.value for e in view.sections[0].entries}
    assert ui == {"reduce_motion": "system", "tray_icon": "true"}
    assert view.config_file == str(services.paths.config_file)
    assert view.config_file_present is False


def test_configuration_is_a_frozen_copy(services: app.CoreServices) -> None:
    backend = backend_for(services)
    view = backend.configuration()
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.config_file = "elsewhere"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        view.sections[0].entries[0].value = "on"  # type: ignore[misc]
    assert isinstance(view.sections, tuple)
    assert backend.configuration() == view
    assert services.config.settings.ui.reduce_motion == "system"


def test_hosts_and_module_options_are_never_shown(services: app.CoreServices) -> None:
    settings = NovaSettings(
        connectivity=ConnectivitySettings(targets=("private-host.example.invalid:8443",)),
        modules={"weather": ModuleConfig(enabled=True, options={"city": "Hidden Town"})},
    )
    text = all_config_text(backend_for(services, settings).configuration())
    assert "private-host" not in text
    assert "1 configured (hosts are not shown)" in text
    assert "Hidden Town" not in text
    assert "1 option(s), not shown" in text
    assert "weather" in text


def test_secret_values_never_reach_the_configuration_view(services: app.CoreServices) -> None:
    secret = "sk-test-config-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    view = backend_for(
        services,
        config_file=Path(f"C:/{secret}/config.toml"),
        config_sources=(f"file {secret}",),
        config_problems=(f"bad value {secret}",),
    ).configuration()
    assert secret not in all_config_text(view)
    assert secret not in repr(view)
