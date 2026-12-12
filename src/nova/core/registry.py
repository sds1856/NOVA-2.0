"""Typed service registry (see ADR-0004).

Modules share functionality through services instead of importing each other:

* A :class:`ServiceKey` names a service and its type, so lookups are type-checked.
* Every registration has an owner; when a module stops, all its services are removed.
* Secret-store objects (the store, secret values) can never be registered.
* Modules see a :class:`ScopedServices` facade: they may only register services their
  manifest ``provides`` and look up services their manifest ``uses``.

Like every in-process check, the scoping is a misuse guard, not a security boundary.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from nova.core.errors import RegistryError
from nova.core.guards import is_secret_object

SERVICE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


def validate_service_name(name: str) -> str:
    if len(name) > 128 or not SERVICE_NAME_PATTERN.fullmatch(name):
        raise RegistryError(
            f"Invalid service name {name[:128]!r}",
            detail="use '<module>.<service>', lowercase, e.g. 'chat.history'",
        )
    return name


@dataclass(frozen=True, slots=True)
class ServiceKey[T]:
    name: str
    type: type[T]

    def __post_init__(self) -> None:
        validate_service_name(self.name)


@dataclass(frozen=True, slots=True)
class _Entry:
    owner: str
    instance: object


class ServiceRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    def register[T](self, key: ServiceKey[T], instance: T, *, owner: str) -> None:
        if is_secret_object(instance):
            raise RegistryError(
                f"Service '{key.name}' cannot be registered",
                detail="secret-store objects are never shared as services",
            )
        if not isinstance(instance, key.type):
            raise RegistryError(
                f"Service '{key.name}' must be a {key.type.__name__}",
                detail=f"got {type(instance).__name__}",
            )
        existing = self._entries.get(key.name)
        if existing is not None:
            raise RegistryError(
                f"Service '{key.name}' is already registered", detail=f"by {existing.owner}"
            )
        self._entries[key.name] = _Entry(owner, instance)

    def get[T](self, key: ServiceKey[T]) -> T:
        entry = self._entries.get(key.name)
        if entry is None:
            raise RegistryError(f"Service '{key.name}' is not available")
        if not isinstance(entry.instance, key.type):
            raise RegistryError(
                f"Service '{key.name}' is not a {key.type.__name__}",
                detail=f"it is a {type(entry.instance).__name__}",
            )
        return entry.instance

    def has(self, name: str) -> bool:
        return name in self._entries

    def owner_of(self, name: str) -> str | None:
        entry = self._entries.get(name)
        return None if entry is None else entry.owner

    def unregister_owner(self, owner: str) -> list[str]:
        names = [n for n, e in self._entries.items() if e.owner == owner]
        for name in names:
            del self._entries[name]
        return names

    def names(self) -> list[str]:
        return sorted(self._entries)

    def scoped(self, owner: str, *, provides: Iterable[str], uses: Iterable[str]) -> ScopedServices:
        return ScopedServices(self, owner, frozenset(provides), frozenset(uses))


class ScopedServices:
    """What a module sees: only the services its manifest declares."""

    __slots__ = ("_owner", "_provides", "_registry", "_uses")

    def __init__(
        self,
        registry: ServiceRegistry,
        owner: str,
        provides: frozenset[str],
        uses: frozenset[str],
    ) -> None:
        self._registry = registry
        self._owner = owner
        self._provides = provides
        self._uses = uses

    def register[T](self, key: ServiceKey[T], instance: T) -> None:
        if key.name not in self._provides:
            raise RegistryError(
                f"Module '{self._owner}' cannot register '{key.name}'",
                detail="add it to the manifest's 'provides'",
            )
        self._registry.register(key, instance, owner=self._owner)

    def get[T](self, key: ServiceKey[T]) -> T:
        if key.name not in self._uses:
            raise RegistryError(
                f"Module '{self._owner}' cannot use '{key.name}'",
                detail="add it to the manifest's 'uses'",
            )
        return self._registry.get(key)

    def __repr__(self) -> str:
        return f"ScopedServices(owner={self._owner!r})"
