"""Test doubles shared across test files."""

from __future__ import annotations

from collections.abc import Callable

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from nova.core.secret_store import SecretIndex, SecretStore, open_secret_store


class MemoryKeyring(KeyringBackend):
    """In-memory keyring backend: tests only, never offered in normal use."""

    priority = 0  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]

    def __init__(self) -> None:
        super().__init__()
        self.data: dict[tuple[str, str], str] = {}
        self.fail_with: Exception | None = None

    def get_password(self, service: str, username: str) -> str | None:
        if self.fail_with:
            raise self.fail_with
        return self.data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if self.fail_with:
            raise self.fail_with
        self.data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.fail_with:
            raise self.fail_with
        if (service, username) not in self.data:
            raise PasswordDeleteError("not found")
        del self.data[(service, username)]


class MemoryIndex:
    def __init__(self) -> None:
        self.names: set[str] = set()
        self.fail = False

    def record_secret(self, secret_id: str) -> None:
        if self.fail:
            raise RuntimeError("index unavailable")
        self.names.add(secret_id)

    def remove_secret(self, secret_id: str) -> None:
        self.names.discard(secret_id)


def memory_store_factory(backend: MemoryKeyring | None = None) -> Callable[..., SecretStore]:
    """A start_core_services() secret-store factory over the in-memory keyring."""
    keyring_backend = backend if backend is not None else MemoryKeyring()

    def factory(*, index: SecretIndex | None = None) -> SecretStore:
        return open_secret_store(
            index=index, backend_factory=lambda: keyring_backend, approve=lambda _b: True
        )

    return factory
