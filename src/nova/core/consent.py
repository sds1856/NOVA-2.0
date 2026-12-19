"""The Permission Broker (F1, ADR-0010): denied by default, explicit consent, audited.

* **Denied by default.** Every sensitive permission is denied until the user approves a
  :class:`ConsentRequest` in NOVA's own window, through a :class:`PromptBridge` that the
  UI provides. No bridge, a timeout, a headless or unattended run: denied.
* **Nothing else grants.** Not config, environment, command line, database rows without
  a valid signature, module manifests, model output or other untrusted text. The only
  input that can turn into a grant is the bridge's answer to a prompt NOVA raised itself.
* **Audit first.** Every decision and every use of a stored grant is written to the
  Audit Log *before* the permission is used. If that write fails, the permission is not
  used and the caller gets a visible reason.
* **Durations.** "once" (this request only) and "this session" (memory only) are never
  written to the database, so they cannot be replayed after a restart. "Until revoked"
  and "until a date" are stored, signed (``consent.grant.v1``) together with the grant
  epoch, and offered only when Credential Manager can sign (fail closed).
* **Epoch.** A counter kept in Credential Manager, signed (``consent.epoch.v1``). It
  increases on every revocation, "Revoke all", reset and restore; the remaining grants are
  re-signed. A row from before (an old backup, a re-inserted revoked grant) carries an old
  epoch and is rejected and audited.
* **Suspension.** If the Audit Log fails verification, stored grants are suspended until
  the user has seen the problem (:meth:`PermissionBroker.acknowledge_audit_problem`).

Limits (ADR-0010 section 6): in-process checks are misuse guards. They stop honest
mistakes, AI output, data and casual tampering from granting permissions; they cannot
stop malicious code running as the same Windows user.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from nova.core.actions import RiskLevel
from nova.core.audit import AuditLog, AuditState, AuditWriteError
from nova.core.errors import NovaError, StorageError
from nova.core.integrity import (
    MARKER_CONSENT_EPOCH,
    PURPOSE_CONSENT_EPOCH,
    PURPOSE_CONSENT_GRANT,
    Signer,
    marker_name,
)
from nova.core.migrations import utc_now
from nova.core.storage import GrantRow, Storage

logger = logging.getLogger("nova.core.consent")

MAX_SCOPE_CHARS = 200
MAX_REASON_CHARS = 500
DEFAULT_PROMPT_TIMEOUT_S = 120.0


class Duration(StrEnum):
    ONCE = "once"
    SESSION = "session"
    UNTIL_REVOKED = "until_revoked"
    UNTIL_DATE = "until_date"


PERSISTENT = frozenset({Duration.UNTIL_REVOKED, Duration.UNTIL_DATE})


@dataclass(frozen=True, slots=True)
class PermissionSpec:
    requesters: frozenset[str]
    until_revoked: bool = True  # may it be granted "until revoked"?


# ADR-0010 section 1. Only `network.host` is requested in M8 (model downloads).
PERMISSIONS: dict[str, PermissionSpec] = {
    "microphone": PermissionSpec(frozenset({"voice"})),
    "screen": PermissionSpec(frozenset({"vision"}), until_revoked=False),
    "filesystem.read": PermissionSpec(frozenset({"skills"})),
    "filesystem.write": PermissionSpec(frozenset({"skills"})),
    "pc_control.apps": PermissionSpec(frozenset({"skills"})),
    "pc_control.windows": PermissionSpec(frozenset({"skills"})),
    "pc_control.input": PermissionSpec(frozenset({"skills"}), until_revoked=False),
    "clipboard.read": PermissionSpec(frozenset({"skills"}), until_revoked=False),
    "network.host": PermissionSpec(frozenset({"models", "ai_setup"})),
    "memory.sensitive": PermissionSpec(frozenset({"memory"})),
}
# Secrets are not a permission at all (ADR-0010 section 2): no request can name them.
NEVER_GRANTABLE = frozenset({"secrets", "secret", "credentials", "keys"})


class ConsentError(NovaError):
    """A malformed consent request (a programming error, not a user decision)."""


@dataclass(frozen=True, slots=True)
class ConsentRequest:
    permission: str
    scope: str
    reason: str
    requester: str
    risk: RiskLevel = RiskLevel.SENSITIVE
    preview: str = ""
    unattended: bool = False  # automation with nobody watching: always denied
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class PromptAnswer:
    """What the user chose in NOVA's consent dialog."""

    approved: bool
    duration: Duration = Duration.ONCE
    expires_at: str | None = None  # ISO UTC, for UNTIL_DATE


class PromptBridge(Protocol):
    """The UI side: shows the request in NOVA's own window and returns the user's choice.

    Returns None when it cannot show the request (no window, screen locked). The broker
    passes only the durations allowed for this request; any other answer is refused.
    """

    async def ask(
        self, request: ConsentRequest, durations: tuple[Duration, ...]
    ) -> PromptAnswer | None: ...


@dataclass(frozen=True, slots=True)
class Grant:
    grant_id: str
    permission: str
    scope: str
    requester: str
    duration: Duration
    granted_at: str
    expires_at: str | None = None


@dataclass(frozen=True, slots=True)
class ConsentDecision:
    allowed: bool
    message: str
    grant: Grant | None = None
    audit_id: int | None = None


@dataclass(frozen=True, slots=True)
class ConsentStatus:
    persistent_available: bool  # Credential Manager can sign grants
    epoch_ok: bool
    suspended: bool  # stored grants suspended after an audit-chain failure
    audit_state: str
    active_grants: int
    ignored_rows: int  # stored rows that failed verification or carry an old epoch

    def summary(self) -> str:
        parts = [f"{self.active_grants} active grant(s)"]
        if not self.persistent_available:
            parts.append("grants are not saved (no Credential Manager)")
        if not self.epoch_ok:
            parts.append("grant counter damaged: saved grants ignored")
        if self.suspended:
            parts.append("saved grants SUSPENDED (activity log problem)")
        if self.ignored_rows:
            parts.append(f"{self.ignored_rows} invalid saved grant(s) ignored")
        return "Permissions: " + "; ".join(parts)


def _grant_message(row: GrantRow, epoch: int) -> bytes:
    payload = [
        row.grant_id, row.permission, row.scope, row.requester, row.duration,
        row.expires_at or "", row.granted_at, epoch,
    ]  # fmt: skip
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _parse_time(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


class PermissionBroker:
    """Decides every sensitive permission. Runs on the kernel's event loop."""

    def __init__(
        self,
        storage: Storage,
        signer: Signer,
        audit: AuditLog,
        *,
        bridge: PromptBridge | None = None,
        prompt_timeout_s: float = DEFAULT_PROMPT_TIMEOUT_S,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._storage = storage
        self._signer = signer
        self._audit = audit
        install_id = storage.get_meta("install_id")
        if install_id is None:  # every migrated database has one (schema v1 seed)
            raise ValueError("the database has no install id")
        self._marker = marker_name(MARKER_CONSENT_EPOCH, install_id)
        self._bridge = bridge
        self._timeout = prompt_timeout_s
        self._clock = clock
        self._session: dict[str, Grant] = {}
        self._suspended = False
        self._reported_rows: set[tuple[str, str]] = set()
        self._listeners: list[Callable[[Grant], None]] = []
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------ setup

    def set_bridge(self, bridge: PromptBridge | None) -> None:
        self._bridge = bridge

    def add_revocation_listener(self, callback: Callable[[Grant], None]) -> None:
        """Called at once for every revoked grant (close streams, cancel dependants)."""
        self._listeners.append(callback)

    def check_audit_chain(self) -> AuditState:
        """Verify the Audit Log; on tampering, suspend stored grants (ADR-0010 section 3)."""
        result = self._audit.check_chain()
        if result.state is AuditState.TAMPERED and not self._suspended:
            self._suspended = True
            logger.error("Activity log check failed (%s); saved grants suspended", result.problem)
        return result.state

    def acknowledge_audit_problem(self) -> None:
        """The user has seen the problem in Settings > Activity log."""
        if self._suspended:
            self._suspended = False
            self._audit_quietly("consent.unsuspend", "stored grants", "acknowledged", "done")

    # ------------------------------------------------------------ epoch

    @property
    def persistent_available(self) -> bool:
        return self._signer.available and self._epoch() is not None

    def _epoch(self) -> int | None:
        """The current grant epoch, or None if it cannot be trusted (fail closed)."""
        if not self._signer.available:
            return None
        try:
            value = self._signer.read_marker(self._marker)
        except Exception:
            return None
        if value is None:
            return 0  # a fresh installation: no grant was ever stored
        number, _, signature = value.partition(":")
        if not number.isdigit():
            return None
        try:
            sig = bytes.fromhex(signature)
        except ValueError:
            return None
        if not self._signer.verify(PURPOSE_CONSENT_EPOCH, number.encode("ascii"), sig):
            return None
        return int(number)

    def _advance_epoch(self) -> int | None:
        """Increase the epoch and re-sign the grants that remain. None if impossible."""
        if not self._signer.available:
            return None
        current = self._epoch()
        new = (current if current is not None else self._highest_seen_epoch()) + 1
        try:
            sig = self._signer.sign(PURPOSE_CONSENT_EPOCH, str(new).encode("ascii"))
            self._signer.write_marker(self._marker, f"{new}:{sig.hex()}")
        except Exception as exc:
            logger.error("Grant counter could not be advanced (%s)", type(exc).__name__)
            return None
        if current is not None:
            self._resign_valid(current, new)
        return new

    def _highest_seen_epoch(self) -> int:
        try:
            return max((r.epoch for r in self._storage.grant_rows()), default=0)
        except StorageError:
            return 0

    def _resign_valid(self, old: int, new: int) -> None:
        updates: dict[str, tuple[int, str]] = {}
        try:
            for row in self._storage.grant_rows():
                if self._row_valid(row, old):
                    sig = self._signer.sign(PURPOSE_CONSENT_GRANT, _grant_message(row, new))
                    updates[row.grant_id] = (new, sig.hex())
            self._storage.resign_grants(updates)
        except Exception as exc:  # remaining grants stay on the old epoch: invalid, safe
            logger.error("Remaining grants could not be re-signed (%s)", type(exc).__name__)

    # ------------------------------------------------------------ stored grants

    def _row_valid(self, row: GrantRow, epoch: int) -> bool:
        if row.epoch != epoch or row.duration not in PERSISTENT:
            return False
        try:
            signature = bytes.fromhex(row.signature)
        except ValueError:
            return False
        return self._signer.verify(PURPOSE_CONSENT_GRANT, _grant_message(row, epoch), signature)

    def _expired(self, expires_at: str | None) -> bool:
        if expires_at is None:
            return False
        moment = _parse_time(expires_at)
        return moment is None or moment <= self._clock()

    def _stored_grants(self) -> tuple[list[Grant], int]:
        """Valid, unexpired stored grants, and how many rows were ignored."""
        epoch = self._epoch()
        try:
            rows = self._storage.grant_rows()
        except StorageError:
            return [], 0
        valid: list[Grant] = []
        ignored = 0
        for row in rows:
            if epoch is None or not self._row_valid(row, epoch):
                ignored += 1
                self._report_invalid(row, "old epoch" if epoch is not None else "unverifiable")
                continue
            if row.duration == Duration.UNTIL_DATE and self._expired(row.expires_at):
                continue
            valid.append(
                Grant(
                    row.grant_id, row.permission, row.scope, row.requester,
                    Duration(row.duration), row.granted_at, row.expires_at,
                )
            )  # fmt: skip
        return valid, ignored

    def _report_invalid(self, row: GrantRow, why: str) -> None:
        key = (row.grant_id, row.signature)
        if key in self._reported_rows:
            return
        self._reported_rows.add(key)
        logger.warning("Ignoring a saved grant that failed verification (%s)", why)
        self._audit_quietly(
            "consent.invalid_row", f"{row.permission} {row.scope}"[:120], "ignored", "rejected"
        )

    def grants(self) -> list[Grant]:
        """Every grant in force now (session and stored), for Settings > Permissions."""
        stored, _ = ([], 0) if self._suspended else self._stored_grants()
        return [*self._session.values(), *stored]

    def status(self) -> ConsentStatus:
        stored, ignored = self._stored_grants()
        return ConsentStatus(
            persistent_available=self._signer.available,
            epoch_ok=self._epoch() is not None if self._signer.available else True,
            suspended=self._suspended,
            audit_state=self._audit.check_chain().state.value,
            active_grants=len(self._session) + (0 if self._suspended else len(stored)),
            ignored_rows=ignored,
        )

    # ------------------------------------------------------------ requests

    def _validate(self, request: ConsentRequest) -> None:
        if request.permission in NEVER_GRANTABLE:
            raise ConsentError("Secrets are never a grantable permission")
        spec = PERMISSIONS.get(request.permission)
        if spec is None:
            raise ConsentError(f"Unknown permission {request.permission[:40]!r}")
        if request.requester not in spec.requesters:
            raise ConsentError(f"{request.requester[:30]!r} may not request {request.permission!r}")
        scope = request.scope.strip()
        any_microphone = request.permission == "microphone" and scope == "any"
        too_wide = not scope or len(scope) > MAX_SCOPE_CHARS or scope in {"*", "any", "all"}
        if too_wide and not any_microphone:
            raise ConsentError("A consent request needs one narrow scope")
        if not request.reason.strip() or len(request.reason) > MAX_REASON_CHARS:
            raise ConsentError("A consent request needs a short, plain reason")

    def allowed_durations(self, request: ConsentRequest) -> tuple[Duration, ...]:
        durations = [Duration.ONCE, Duration.SESSION]
        spec = PERMISSIONS[request.permission]
        if self.persistent_available:
            if spec.until_revoked and request.risk < RiskLevel.DESTRUCTIVE:
                durations.append(Duration.UNTIL_REVOKED)
            durations.append(Duration.UNTIL_DATE)
        return tuple(durations)

    def _find(self, request: ConsentRequest) -> Grant | None:
        def matches(grant: Grant) -> bool:
            return (
                grant.permission == request.permission
                and grant.scope == request.scope.strip()
                and grant.requester == request.requester
            )

        for grant in self._session.values():
            if matches(grant):
                return grant
        if self._suspended:
            return None
        stored, _ = self._stored_grants()
        return next((g for g in stored if matches(g)), None)

    async def request(self, request: ConsentRequest) -> ConsentDecision:
        """Decide one request. Never raises for a user decision; malformed requests raise."""
        self._validate(request)
        async with self._lock:
            return await self._decide(request)

    async def _decide(self, request: ConsentRequest) -> ConsentDecision:
        target = f"{request.permission} {request.scope.strip()}"
        existing = self._find(request)
        if existing is not None:
            audit_id = self._audit_or_none(
                request, "consent.use", target, "granted", f"grant_{existing.duration}"
            )
            if audit_id is None:
                return self._audit_failed()
            return ConsentDecision(True, "Allowed by your earlier choice", existing, audit_id)

        if request.unattended or self._bridge is None:
            why = "unattended" if request.unattended else "no_window"
            self._audit_or_none(request, "consent.request", target, "denied", why)
            return ConsentDecision(False, "Denied: NOVA could not ask you in its window")

        durations = self.allowed_durations(request)
        try:
            answer = await asyncio.wait_for(
                self._bridge.ask(request, durations), timeout=self._timeout
            )
        except TimeoutError:
            answer = None
            outcome = "timeout"
        except Exception as exc:
            logger.error("Consent prompt failed (%s)", type(exc).__name__)
            answer = None
            outcome = "prompt_failed"
        else:
            outcome = "no_window" if answer is None else "answered"

        if answer is None or not answer.approved:
            reason = outcome if answer is None else "user"
            self._audit_or_none(request, "consent.request", target, "denied", reason)
            return ConsentDecision(False, "Denied")

        duration = answer.duration
        expires_at = answer.expires_at
        if duration not in durations or (duration == Duration.UNTIL_DATE) != (
            expires_at is not None
        ):
            self._audit_or_none(request, "consent.request", target, "denied", "invalid_answer")
            return ConsentDecision(False, "Denied: the answer was not one NOVA offered")
        if expires_at is not None:
            moment = _parse_time(expires_at)
            if moment is None or moment <= self._clock():
                self._audit_or_none(request, "consent.request", target, "denied", "invalid_date")
                return ConsentDecision(False, "Denied: the end date is not in the future")
            expires_at = moment.astimezone(UTC).isoformat(timespec="seconds")

        audit_id = self._audit_or_none(
            request, "consent.request", target, "granted", f"grant_{duration}"
        )
        if audit_id is None:
            return self._audit_failed()

        grant = Grant(
            uuid.uuid4().hex, request.permission, request.scope.strip(), request.requester,
            duration, utc_now(), expires_at,
        )  # fmt: skip
        if duration == Duration.SESSION:
            self._session[grant.grant_id] = grant
        elif duration in PERSISTENT and not self._store(grant):
            self._audit_quietly("consent.store", target, "granted", "not_saved")
            return ConsentDecision(
                True, "Allowed this time; your choice could not be saved", grant, audit_id
            )
        return ConsentDecision(True, "Allowed", grant, audit_id)

    def _store(self, grant: Grant) -> bool:
        epoch = self._epoch()
        if epoch is None:
            return False
        row = GrantRow(
            grant.grant_id, grant.permission, grant.scope, grant.requester,
            grant.duration.value, grant.expires_at, grant.granted_at, epoch, "",
        )  # fmt: skip
        try:
            signature = self._signer.sign(PURPOSE_CONSENT_GRANT, _grant_message(row, epoch))
            self._storage.insert_grant(
                GrantRow(
                    row.grant_id, row.permission, row.scope, row.requester, row.duration,
                    row.expires_at, row.granted_at, epoch, signature.hex(),
                )
            )  # fmt: skip
        except Exception as exc:
            logger.error("Grant could not be saved (%s)", type(exc).__name__)
            return False
        return True

    # ------------------------------------------------------------ revocation

    async def revoke(self, grant_id: str) -> bool:
        """Revoke one grant at once. Revocation is never blocked by an audit failure."""
        async with self._lock:
            grant = self._session.pop(grant_id, None)
            if grant is None:
                grant = next((g for g in self._stored_grants()[0] if g.grant_id == grant_id), None)
                if grant is None:
                    return False
                self._storage.delete_grant(grant_id)
                self._advance_epoch()
            self._audit_quietly(
                "consent.revoke", f"{grant.permission} {grant.scope}", "revoked", "done"
            )
            self._notify(grant)
            return True

    async def revoke_all(self, *, reason: str = "revoke_all") -> int:
        """ "Revoke all", a NOVA reset, or a restored backup: no grant survives."""
        async with self._lock:
            revoked = [*self._session.values(), *self._stored_grants()[0]]
            self._session.clear()
            try:
                self._storage.delete_all_grants()
            except StorageError as exc:
                logger.error("Saved grants could not be deleted (%s)", exc.message)
            self._advance_epoch()
            self._audit_quietly("consent.revoke_all", reason, "revoked", f"count_{len(revoked)}")
            for grant in revoked:
                self._notify(grant)
            return len(revoked)

    async def on_restore(self) -> int:
        """After a backup restore: start with no grants (old rows are never trusted)."""
        return await self.revoke_all(reason="restore")

    async def reset(self) -> int:
        return await self.revoke_all(reason="reset")

    def _notify(self, grant: Grant) -> None:
        for callback in list(self._listeners):
            try:
                callback(grant)
            except Exception as exc:
                logger.error("Revocation listener failed (%s)", type(exc).__name__)

    # ------------------------------------------------------------ audit helpers

    def _audit_or_none(
        self, request: ConsentRequest, action: str, target: str, decision: str, outcome: str
    ) -> int | None:
        try:
            entry = self._audit.record(
                actor="user" if decision == "granted" else "system",
                action=action,
                target=f"{request.requester}: {target}",
                decision=decision,
                outcome=outcome.replace(" ", "_"),
                correlation_id=request.correlation_id,
            )
        except AuditWriteError:
            return None
        return entry.id

    def _audit_quietly(self, action: str, target: str, decision: str, outcome: str) -> None:
        try:
            self._audit.record(
                actor="system", action=action, target=target, decision=decision, outcome=outcome
            )
        except AuditWriteError:
            logger.error("Activity log entry %s could not be written", action)

    @staticmethod
    def _audit_failed() -> ConsentDecision:
        return ConsentDecision(
            False,
            "Not allowed: NOVA could not record this in its activity log, so the "
            "permission was not used",
        )
