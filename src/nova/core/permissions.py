"""Module permissions (see ADR-0005).

A module lists the permissions it needs in its manifest. The kernel decides once, when the
module is validated, and the result is fixed for the module's lifetime.

* ``storage.own``: the module's own namespaced storage. Granted when declared.
* ``network``: declared only. It is granted and recorded so the user can see which modules
  go online, but M3 does not enforce it (no module may make network calls by default, and
  the architecture tests forbid ``socket`` in modules).
* ``secrets``, ``microphone``, ``screen``, ``pc_control``, ``filesystem``: RESERVED. They
  are always denied in this version. Nothing can grant them: there is no config key,
  environment variable or database setting that changes this table.
* Any other name is unknown and denied.

Important: permission checks run inside the same Python process as the module. They are
**in-process misuse guards**, not a security boundary or sandbox. They stop honest
mistakes and make intent visible; they cannot stop deliberately malicious code, which is
why NOVA only loads its own built-in modules (no third-party plugins).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from nova.core.errors import PermissionDeniedError


class Permission(StrEnum):
    STORAGE_OWN = "storage.own"
    NETWORK = "network"
    SECRETS = "secrets"
    MICROPHONE = "microphone"
    SCREEN = "screen"
    PC_CONTROL = "pc_control"
    FILESYSTEM = "filesystem"


GRANTABLE: frozenset[Permission] = frozenset({Permission.STORAGE_OWN, Permission.NETWORK})
RESERVED: frozenset[Permission] = frozenset(
    {
        Permission.SECRETS,
        Permission.MICROPHONE,
        Permission.SCREEN,
        Permission.PC_CONTROL,
        Permission.FILESYSTEM,
    }
)
DECLARED_ONLY: frozenset[Permission] = frozenset({Permission.NETWORK})


@dataclass(frozen=True, slots=True)
class Denial:
    name: str
    reason: str

    def __str__(self) -> str:
        return f"'{self.name}': {self.reason}"


@dataclass(frozen=True, slots=True)
class PermissionSet:
    """The permissions decided for one module. Immutable."""

    granted: frozenset[Permission] = frozenset()
    denied: tuple[Denial, ...] = ()

    @property
    def ok(self) -> bool:
        """True if every requested permission was granted."""
        return not self.denied

    def has(self, permission: Permission) -> bool:
        return permission in self.granted

    def require(self, permission: Permission, *, module: str) -> None:
        if permission not in self.granted:
            raise PermissionDeniedError(
                f"Module '{module}' does not have the '{permission.value}' permission",
                detail="declare it in the module manifest (reserved permissions cannot be "
                "granted in this version)",
            )

    def describe(self) -> str:
        if not self.granted:
            return "none"
        names = sorted(p.value for p in self.granted)
        return ", ".join(f"{n} (declared only)" if n in DECLARED_ONLY else n for n in names)


def decide(requested: Iterable[str]) -> PermissionSet:
    """Decide a manifest's requested permissions. The ONLY input is the manifest itself."""
    granted: set[Permission] = set()
    denied: list[Denial] = []
    seen: set[str] = set()
    for name in requested:
        if name in seen:
            continue
        seen.add(name)
        try:
            permission = Permission(name)
        except ValueError:
            denied.append(Denial(name, "unknown permission"))
            continue
        if permission in RESERVED:
            denied.append(Denial(name, "reserved; not available in this version of NOVA"))
        else:
            granted.add(permission)
    return PermissionSet(frozenset(granted), tuple(denied))
