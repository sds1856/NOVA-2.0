"""Secret-masking engine used by logging, error reporting, storage and diagnostics.

Three layers, applied in this order:

1. **Known values**: every secret loaded from the secret store is registered here and
   replaced by ``[REDACTED:<secret name>]`` wherever it appears.
2. **Key-shaped tokens**: common API-key and token formats.
3. **Context patterns**: ``Authorization`` headers, ``Bearer`` tokens, ``password=``-style
   pairs, credentials inside URLs and private-key blocks.

The output is ASCII-only markers, so it is safe on any Windows console code page.
"""

from __future__ import annotations

import re
import threading
from re import Pattern

MASK = "[REDACTED]"
MIN_KNOWN_SECRET_LENGTH = 8  # shorter values would cause false matches in ordinary text

# Common vendor key formats (prefix + long random body). Deliberately provider-agnostic.
_TOKEN_SHAPES: tuple[Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"\bsk-[A-Za-z0-9_\-]{16,}",
        r"\bgsk_[A-Za-z0-9]{16,}",
        r"\bAIza[0-9A-Za-z_\-]{30,}",
        r"\bgh[pousr]_[A-Za-z0-9]{30,}",
        r"\bgithub_pat_[A-Za-z0-9_]{20,}",
        r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
        r"\bAKIA[0-9A-Z]{16}\b",
        r"\bhf_[A-Za-z0-9]{30,}",
        r"\bcsk-[A-Za-z0-9]{20,}",
        r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",  # JWT
    )
)

_PRIVATE_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api-key|x-goog-api-key)"
    r"(\s*[:=]\s*)((?:bearer|basic|token)\s+)?([^\s,;'\"]+)"
)
_BEARER = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=\-]{8,})")
# Name must END with a sensitive word, so "max_tokens" or "token_count" are left alone.
_KEY_VALUE = re.compile(
    r"(?i)(\b[\w.\-]*(?:api[_\-]?key|apikey|secret|token|password|passwd|pwd|credential"
    r"|private[_\-]?key|access[_\-]?key)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&}\]]{3,})"
)
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@")
_URL_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:key|api[_\-]?key|token|access_token|secret|password|sig|signature)=)"
    r"([^&\s#]+)"
)


class Redactor:
    """Thread-safe secret masker. One shared instance, :data:`REDACTOR`, is used app-wide."""

    def __init__(self) -> None:
        # Reentrant on purpose: redact() runs inside logging, and a garbage-collection
        # finalizer (e.g. asyncio's "task was destroyed" report) can log - and so call
        # redact() again - on the same thread while this lock is held. A plain Lock would
        # deadlock there.
        self._lock = threading.RLock()
        self._known: dict[str, str] = {}
        self._known_re: Pattern[str] | None = None

    def register(self, value: str, label: str) -> None:
        """Mask this exact value from now on. Very short values are ignored (see constant)."""
        if len(value) < MIN_KNOWN_SECRET_LENGTH:
            return
        with self._lock:
            self._known[value] = label
            self._rebuild()

    def unregister(self, value: str) -> None:
        with self._lock:
            if self._known.pop(value, None) is not None:
                self._rebuild()

    def clear(self) -> None:
        with self._lock:
            self._known.clear()
            self._known_re = None

    def _rebuild(self) -> None:
        if not self._known:
            self._known_re = None
            return
        # Longest first, so a secret that contains another secret is masked whole.
        alternatives = sorted(self._known, key=len, reverse=True)
        self._known_re = re.compile("|".join(re.escape(v) for v in alternatives))

    def contains_secret(self, text: str) -> bool:
        """True if text holds a registered secret or a key-shaped token."""
        with self._lock:
            known_re = self._known_re
        if known_re is not None and known_re.search(text):
            return True
        return any(p.search(text) for p in _TOKEN_SHAPES) or bool(_PRIVATE_KEY_BLOCK.search(text))

    def redact(self, text: str) -> str:
        if not text:
            return text
        with self._lock:
            known_re = self._known_re
            known = dict(self._known)
        if known_re is not None:
            text = known_re.sub(lambda m: f"[REDACTED:{known[m.group(0)]}]", text)
        text = _PRIVATE_KEY_BLOCK.sub(MASK, text)
        for pattern in _TOKEN_SHAPES:
            text = pattern.sub(MASK, text)
        text = _AUTH_HEADER.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}{MASK}", text)
        text = _BEARER.sub(lambda m: f"{m.group(1)}{MASK}", text)
        text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}{m.group(2)}:{MASK}@", text)
        text = _URL_QUERY_SECRET.sub(lambda m: f"{m.group(1)}{MASK}", text)
        return _KEY_VALUE.sub(lambda m: f"{m.group(1)}{MASK}", text)


REDACTOR = Redactor()
"""The application-wide redactor."""
