"""Integrity signing contract (ADR-0010 section 3a).

The HMAC key lives only inside the secret store (Windows Credential Manager). Other code
never sees it: it receives an object matching :class:`Signer` and can only ask for a
signature over some bytes, for one registered purpose, or check one. The audit log and the
Permission Broker are the only users (architecture test); they get the signer from the
bootstrap, so they never import the secret store.

Markers are small, non-secret values kept outside the database (in Credential Manager):
the consent grant epoch and the newest audit chain head, one of each per NOVA database
(named with the database's random install id, see :func:`marker_name`). Keeping them
outside the database lets NOVA notice when a database copy is rolled back or its newest
rows are deleted.

What this protects against, and what it does not, is in ADR-0010 section 6: it detects
tampering with NOVA's data; it cannot stop code running as the same Windows user.
"""

from __future__ import annotations

import re
from typing import Protocol

# Every signature is made for exactly one of these purposes. A signature made for one
# purpose never verifies for another, and an unknown purpose is refused.
PURPOSE_CONSENT_GRANT = "consent.grant.v1"
PURPOSE_CONSENT_EPOCH = "consent.epoch.v1"
PURPOSE_AUDIT_CHAIN = "audit.chain.v1"
SIGNING_PURPOSES: frozenset[str] = frozenset(
    {PURPOSE_CONSENT_GRANT, PURPOSE_CONSENT_EPOCH, PURPOSE_AUDIT_CHAIN}
)

MARKER_CONSENT_EPOCH = "consent.epoch"
MARKER_AUDIT_HEAD = "audit.head"
MARKER_NAMES: frozenset[str] = frozenset({MARKER_CONSENT_EPOCH, MARKER_AUDIT_HEAD})
MARKER_VALUE_RE = re.compile(r"^[A-Za-z0-9:._-]{1,256}$")

SIGNATURE_BYTES = 32  # HMAC-SHA256


def signing_message(purpose: str, data: bytes) -> bytes:
    """The exact bytes that are signed: length-prefixed purpose, then length-prefixed data.

    The length prefixes make the split between purpose and data unambiguous, so no
    (purpose, data) pair can produce the same message as another.
    """
    encoded = purpose.encode("ascii")
    return len(encoded).to_bytes(2, "big") + encoded + len(data).to_bytes(8, "big") + bytes(data)


def check_purpose(purpose: str) -> None:
    if purpose not in SIGNING_PURPOSES:
        raise ValueError(f"unknown signing purpose {purpose!r}")


_INSTANCE = re.compile(r"^[a-f0-9-]{8,64}$")


def marker_name(base: str, instance: str) -> str:
    """A marker for one NOVA database: ``<base>@<install id>``.

    Markers describe one database (its newest audit row, its grant epoch). Every NOVA data
    folder has its own random install id, so a test or verification run in another folder
    can never overwrite the markers of the real installation on the same PC.
    """
    name = f"{base}@{instance}"
    check_marker(name)
    return name


def check_marker(name: str, value: str | None = None) -> None:
    base, _, instance = name.partition("@")
    if base not in MARKER_NAMES or not _INSTANCE.match(instance):
        raise ValueError(f"unknown integrity marker {name!r}")
    if value is not None and not MARKER_VALUE_RE.match(value):
        raise ValueError("integrity marker values are short ASCII text")


class Signer(Protocol):
    """What the audit log and the Permission Broker may ask of the secret store."""

    @property
    def available(self) -> bool: ...

    def sign(self, purpose: str, data: bytes) -> bytes:
        """HMAC-SHA256 over ``signing_message(purpose, data)``.

        Raises ``SecretStoreUnavailableError`` (fail closed) when Credential Manager is
        unavailable, and ``ValueError`` for an unknown purpose. Never returns the key.
        """
        ...

    def verify(self, purpose: str, data: bytes, signature: bytes) -> bool:
        """True only for a valid signature made for this purpose with the current key.

        False when Credential Manager is unavailable, the key is missing or unreadable, or
        the signature is wrong. ``ValueError`` for an unknown purpose.
        """
        ...

    def read_marker(self, name: str) -> str | None: ...

    def write_marker(self, name: str, value: str) -> None: ...
