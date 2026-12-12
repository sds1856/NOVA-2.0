"""Namespaced storage for one module.

Each module may only read and write keys under ``module:<name>:`` in the settings table.
Keys are validated against a strict pattern, so a module can never form a key that
escapes its namespace (no ``:``, no uppercase, no whitespace, nothing outside ASCII).
Core settings (``kernel:...`` and every other key) are unreachable through this API.

Values must be plain JSON (at most 64 KiB) and, as for all settings, values containing a
secret are refused by :class:`~nova.core.storage.Storage`.

The methods are ``async`` so modules never depend on storage being synchronous; today the
work is a single short local SQLite statement and runs directly.
"""

from __future__ import annotations

import json
import re
from typing import Any

from nova.core.errors import ModuleError, StorageError
from nova.core.storage import Storage

KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
MODULE_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_VALUE_BYTES = 64 * 1024
NAMESPACE = "module"


def module_prefix(module: str) -> str:
    return f"{NAMESPACE}:{module}:"


class ModuleStorage:
    __slots__ = ("_module", "_prefix", "_storage")

    def __init__(self, storage: Storage, module: str) -> None:
        if not MODULE_NAME_PATTERN.fullmatch(module):
            raise ModuleError(f"Invalid module name for storage: {module[:40]!r}")
        self._storage = storage
        self._module = module
        self._prefix = module_prefix(module)

    def __repr__(self) -> str:
        return f"ModuleStorage(module={self._module!r})"

    def _key(self, key: object) -> str:
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            shown = key[:40] if isinstance(key, str) else type(key).__name__
            raise ModuleError(
                f"Invalid storage key {shown!r} for module '{self._module}'",
                detail="keys: 1-128 chars of a-z, 0-9, '.', '_', '-', starting with a-z or 0-9",
            )
        return self._prefix + key

    async def get(self, key: str, default: Any = None) -> Any:
        return self._storage.get_setting(self._key(key), default)

    async def set(self, key: str, value: object) -> None:
        full = self._key(key)
        try:
            size = len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
        except (TypeError, ValueError) as exc:
            raise StorageError(
                f"Value for '{key}' is not plain JSON", detail=type(exc).__name__
            ) from None
        if size > MAX_VALUE_BYTES:
            raise StorageError(
                f"Value for '{key}' is too large ({size} bytes)",
                detail=f"the limit is {MAX_VALUE_BYTES} bytes",
            )
        self._storage.set_setting(full, value)

    async def delete(self, key: str) -> bool:
        return self._storage.delete_setting(self._key(key))

    async def keys(self) -> list[str]:
        return [k[len(self._prefix) :] for k in self._storage.list_setting_keys(self._prefix)]
