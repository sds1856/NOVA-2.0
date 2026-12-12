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
