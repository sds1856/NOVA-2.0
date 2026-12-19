"""Secure secret storage (see ADR-0002).

* Production backend: **Windows Credential Manager** through ``keyring``'s
  ``WinVaultKeyring``, with *local machine* persistence (never roams to other PCs).
* The backend is checked by its actual class. Anything else, including plaintext, null,
  "fail" and chained fallbacks, or a backend chosen through keyring's own configuration
  or ``PYTHON_KEYRING_BACKEND``, is refused. NOVA then reports that secure storage is
  unavailable and **saves nothing anywhere**.
* Secret values are returned as :class:`SecretValue`, which never prints its value and
  does not hold it as an attribute (values sit, XOR-obfuscated, in a private in-memory
  vault; this is obfuscation, not encryption). The one way to read a value is
  :meth:`SecretValue.reveal_for_request`. A runtime caller check refuses callers outside
  ``nova.ai.providers`` as a **misuse guard, not a security boundary**: it can be spoofed.
  The architecture tests are what keep NOVA's own code from touching secret internals.
* Real protection of stored secrets comes from Windows Credential Manager. Inside the
  running process, Python offers no isolation: code running in NOVA can read any value.
* Every loaded or saved value is registered with the redactor, so it is masked in logs.
* Only secret *names* are recorded locally (in the database's ``secret_index``).
* Integrity signing (ADR-0010 section 3a): :meth:`KeyringSecretStore.sign` and
  :meth:`~KeyringSecretStore.verify` compute HMAC-SHA256 **inside** the store with a
  32-byte key kept as its own Credential Manager entry. No method returns that key; the
  ``nova/`` names it lives under are refused by ``get``/``set``/``delete``/``has``.
  Without Credential Manager, ``sign`` raises and ``verify`` returns False (fail closed).
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import logging
import re
import sys
import weakref
from collections.abc import Callable
from secrets import token_bytes
from typing import NoReturn, Protocol

from keyring.backend import KeyringBackend

from nova.core.errors import (
    SecretAccessDeniedError,
    SecretStoreError,
    SecretStoreUnavailableError,
)
from nova.core.integrity import (
    SIGNATURE_BYTES,
    check_marker,
    check_purpose,
    signing_message,
)
from nova.core.redaction import REDACTOR, Redactor

logger = logging.getLogger("nova.core.secrets")

SERVICE_PREFIX = "NOVA 2.0"
ACCOUNT_NAME = "nova"
MASKED = "**********"
MAX_SECRET_BYTES = 2560  # Windows CRED_MAX_CREDENTIAL_BLOB_SIZE; keyring stores UTF-16
_SECRET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*)*$")
_MAX_SECRET_ID_LENGTH = 128
APPROVED_BACKEND = "keyring.backends.Windows.WinVaultKeyring"

# Internal entries (never readable through get/set/delete/has).
RESERVED_PREFIX = "nova/"
_SIGNING_KEY_ID = "nova/integrity-key"
_MARKER_PREFIX = "nova/marker/"
_SIGNING_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


# Modules allowed to call SecretValue.reveal_for_request(), checked at call time.
# MISUSE GUARD ONLY, not a security boundary: the check trusts the calling frame's
# ``__name__`` global, which Python code can set to anything (see
# tests/unit/test_secret_store.py::TestDocumentedLimitations). Read only by this module;
# an architecture test forbids references anywhere else in NOVA (tests may widen it with
# pytest's monkeypatch).
REVEAL_APPROVED_PREFIXES: tuple[str, ...] = ("nova.ai.providers.",)


def _is_approved_caller(module: str) -> bool:
    if module == __name__:
        return True
    return any(module.startswith(prefix) for prefix in REVEAL_APPROVED_PREFIXES)


class _SecretVault:
    """Holds secret values *outside* the SecretValue objects, obfuscated in memory.

    What it does:

    * A SecretValue has no attribute containing its value, so ``vars()``, ``dir()``,
      debuggers, ``gc.get_referents(obj)`` and accidental ``obj._value`` access find nothing.
    * Each value is XORed with random bytes and the result is stored **together with those
      random bytes** in the same entry. This only keeps the plaintext out of casual view
      (for example a string search of a memory dump). It is **obfuscation, not encryption**,
      and gives **no cryptographic protection**: anyone able to inspect this private
      vault can recover every value by XORing the two halves of an entry.
    * Entries disappear automatically when their SecretValue is garbage collected.

    What it does not do: protect secrets from code running inside the NOVA process.
    Python has no in-process isolation. The architecture tests forbid NOVA's own code from
    touching this object; ADR-0002 documents the limit. Real at-rest protection of stored
    secrets is Windows Credential Manager's job.
    """

    def __init__(self) -> None:
        self._entries: weakref.WeakKeyDictionary[SecretValue, tuple[bytes, bytes]] = (
            weakref.WeakKeyDictionary()
        )

    def put(self, owner: SecretValue, value: str) -> None:
        data = value.encode("utf-8")
        pad = token_bytes(len(data))
        self._entries[owner] = (bytes(a ^ b for a, b in zip(data, pad, strict=True)), pad)

    def get(self, owner: SecretValue) -> str:
        masked, pad = self._entries[owner]
        return bytes(a ^ b for a, b in zip(masked, pad, strict=True)).decode("utf-8")

    def length(self, owner: SecretValue) -> int:
        return len(self._entries[owner][0])

    def __len__(self) -> int:
        return len(self._entries)


_VAULT = _SecretVault()


class SecretValue:
    """A secret that cannot leak through printing, formatting, logging or pickling.

    The value is not stored on the object itself (see :class:`_SecretVault`), and only
    approved modules may read it through :meth:`reveal_for_request`.
    """

    __slots__ = ("__weakref__", "_secret_id")

    def __init__(self, secret_id: str, value: str) -> None:
        self._secret_id = secret_id
        _VAULT.put(self, value)

    @property
    def secret_id(self) -> str:
        return self._secret_id

    def reveal_for_request(self) -> str:
        """Return the real value, only to authenticate an outgoing provider request.

        Allowed callers: AI provider adapters (``nova.ai.providers.*``) and this module.
        Any other caller gets :class:`SecretAccessDeniedError`.

        This caller check is a **misuse guard, not a security boundary or sandbox.** It
        reads the calling frame's ``__name__`` global, which any Python code can set
        (for example ``exec(code, {"__name__": "nova.ai.providers.x"})``), so it only
        catches honest mistakes, such as UI or core code calling this by accident.
        Enforcement for NOVA's own code is the static architecture tests.
        """
        frame = inspect.currentframe()
        caller = frame.f_back if frame is not None else None
        module = str(caller.f_globals.get("__name__", "")) if caller is not None else ""
        del frame, caller  # avoid reference cycles through frames
        if not _is_approved_caller(module):
            logger.warning(
                "Blocked attempt to reveal secret '%s' from module '%s'",
                self._secret_id,
                module or "?",
            )
            raise SecretAccessDeniedError(
                f"Module '{module or '?'}' is not allowed to read secret '{self._secret_id}'",
                detail="only AI provider adapters (nova.ai.providers) may reveal secrets",
            )
        logger.debug("Secret '%s' revealed for an authenticated request", self._secret_id)
        return _VAULT.get(self)

    def __repr__(self) -> str:
        return f"SecretValue({self._secret_id!r}, {MASKED!r})"

    def __str__(self) -> str:
        return MASKED

    def __format__(self, format_spec: str) -> str:
        return MASKED

    def __reduce__(self) -> NoReturn:
        raise TypeError("SecretValue cannot be pickled or serialized")

    def __bool__(self) -> bool:
        return _VAULT.length(self) > 0


class SecretIndex(Protocol):
    """Where secret *names* (never values) are recorded. Implemented by Storage."""

    def record_secret(self, secret_id: str) -> None: ...
    def remove_secret(self, secret_id: str) -> None: ...


class SecretStore(Protocol):
    @property
    def available(self) -> bool: ...
    @property
    def backend_name(self) -> str: ...
    @property
    def unavailable_reason(self) -> str: ...
    def get(self, secret_id: str) -> SecretValue | None: ...
    def set(self, secret_id: str, value: str) -> None: ...
    def delete(self, secret_id: str) -> bool: ...
    def has(self, secret_id: str) -> bool: ...
    def sign(self, purpose: str, data: bytes) -> bytes: ...
    def verify(self, purpose: str, data: bytes, signature: bytes) -> bool: ...
    def read_marker(self, name: str) -> str | None: ...
    def write_marker(self, name: str, value: str) -> None: ...


# ------------------------------------------------------------------ validation


def validate_secret_id(secret_id: str) -> None:
    if len(secret_id) > _MAX_SECRET_ID_LENGTH or not _SECRET_ID_RE.match(secret_id):
        raise SecretStoreError(
            "Invalid secret name",
            detail="use lowercase letters, digits, '.', '_', '-' and '/' (e.g. provider/name)",
        )
    if secret_id.startswith(RESERVED_PREFIX):
        raise SecretStoreError(
            "This secret name is reserved for NOVA's own use",
            detail=f"names starting with '{RESERVED_PREFIX}' cannot be read or changed",
        )


def validate_secret_value(value: str) -> None:
    if not value or not value.strip():
        raise SecretStoreError("Secret value must not be empty")
    if value != value.strip() or any(ord(c) < 32 for c in value):
        raise SecretStoreError(
            "Secret value contains spaces or control characters at the edges or inside",
            detail="check for an accidental line break or space when pasting",
        )
    if len(value.encode("utf-16-le")) > MAX_SECRET_BYTES:
        raise SecretStoreError(
            "Secret value is too long for Windows Credential Manager",
            detail=f"maximum {MAX_SECRET_BYTES // 2} characters",
        )


def backend_class_name(backend: object) -> str:
    cls = type(backend)
    return f"{cls.__module__}.{cls.__qualname__}"


def is_approved_backend(backend: object) -> bool:
    """Approved-backend list: only the exact Windows Credential Manager backend, on Windows."""
    return sys.platform == "win32" and backend_class_name(backend) == APPROVED_BACKEND


# ------------------------------------------------------------------ stores


class KeyringSecretStore:
    """Secret store over a verified keyring backend."""

    def __init__(
        self,
        backend: KeyringBackend,
        *,
        index: SecretIndex | None = None,
        redactor: Redactor = REDACTOR,
    ) -> None:
        self._backend = backend
        self._index = index
        self._redactor = redactor

    @property
    def available(self) -> bool:
        return True

    def __reduce__(self) -> NoReturn:
        raise TypeError("the secret store cannot be pickled or serialized")

    def __repr__(self) -> str:
        return f"KeyringSecretStore(backend={self.backend_name!r})"

    @property
    def backend_name(self) -> str:
        return backend_class_name(self._backend)

    @property
    def unavailable_reason(self) -> str:
        return ""

    @staticmethod
    def _service(secret_id: str) -> str:
        return f"{SERVICE_PREFIX}/{secret_id}"

    def _error(self, action: str, secret_id: str, exc: Exception, value: str = "") -> NoReturn:
        detail = self._redactor.redact(f"{type(exc).__name__}: {exc}")
        if value:
            detail = detail.replace(value, "[REDACTED]")
        raise SecretStoreError(f"Could not {action} secret '{secret_id}'", detail=detail) from None

    def get(self, secret_id: str) -> SecretValue | None:
        validate_secret_id(secret_id)
        try:
            value = self._backend.get_password(self._service(secret_id), ACCOUNT_NAME)
        except Exception as exc:  # backend errors vary by platform
            self._error("read", secret_id, exc)
        if value is None:
            return None
        self._redactor.register(value, secret_id)
        return SecretValue(secret_id, value)

    def set(self, secret_id: str, value: str) -> None:
        validate_secret_id(secret_id)
        validate_secret_value(value)
        self._redactor.register(value, secret_id)  # before any call that might echo it
        try:
            self._backend.set_password(  # pyright: ignore[reportUnknownMemberType]
                self._service(secret_id), ACCOUNT_NAME, value
            )
        except Exception as exc:
            self._error("save", secret_id, exc, value)
        if self._index is not None:
            try:
                self._index.record_secret(secret_id)
            except Exception:  # the secret is saved; only the name list is out of date
                logger.warning("Saved secret '%s' but could not update the index", secret_id)
        logger.info("Secret '%s' saved to %s", secret_id, self.backend_name)

    def delete(self, secret_id: str) -> bool:
        validate_secret_id(secret_id)
        existing = self.get(secret_id)
        if existing is None:
            if self._index is not None:
                self._index.remove_secret(secret_id)
            return False
        try:
            self._backend.delete_password(self._service(secret_id), ACCOUNT_NAME)
        except Exception as exc:
            self._error("delete", secret_id, exc)
        if self._index is not None:
            self._index.remove_secret(secret_id)
        logger.info("Secret '%s' deleted", secret_id)
        return True

    def has(self, secret_id: str) -> bool:
        return self.get(secret_id) is not None

    # ------------------------------------------------------------- integrity signing

    def _read_internal(self, name: str) -> str | None:
        return self._backend.get_password(self._service(name), ACCOUNT_NAME)

    def _signing_key(self, *, create: bool) -> bytes | None:
        """The HMAC key, read fresh from Credential Manager on every use.

        Reading it each time means a deleted or replaced key takes effect at once (every
        stored signature then fails), and no long-lived copy stays in memory.
        """
        text = self._read_internal(_SIGNING_KEY_ID)
        if text is None and create:
            new = token_bytes(32).hex()
            self._redactor.register(new, "integrity key")
            self._backend.set_password(  # pyright: ignore[reportUnknownMemberType]
                self._service(_SIGNING_KEY_ID), ACCOUNT_NAME, new
            )
            logger.info("Created the integrity signing key in %s", self.backend_name)
            text = self._read_internal(_SIGNING_KEY_ID)
        if text is None:
            return None
        self._redactor.register(text, "integrity key")
        if not _SIGNING_KEY_RE.match(text):
            raise SecretStoreError("The integrity signing key in Credential Manager is damaged")
        return bytes.fromhex(text)

    def sign(self, purpose: str, data: bytes) -> bytes:
        """HMAC-SHA256 of ``signing_message(purpose, data)``; creates the key on first use."""
        check_purpose(purpose)
        try:
            key = self._signing_key(create=True)
        except SecretStoreError:
            raise
        except Exception as exc:
            self._error("use", "integrity key", exc)
        if key is None:  # pragma: no cover - the backend lost the key it just saved
            raise SecretStoreError("The integrity signing key could not be created")
        return hmac.new(key, signing_message(purpose, data), hashlib.sha256).digest()

    def verify(self, purpose: str, data: bytes, signature: bytes) -> bool:
        """True only for a valid signature for this purpose; False on any failure."""
        check_purpose(purpose)
        if len(signature) != SIGNATURE_BYTES:
            return False
        try:
            key = self._signing_key(create=False)
        except Exception as exc:  # unreadable or damaged key: fail closed
            logger.warning("Integrity check failed closed (%s)", type(exc).__name__)
            return False
        if key is None:
            return False
        expected = hmac.new(key, signing_message(purpose, data), hashlib.sha256).digest()
        return hmac.compare_digest(expected, bytes(signature))

    def read_marker(self, name: str) -> str | None:
        check_marker(name)
        try:
            return self._read_internal(_MARKER_PREFIX + name)
        except Exception as exc:
            self._error("read", f"marker {name}", exc)

    def write_marker(self, name: str, value: str) -> None:
        check_marker(name, value)
        try:
            self._backend.set_password(  # pyright: ignore[reportUnknownMemberType]
                self._service(_MARKER_PREFIX + name), ACCOUNT_NAME, value
            )
        except Exception as exc:
            self._error("save", f"marker {name}", exc)


class UnavailableSecretStore:
    """Used when no secure backend exists. Every operation refuses; nothing is ever saved."""

    def __init__(self, reason: str, backend_name: str = "none") -> None:
        self._reason = reason
        self._backend_name = backend_name

    @property
    def available(self) -> bool:
        return False

    @property
    def backend_name(self) -> str:
        return self._backend_name

    @property
    def unavailable_reason(self) -> str:
        return self._reason

    def _refuse(self) -> NoReturn:
        raise SecretStoreUnavailableError(
            "Secure secret storage is unavailable; secrets cannot be read or saved",
            detail=self._reason,
        )

    def get(self, secret_id: str) -> SecretValue | None:
        self._refuse()

    def set(self, secret_id: str, value: str) -> None:
        self._refuse()

    def delete(self, secret_id: str) -> bool:
        self._refuse()

    def has(self, secret_id: str) -> bool:
        self._refuse()

    def sign(self, purpose: str, data: bytes) -> bytes:
        check_purpose(purpose)
        self._refuse()

    def verify(self, purpose: str, data: bytes, signature: bytes) -> bool:
        check_purpose(purpose)
        return False  # fail closed: nothing verifies without Credential Manager

    def read_marker(self, name: str) -> str | None:
        check_marker(name)
        self._refuse()

    def write_marker(self, name: str, value: str) -> None:
        check_marker(name, value)
        self._refuse()


def _default_backend() -> KeyringBackend:
    import keyring

    return keyring.get_keyring()


def open_secret_store(
    *,
    index: SecretIndex | None = None,
    backend_factory: Callable[[], KeyringBackend] = _default_backend,
    approve: Callable[[object], bool] = is_approved_backend,
    redactor: Redactor = REDACTOR,
) -> SecretStore:
    """Open the secure store, or an UnavailableSecretStore explaining why it cannot be used."""
    try:
        backend = backend_factory()
    except Exception as exc:
        reason = f"keyring could not load a backend ({type(exc).__name__})"
        logger.error("Secure secret storage unavailable: %s", reason)
        return UnavailableSecretStore(reason)

    name = backend_class_name(backend)
    if not approve(backend):
        if sys.platform != "win32":
            reason = "NOVA stores secrets only in Windows Credential Manager (not on this OS)"
        else:
            reason = (
                f"refusing keyring backend '{name}'; only Windows Credential Manager is allowed"
            )
        logger.error("Secure secret storage unavailable: %s", reason)
        return UnavailableSecretStore(reason, backend_name=name)

    if name == APPROVED_BACKEND:  # pragma: no cover - Windows only
        # Keep secrets on this PC: never roam with an enterprise/domain profile.
        backend.persist = "local machine"  # pyright: ignore[reportAttributeAccessIssue]
    return KeyringSecretStore(backend, index=index, redactor=redactor)
