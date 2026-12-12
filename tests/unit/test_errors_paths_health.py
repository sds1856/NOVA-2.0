from __future__ import annotations

import sys
from pathlib import Path

import pytest

from nova.core.errors import DataPathError, NovaError, SecretStoreUnavailableError, StorageError
from nova.core.health import HealthReport, ServiceState
from nova.core.paths import NovaPaths


class TestErrors:
    def test_message_and_detail(self) -> None:
        err = StorageError("Database unavailable", detail="locked")
        assert str(err) == "Database unavailable (locked)"
        assert err.recoverable is True
        assert isinstance(err, NovaError)

    def test_message_without_detail(self) -> None:
        assert str(SecretStoreUnavailableError("No secure storage")) == "No secure storage"

    def test_data_path_error_is_fatal(self) -> None:
        assert DataPathError("x").recoverable is False


class TestPaths:
    def test_nova_home_override(self, tmp_path: Path) -> None:
        paths = NovaPaths.resolve({"NOVA_HOME": str(tmp_path / "h")})
        assert paths.home == (tmp_path / "h").resolve()
        assert paths.config_file == paths.home / "config.toml"
        assert paths.database == paths.home / "data" / "nova.db"
        assert paths.backups_dir == paths.home / "data" / "backups"
        assert paths.log_file == paths.home / "logs" / "nova.log"

    def test_blank_override_falls_back_to_platform_default(self) -> None:
        paths = NovaPaths.resolve({"NOVA_HOME": "   "})
        assert paths.home.name == "NOVA"

    def test_default_uses_local_not_roaming_appdata(self) -> None:
        paths = NovaPaths.resolve({})
        assert paths.home.name == "NOVA"
        if sys.platform == "win32":
            assert "Roaming" not in paths.home.parts
            assert "Local" in paths.home.parts

    def test_uses_process_environment_by_default(self, nova_home: Path) -> None:
        assert NovaPaths.resolve().home == nova_home.resolve()

    def test_ensure_home_creates_unicode_and_space_paths(self, tmp_path: Path) -> None:
        paths = NovaPaths(tmp_path / "Ünïcødé user" / "NOVA data")
        paths.ensure_home()
        assert paths.home.is_dir()
        assert list(paths.home.iterdir()) == []  # writability probe leaves nothing behind

    def test_ensure_home_fails_fatally_when_path_is_a_file(self, tmp_path: Path) -> None:
        blocker = tmp_path / "not-a-folder"
        blocker.write_text("x", encoding="utf-8")
        with pytest.raises(DataPathError) as exc:
            NovaPaths(blocker / "NOVA").ensure_home()
        assert exc.value.recoverable is False
        assert "data folder" in exc.value.message


class TestHealth:
    def test_overall_state(self) -> None:
        report = HealthReport()
        report.set("a", ServiceState.OK)
        assert report.overall is ServiceState.OK
        assert report.problems == []
        report.set("b", ServiceState.DEGRADED, "slow")
        assert report.overall is ServiceState.DEGRADED
        report.set("c", ServiceState.FAILED, "broken")
        assert report.overall is ServiceState.FAILED
        assert [p.name for p in report.problems] == ["b", "c"]
        health = report.get("b")
        assert health is not None
        assert health.reason == "slow"
        assert report.get("missing") is None
