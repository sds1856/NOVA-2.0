"""Test doubles shared across test files."""

from __future__ import annotations

from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError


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
