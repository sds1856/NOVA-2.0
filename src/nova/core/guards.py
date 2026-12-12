"""Shared misuse guards for the kernel: keep secret objects out of events and services.

Detection is by the defining module, so the kernel never imports the secret store (only
the bootstrap in ``nova.app`` wires it). Like every in-process check, this is a misuse
guard, not a security boundary.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SECRET_STORE_MODULE = "nova.core.secret_store"  # noqa: S105 - a module name, not a secret
MAX_PAYLOAD_DEPTH = 32


def is_secret_object(obj: object) -> bool:
    """True for any object whose class (or a base class) comes from the secret store."""
    return any(getattr(cls, "__module__", "") == SECRET_STORE_MODULE for cls in type(obj).__mro__)


def find_secret_objects(value: object, path: str = "payload", depth: int = 0) -> list[str]:
    """Paths (never values) of secret objects nested in dicts, lists, tuples and sets."""
    if depth > MAX_PAYLOAD_DEPTH:
        return [f"{path} (nested too deeply to check)"]
    if is_secret_object(value):
        return [path]
    found: list[str] = []
    if isinstance(value, Mapping):
        items: Mapping[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
        # Paths use positions, never keys: a key could itself be sensitive text.
        for i, (key, item) in enumerate(items.items()):
            if is_secret_object(key):
                found.append(f"{path}.key#{i}")
            found += find_secret_objects(item, f"{path}.value#{i}", depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        seq: list[Any] | tuple[Any, ...] | set[Any] | frozenset[Any] = value  # pyright: ignore[reportUnknownVariableType]
        for i, item in enumerate(seq):
            found += find_secret_objects(item, f"{path}[{i}]", depth + 1)
    return found
