"""Where NOVA keeps its files on this PC.

Default: ``%LOCALAPPDATA%\\NOVA`` on Windows (local, non-roaming storage; see ADR-0001).
The ``NOVA_HOME`` environment variable relocates everything (tests, portable use).

Only the home folder is created here, and failing to create it is fatal. Sub-folders are
created by the service that owns them, so their failure only degrades that service.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_path

from nova.core.errors import DataPathError

APP_DIR_NAME = "NOVA"
HOME_ENV_VAR = "NOVA_HOME"


@dataclass(frozen=True, slots=True)
class NovaPaths:
    home: Path

    @property
    def config_file(self) -> Path:
        return self.home / "config.toml"

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def database(self) -> Path:
        return self.data_dir / "nova.db"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "nova.log"

    @classmethod
    def resolve(cls, environ: Mapping[str, str] | None = None) -> NovaPaths:
        """Pick the home folder: ``NOVA_HOME`` if set, else the per-user local data folder."""
        env = os.environ if environ is None else environ
        override = env.get(HOME_ENV_VAR, "").strip()
        if override:
            return cls(Path(override).expanduser().resolve())
        # roaming=False -> %LOCALAPPDATA% on Windows; appauthor=False -> no vendor sub-folder.
        return cls(user_data_path(APP_DIR_NAME, appauthor=False, roaming=False))

    def ensure_home(self) -> None:
        """Create the home folder and prove it is writable. Raises DataPathError (fatal)."""
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=self.home):
                pass
        except OSError as exc:
            raise DataPathError(
                f"NOVA cannot use its data folder: {self.home}",
                detail=f"{type(exc).__name__}: {exc.strerror or exc}",
            ) from exc
