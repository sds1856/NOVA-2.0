from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from nova.core.config import NovaSettings, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class TestDefaults:
    def test_no_file_no_env_gives_defaults(self, tmp_path: Path) -> None:
        loaded = load_config(tmp_path / "missing.toml", environ={})
        assert loaded.ok
        assert loaded.sources == ("defaults",)
        assert loaded.settings == NovaSettings()
        assert loaded.settings.connectivity.targets == ()
        assert loaded.settings.logging.log_message_content is False

    def test_example_file_matches_code_defaults(self) -> None:
        example = REPO_ROOT / "config" / "config.example.toml"
        with example.open("rb") as fh:
            data = tomllib.load(fh)
        assert NovaSettings.model_validate(data) == NovaSettings()
        assert data == NovaSettings().model_dump(mode="json")  # same keys, same values

    def test_settings_are_immutable(self) -> None:
        settings = NovaSettings()
        with pytest.raises(ValidationError):
            settings.logging.level = "DEBUG"  # type: ignore[misc]


class TestFileLayer:
    def test_overrides_from_file(self, tmp_path: Path) -> None:
        cfg = write(tmp_path / "config.toml", '[logging]\nlevel = "DEBUG"\nbackup_count = 2\n')
        loaded = load_config(cfg, environ={})
        assert loaded.ok
        assert loaded.settings.logging.level == "DEBUG"
        assert loaded.settings.logging.backup_count == 2
        assert loaded.settings.logging.max_file_mb == 1.0  # untouched default
        assert loaded.sources == ("defaults", str(cfg))

    def test_invalid_toml_falls_back_to_defaults(self, tmp_path: Path) -> None:
        cfg = write(tmp_path / "config.toml", "[logging\nlevel = ")
        loaded = load_config(cfg, environ={})
        assert not loaded.ok
        assert "not valid TOML" in loaded.errors[0]
        assert loaded.settings == NovaSettings()
        assert cfg.read_text(encoding="utf-8") == "[logging\nlevel = "  # file untouched

    def test_invalid_value_falls_back_and_never_echoes_value(self, tmp_path: Path) -> None:
        bad = '[logging]\nlevel = "sk-THIS-IS-NOT-A-LEVEL-123456"\n'
        cfg = write(tmp_path / "config.toml", bad)
        loaded = load_config(cfg, environ={})
        assert not loaded.ok
        assert "logging.level" in loaded.errors[0]
        assert "sk-THIS" not in loaded.errors[0]
        assert loaded.settings == NovaSettings()

    def test_out_of_range_value(self, tmp_path: Path) -> None:
        cfg = write(tmp_path / "config.toml", "[logging]\nbackup_count = 0\n")
        loaded = load_config(cfg, environ={})
        assert "logging.backup_count" in loaded.errors[0]

    def test_unknown_keys_warn_but_do_not_block(self, tmp_path: Path) -> None:
        cfg = write(
            tmp_path / "config.toml",
            '[logging]\nlevel = "ERROR"\nlevle = "x"\n[mystery]\na = 1\n',
        )
        loaded = load_config(cfg, environ={})
        assert loaded.ok
        assert loaded.settings.logging.level == "ERROR"
        assert any("logging.levle" in w for w in loaded.warnings)
        assert any("'mystery'" in w for w in loaded.warnings)

    def test_secret_in_config_is_ignored_with_warning_and_not_echoed(self, tmp_path: Path) -> None:
        text = '[logging]\napi_key = "gsk_abcdefghijklmnopqrstuvwx"\n'
        cfg = write(tmp_path / "config.toml", text)
        loaded = load_config(cfg, environ={})
        assert loaded.ok
        warning = next(w for w in loaded.warnings if "api_key" in w)
        assert "secrets must never be put in config" in warning
        assert "gsk_" not in " ".join(loaded.warnings)

    def test_folder_in_place_of_file_is_skipped(self, tmp_path: Path) -> None:
        directory = tmp_path / "config.toml"
        directory.mkdir()  # a folder where a file is expected: is_file() is False -> skipped
        loaded = load_config(directory, environ={})
        assert loaded.ok
        assert loaded.sources == ("defaults",)


class TestEnvLayer:
    def test_env_overrides_file(self, tmp_path: Path) -> None:
        cfg = write(tmp_path / "config.toml", '[logging]\nlevel = "ERROR"\n')
        loaded = load_config(cfg, environ={"NOVA_LOGGING__LEVEL": "DEBUG"})
        assert loaded.settings.logging.level == "DEBUG"
        assert loaded.sources[-1] == "environment (NOVA_*)"

    def test_env_types_and_json_lists(self) -> None:
        loaded = load_config(
            None,
            environ={
                "NOVA_STORAGE__BACKUPS_TO_KEEP": "7",
                "NOVA_CONNECTIVITY__ENABLED": "false",
                "NOVA_CONNECTIVITY__TARGETS": '["example.invalid", "10.0.0.1:8443"]',
            },
        )
        assert loaded.ok, loaded.errors
        assert loaded.settings.storage.backups_to_keep == 7
        assert loaded.settings.connectivity.enabled is False
        assert loaded.settings.connectivity.targets == ("example.invalid", "10.0.0.1:8443")

    def test_invalid_env_is_ignored_but_file_kept(self, tmp_path: Path) -> None:
        cfg = write(tmp_path / "config.toml", '[logging]\nlevel = "ERROR"\n')
        loaded = load_config(cfg, environ={"NOVA_LOGGING__BACKUP_COUNT": "lots"})
        assert not loaded.ok
        assert "environment" in loaded.errors[0]
        assert loaded.settings.logging.level == "ERROR"

    def test_nova_home_and_other_vars_are_not_settings(self) -> None:
        loaded = load_config(None, environ={"NOVA_HOME": "/x", "PATH": "/bin"})
        assert loaded.ok
        assert loaded.warnings == ()
        assert loaded.sources == ("defaults",)

    def test_unknown_env_setting_warns(self) -> None:
        loaded = load_config(None, environ={"NOVA_LOGGING__NOPE": "1"})
        assert loaded.ok
        assert any("logging.nope" in w for w in loaded.warnings)

    def test_conflicting_env_shapes_do_not_crash(self) -> None:
        loaded = load_config(None, environ={"NOVA_LOGGING": "x", "NOVA_LOGGING__LEVEL": "DEBUG"})
        assert loaded.settings is not None


class TestTargetsValidation:
    @pytest.mark.parametrize(
        "bad", ["https://example.com", "user@host", "host:99999", "host:abc", "::1", "", "a b"]
    )
    def test_invalid_targets_rejected(self, bad: str) -> None:
        loaded = load_config(None, environ={"NOVA_CONNECTIVITY__TARGETS": f'["{bad}"]'})
        assert not loaded.ok
        assert loaded.settings.connectivity.targets == ()


class TestKernelAndModules:
    def test_defaults(self) -> None:
        settings = NovaSettings()
        assert settings.kernel.shutdown_timeout_s == 15.0
        assert settings.kernel.event_queue_size == 1000
        assert settings.modules == {}

    def test_module_config_from_file(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            '[modules.chat]\nenabled = false\n[modules.chat.options]\ngreeting = "hi"\n',
            encoding="utf-8",
        )
        loaded = load_config(cfg, environ={})
        assert loaded.ok, loaded.errors
        chat = loaded.settings.modules["chat"]
        assert chat.enabled is False
        assert chat.options == {"greeting": "hi"}

    def test_module_enabled_from_env(self) -> None:
        loaded = load_config(
            None,
            environ={"NOVA_MODULES__CHAT__ENABLED": "true", "NOVA_KERNEL__STOP_TIMEOUT_S": "0.5"},
        )
        assert loaded.ok, loaded.errors
        assert loaded.settings.modules["chat"].enabled is True
        assert loaded.settings.kernel.stop_timeout_s == 0.5

    def test_secret_like_option_keys_are_rejected_without_echoing_values(
        self, tmp_path: Path
    ) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            '[modules.chat.options]\nnested = [{ api_key = "cfg-secret-value-123456" }]\n',
            encoding="utf-8",
        )
        loaded = load_config(cfg, environ={})
        assert not loaded.ok
        assert "secrets must never be put in config" in loaded.errors[0]
        assert "api_key" in loaded.errors[0]
        assert "cfg-secret-value-123456" not in loaded.errors[0]
        assert loaded.settings.modules == {}

    @pytest.mark.parametrize("name", ["Chat", "a.b", "a:b", "1x", "x" * 33])
    def test_invalid_module_names(self, tmp_path: Path, name: str) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(f'[modules."{name}"]\nenabled = true\n', encoding="utf-8")
        loaded = load_config(cfg, environ={})
        assert not loaded.ok
        assert "invalid module name" in loaded.errors[0]

    def test_unknown_module_config_key_is_an_error(self, tmp_path: Path) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text("[modules.chat]\npermissions = ['secrets']\n", encoding="utf-8")
        loaded = load_config(cfg, environ={})
        assert not loaded.ok  # permissions can never come from config
        assert loaded.settings.modules == {}

    @pytest.mark.parametrize(
        ("key", "value"), [("shutdown_timeout_s", "0"), ("event_queue_size", "1")]
    )
    def test_kernel_limits_validated(self, key: str, value: str) -> None:
        loaded = load_config(None, environ={f"NOVA_KERNEL__{key.upper()}": value})
        assert not loaded.ok
        assert loaded.settings.kernel == NovaSettings().kernel


class TestNoGrantsFromConfig:
    """ADR-0010 section 4 / plan test S2: configuration never grants a permission."""

    @pytest.mark.parametrize(
        "toml",
        [
            "[privacy]\nconsent = true\n",
            "[privacy]\npermissions = ['screen', 'microphone']\n",
            "[ai]\ngrant = 'pc_control.input'\n",
            "[ui]\ngrants = { screen = 'until_revoked' }\n",
            "[audit]\nconsent_granted = true\n",
            "[kernel]\nPermission = 'filesystem.write'\n",
        ],
    )
    def test_grant_like_keys_are_refused_with_a_clear_warning(
        self, tmp_path: Path, toml: str
    ) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(toml, encoding="utf-8")
        loaded = load_config(cfg, environ={})
        assert len(loaded.warnings) == 1
        assert "permissions are granted only in NOVA's window" in loaded.warnings[0]
        dumped = repr(loaded.settings.model_dump())
        for word in ("consent", "grant", "permission"):
            assert word not in dumped.lower()

    @pytest.mark.parametrize(
        "toml",
        [
            "[modules.chat.options]\npermissions = ['screen']\n",
            "[modules.chat.options]\nnested = [{ consent = true }]\n",
            "[modules.chat.options.grant]\nscreen = 'until_revoked'\n",
        ],
    )
    def test_grant_like_module_options_are_errors(self, tmp_path: Path, toml: str) -> None:
        cfg = tmp_path / "config.toml"
        cfg.write_text(toml, encoding="utf-8")
        loaded = load_config(cfg, environ={})
        assert not loaded.ok
        assert "permissions are granted only in NOVA's window" in loaded.errors[0]
        assert loaded.settings.modules == {}

    @pytest.mark.parametrize(
        "name",
        ["NOVA_PRIVACY__CONSENT", "NOVA_AI__GRANT", "NOVA_PERMISSIONS", "NOVA_UI__PERMISSIONS"],
    )
    def test_grant_like_environment_variables_are_refused(self, name: str) -> None:
        loaded = load_config(None, environ={name: "screen"})
        assert any("permissions are granted only in NOVA's window" in w for w in loaded.warnings)
        assert "screen" not in repr(loaded.settings.model_dump())

    def test_audit_retention_default_and_limits(self, tmp_path: Path) -> None:
        assert load_config(None, environ={}).settings.audit.keep_days == 180
        cfg = tmp_path / "config.toml"
        cfg.write_text("[audit]\nkeep_days = 0\n", encoding="utf-8")
        assert load_config(cfg, environ={}).settings.audit.keep_days == 0
        cfg.write_text("[audit]\nkeep_days = -1\n", encoding="utf-8")
        assert not load_config(cfg, environ={}).ok
