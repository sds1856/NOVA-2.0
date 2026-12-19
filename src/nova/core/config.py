"""Typed, validated settings with layered loading.

Priority, lowest to highest:

1. defaults defined in this file (the single source of truth),
2. the user's ``config.toml`` in the NOVA home folder,
3. ``NOVA_<SECTION>__<KEY>`` environment variables (for developers and tests).

A broken layer never stops startup: it is skipped, the problem is recorded in
:attr:`LoadedConfig.errors`, and NOVA continues with the remaining layers. Secrets are
never accepted from configuration: they live in Windows Credential Manager.

Error messages show the setting name and the problem, never the offending value, so a key
pasted into the wrong place is not echoed into logs.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

ENV_PREFIX = "NOVA_"
ENV_NESTED_DELIMITER = "__"
_NON_SETTING_ENV = {"NOVA_HOME"}
_SECRET_LIKE_KEY = re.compile(r"(?i)(api[_-]?key|secret|token|password|passwd|credential)")
# Permissions are granted only in NOVA's own window (ADR-0010 section 4): a key that looks
# like a grant is never accepted from configuration, in any section.
_GRANT_LIKE_KEY = re.compile(r"(?i)(consent|grant|permission)")
_GRANT_REFUSED = "permissions are granted only in NOVA's window, never in config"

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LoggingSettings(_Section):
    level: LogLevel = "INFO"
    console_level: LogLevel = "WARNING"
    max_file_mb: float = Field(default=1.0, gt=0, le=100)
    backup_count: int = Field(default=5, ge=1, le=50)
    log_message_content: bool = False


class StorageSettings(_Section):
    backup_before_migration: bool = True
    backups_to_keep: int = Field(default=3, ge=1, le=20)


class HistorySettings(_Section):
    """``[history]``: the chat history kept in NOVA's local database. ``keep_days`` 0
    keeps conversations until you delete them; otherwise older ones are deleted at
    start-up."""

    keep_days: int = Field(default=0, ge=0, le=3650)


class AuditSettings(_Section):
    """``[audit]``: the activity log of permission decisions (ADR-0010). ``keep_days`` 0
    keeps every entry; otherwise older entries are deleted (the deletion itself is
    recorded)."""

    keep_days: int = Field(default=180, ge=0, le=3650)


class ResourcesSettings(_Section):
    """``[resources]``: limits for local AI work (the resource governor, M8.3). CPU and
    memory are read only while a local AI worker runs."""

    # Threads a local model may use; capped at the number of CPU cores.
    llm_threads: int = Field(default=4, ge=1, le=64)
    # Less free memory than this puts NOVA under pressure: optional features pause.
    min_free_ram_mb: int = Field(default=2048, ge=256, le=1_048_576)
    # CPU use at or above this, for several readings in a row, is also pressure.
    pressure_cpu_percent: int = Field(default=85, ge=50, le=100)
    # Requests that may wait for a busy local model; one more is refused politely.
    max_queued: int = Field(default=4, ge=0, le=32)


class ConnectivitySettings(_Section):
    enabled: bool = True
    targets: tuple[str, ...] = ()
    check_interval_s: float = Field(default=30.0, ge=5, le=3600)
    timeout_s: float = Field(default=3.0, gt=0, le=30)
    offline_backoff_initial_s: float = Field(default=5.0, ge=1, le=600)
    offline_backoff_max_s: float = Field(default=60.0, ge=1, le=3600)

    @field_validator("targets")
    @classmethod
    def _validate_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        from nova.core.connectivity import parse_target  # local import: avoids a cycle

        for item in value:
            parse_target(item)  # raises ValueError with a clear message
        return value


class PrivacySettings(_Section):
    local_only: bool = False  # reserved; enforced by the AI layer (M5)


_PROVIDER_ID = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class AIProviderOptions(_Section):
    """``[ai.provider.<id>]``: optional per-provider choices. API keys never go here:
    ``nova --set-key <id>`` saves them in Windows Credential Manager."""

    model: str = Field(default="", max_length=200)  # "" = the provider's default model
    daily_requests: int | None = Field(default=None, ge=1, le=1_000_000)  # local cap


class AISettings(_Section):
    """``[ai]``. Empty ``providers`` (the default) means NOVA never contacts an AI
    service; built-in commands still work."""

    providers: tuple[str, ...] = ()  # the order NOVA asks them in (fallback chain)
    connect_timeout_s: float = Field(default=10.0, gt=0, le=60)
    read_timeout_s: float = Field(default=60.0, ge=5, le=600)
    provider: dict[str, AIProviderOptions] = Field(default_factory=lambda: {})

    @field_validator("providers")
    @classmethod
    def _provider_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            if not _PROVIDER_ID.fullmatch(item):
                raise ValueError(f"invalid AI provider id {item[:40]!r}")
        return value

    @field_validator("provider")
    @classmethod
    def _option_ids(cls, value: dict[str, AIProviderOptions]) -> dict[str, AIProviderOptions]:
        for item in value:
            if not _PROVIDER_ID.fullmatch(item):
                raise ValueError(f"invalid AI provider id {item[:40]!r}")
        return value


class UiSettings(_Section):
    """The desktop window's preferences (only these two are approved). A choice made in
    NOVA's Settings page is saved in the database and takes precedence over this file."""

    reduce_motion: Literal["system", "on", "off"] = "system"
    tray_icon: bool = True


class KernelSettings(_Section):
    start_timeout_s: float = Field(default=10.0, ge=0.1, le=300)  # setup() and start() each
    stop_timeout_s: float = Field(default=5.0, ge=0.1, le=300)  # stop() and teardown() each
    shutdown_timeout_s: float = Field(default=15.0, ge=0.5, le=600)  # whole shutdown
    event_queue_size: int = Field(default=1000, ge=10, le=100_000)  # per subscriber
    handler_timeout_s: float = Field(default=5.0, ge=0.1, le=300)
    handler_failure_limit: int = Field(default=5, ge=1, le=100)
    max_restarts: int = Field(default=3, ge=0, le=20)
    restart_window_s: float = Field(default=60.0, ge=1, le=3600)
    loop_lag_warning_ms: int = Field(default=500, ge=10, le=60_000)
    worker_threads: int = Field(default=4, ge=1, le=32)


def _matching_keys(value: object, path: str, pattern: re.Pattern[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        items: Mapping[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
        for key, item in items.items():
            dotted = f"{path}.{key}"
            if isinstance(key, str) and pattern.search(key):
                found.append(dotted)
            found += _matching_keys(item, dotted, pattern)
    elif isinstance(value, list):
        seq: list[Any] = value  # pyright: ignore[reportUnknownVariableType]
        for i, item in enumerate(seq):
            found += _matching_keys(item, f"{path}[{i}]", pattern)
    return found


def _secret_like_keys(value: object, path: str) -> list[str]:
    return _matching_keys(value, path, _SECRET_LIKE_KEY)


class ModuleConfig(_Section):
    enabled: bool | None = None  # None = the module's own default
    options: dict[str, Any] = Field(default_factory=lambda: {})

    @field_validator("options")
    @classmethod
    def _no_secrets(cls, value: dict[str, Any]) -> dict[str, Any]:
        found = _secret_like_keys(value, "options")
        if found:
            raise ValueError(
                f"secrets must never be put in config ({', '.join(found)}); "
                "NOVA stores them securely"
            )
        grants = _matching_keys(value, "options", _GRANT_LIKE_KEY)
        if grants:
            raise ValueError(f"{_GRANT_REFUSED} ({', '.join(grants)})")
        return value


_MODULE_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")


class NovaSettings(_Section):
    logging: LoggingSettings = LoggingSettings()
    storage: StorageSettings = StorageSettings()
    history: HistorySettings = HistorySettings()
    audit: AuditSettings = AuditSettings()
    resources: ResourcesSettings = ResourcesSettings()
    connectivity: ConnectivitySettings = ConnectivitySettings()
    privacy: PrivacySettings = PrivacySettings()
    kernel: KernelSettings = KernelSettings()
    ui: UiSettings = UiSettings()
    ai: AISettings = AISettings()
    modules: dict[str, ModuleConfig] = Field(default_factory=lambda: {})

    @field_validator("modules")
    @classmethod
    def _module_names(cls, value: dict[str, ModuleConfig]) -> dict[str, ModuleConfig]:
        for name in value:
            if not _MODULE_NAME.fullmatch(name):
                raise ValueError(f"invalid module name {name[:40]!r}")
        return value


@dataclass(frozen=True, slots=True)
class LoadedConfig:
    settings: NovaSettings
    sources: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


# --------------------------------------------------------------------------- helpers


def _format_validation_error(exc: ValidationError, origin: str) -> str:
    parts: list[str] = []
    for err in exc.errors(include_input=False, include_url=False):
        where = ".".join(str(p) for p in err["loc"]) or "(root)"
        parts.append(f"{where}: {err['msg']}")
    return f"{origin}: " + "; ".join(parts)


def _strip_unknown(
    data: Mapping[str, Any], model: type[BaseModel], origin: str, prefix: str = ""
) -> tuple[dict[str, Any], list[str]]:
    """Drop unknown keys (with a warning each) so a typo never blocks startup."""
    clean: dict[str, Any] = {}
    warnings: list[str] = []
    for key, value in data.items():
        dotted = f"{prefix}{key}"
        field = model.model_fields.get(key)
        if field is None:
            msg = f"{origin}: unknown setting '{dotted}' ignored"
            if _SECRET_LIKE_KEY.search(key):
                msg += " (secrets must never be put in config; NOVA stores them securely)"
            elif _GRANT_LIKE_KEY.search(key):
                msg += f" ({_GRANT_REFUSED})"
            warnings.append(msg)
            continue
        annotation = field.annotation
        if (
            isinstance(annotation, type)
            and issubclass(annotation, BaseModel)
            and isinstance(value, Mapping)
        ):
            sub, sub_warn = _strip_unknown(
                value,  # pyright: ignore[reportUnknownArgumentType]
                annotation,
                origin,
                f"{dotted}.",
            )
            clean[key] = sub
            warnings.extend(sub_warn)
        elif (entry := _dict_of_sections(cast(object, annotation))) is not None and isinstance(
            value, Mapping
        ):
            entries: dict[str, Any] = {}
            for name, item in cast(Mapping[str, Any], value).items():
                if isinstance(item, Mapping):
                    entries[name], sub_warn = _strip_unknown(
                        cast(Mapping[str, Any], item), entry, origin, f"{dotted}.{name}."
                    )
                    warnings.extend(sub_warn)
                else:
                    entries[name] = item
            clean[key] = entries
        else:
            clean[key] = value
    return clean, warnings


def _dict_of_sections(annotation: object) -> type[BaseModel] | None:
    """``X`` for a ``dict[str, X]`` field whose values are settings sections."""
    if get_origin(annotation) is not dict:
        return None
    args: tuple[object, ...] = get_args(annotation)
    value = args[1] if len(args) == 2 else None
    if isinstance(value, type) and issubclass(value, BaseModel) and value is not ModuleConfig:
        return value
    return None


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge(
                current,  # pyright: ignore[reportUnknownArgumentType]
                value,  # pyright: ignore[reportUnknownArgumentType]
            )
        else:
            merged[key] = value
    return merged


def _env_layer(environ: Mapping[str, str]) -> dict[str, Any]:
    layer: dict[str, Any] = {}
    for name, raw in environ.items():
        if not name.startswith(ENV_PREFIX) or name in _NON_SETTING_ENV:
            continue
        path = name[len(ENV_PREFIX) :].lower().split(ENV_NESTED_DELIMITER.lower())
        value: Any = raw
        if raw.strip().startswith(("[", "{")):
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = raw
        node: dict[str, Any] = layer
        for part in path[:-1]:
            child: object = node.setdefault(part, {})
            if not isinstance(child, dict):
                break  # conflicting shapes (e.g. NOVA_LOGGING and NOVA_LOGGING__LEVEL)
            node = child  # pyright: ignore[reportUnknownVariableType]
        else:
            node[path[-1]] = value
    return layer


# --------------------------------------------------------------------------- loading


def load_config(config_file: Path | None, environ: Mapping[str, str] | None = None) -> LoadedConfig:
    """Load settings. Never raises for user mistakes; problems are reported instead."""
    env = os.environ if environ is None else environ
    sources = ["defaults"]
    warnings: list[str] = []
    errors: list[str] = []
    merged: dict[str, Any] = {}

    # Layer 2: config.toml
    if config_file is not None and config_file.is_file():
        origin = str(config_file)
        try:
            with config_file.open("rb") as fh:
                file_data = tomllib.load(fh)
            file_clean, file_warn = _strip_unknown(file_data, NovaSettings, origin)
            NovaSettings.model_validate(file_clean)  # validate this layer on its own
        except tomllib.TOMLDecodeError as exc:
            errors.append(f"{origin}: not valid TOML ({exc}); file ignored, defaults used")
        except OSError as exc:
            errors.append(f"{origin}: cannot be read ({type(exc).__name__}); defaults used")
        except ValidationError as exc:
            errors.append(_format_validation_error(exc, origin) + "; file ignored")
        else:
            merged = file_clean
            warnings.extend(file_warn)
            sources.append(origin)

    # Layer 3: environment variables
    env_data = _env_layer(env)
    if env_data:
        origin = "environment (NOVA_*)"
        env_clean, env_warn = _strip_unknown(env_data, NovaSettings, origin)
        candidate = _deep_merge(merged, env_clean)
        try:
            NovaSettings.model_validate(candidate)
        except ValidationError as exc:
            errors.append(_format_validation_error(exc, origin) + "; variables ignored")
        else:
            merged = candidate
            warnings.extend(env_warn)
            sources.append(origin)

    settings = NovaSettings.model_validate(merged)
    return LoadedConfig(settings, tuple(sources), tuple(warnings), tuple(errors))
