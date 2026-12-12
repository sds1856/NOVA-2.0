"""NOVA error hierarchy.

Every error carries a plain-language ``message`` (safe to show a user), an optional
technical ``detail`` and a ``recoverable`` flag. Error text must never contain a secret
value: callers pass secret *names*, never secret *values*.
"""

from __future__ import annotations


class NovaError(Exception):
    """Base class for all NOVA errors."""

    def __init__(self, message: str, *, detail: str = "", recoverable: bool = True) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail
        self.recoverable = recoverable

    def __str__(self) -> str:
        return f"{self.message} ({self.detail})" if self.detail else self.message


class DataPathError(NovaError):
    """NOVA's data folder cannot be created or written. Fatal at startup."""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message, detail=detail, recoverable=False)


class ConfigError(NovaError):
    """The user's configuration could not be read or is invalid."""


class StorageError(NovaError):
    """The local database could not be opened, read or written."""


class StorageCorruptError(StorageError):
    """The database file is damaged."""


class SchemaTooNewError(StorageError):
    """The database was created by a newer NOVA version and must not be modified."""


class SecretStoreError(NovaError):
    """A secret could not be read, written or deleted."""


class SecretStoreUnavailableError(SecretStoreError):
    """No secure secret storage is available. Secrets are never saved insecurely."""


class SecretAccessDeniedError(SecretStoreError):
    """Code outside the approved modules tried to read a secret's real value."""


class KernelError(NovaError):
    """The kernel (module lifecycle, events, tasks, services) hit a problem."""


class ModuleError(KernelError):
    """A module is invalid, or failed to set up, start or stop."""


class PermissionDeniedError(KernelError):
    """A module asked for a permission it was not granted (an in-process misuse guard)."""


class EventBusError(KernelError):
    """An event could not be published or subscribed (bad topic, reserved namespace...)."""


class RegistryError(KernelError):
    """A service could not be registered or looked up."""
