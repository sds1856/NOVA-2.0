"""The Audit Log (F2, ADR-0010): an append-only, chained record of permission decisions.

* **Chain.** Each row's MAC covers the row's own id and fields and the previous row's MAC.
  With Windows Credential Manager the MAC is an HMAC made inside the secret store
  (purpose ``audit.chain.v1``): the chain is *keyed*. Without it, the MAC is a plain
  SHA-256 and the chain is *unkeyed*, which detects accidents but not deliberate edits;
  Settings and ``--diagnose`` say so.
* **Anchor.** After each keyed write, the newest row's id and MAC are saved in Credential
  Manager (outside the database), so deleting the newest rows or restoring an older
  database copy is detected.
* **Downgrade.** An unkeyed row after a keyed one is treated as tampering.
* **Retention.** Old rows are deleted in the same transaction as a keyed ``audit.prune``
  row that states the first row kept. A missing start of the chain without such a record
  is reported.
* **Failures.** :meth:`AuditLog.record` raises :class:`AuditWriteError` when the entry
  cannot be written (database error, disk full, signing unavailable in keyed mode). The
  Permission Broker then does not use the permission (ADR-0010 section 3).

Contents: time, correlation id, actor, action, a short redacted target, decision and
outcome. Never message text, secrets or OCR text.

Limits (ADR-0010 section 6): this detects tampering with NOVA's data; code running as the
same Windows user can obtain the key and rewrite the chain.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from nova.core.errors import NovaError, StorageError
from nova.core.integrity import MARKER_AUDIT_HEAD, PURPOSE_AUDIT_CHAIN, Signer, marker_name
from nova.core.migrations import utc_now
from nova.core.redaction import REDACTOR, Redactor
from nova.core.storage import AuditRow, Storage

logger = logging.getLogger("nova.core.audit")

ACTORS = frozenset({"user", "brain", "skill", "workflow", "system"})
_TOKEN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
MAX_TARGET_CHARS = 200
EXPORT_FORMAT = "nova-audit-export-v1"
PRUNE_ACTION = "audit.prune"
_UNKEYED_DOMAIN = b"nova.audit.unkeyed.v1\0"
_PAGE = 500


class AuditWriteError(NovaError):
    """The audit entry could not be written; the action that needed it must not happen."""


class ChainMode(StrEnum):
    KEYED = "keyed"
    UNKEYED = "unkeyed"


class AuditState(StrEnum):
    EMPTY = "empty"  # no entries yet
    OK = "ok"  # every row checked and the anchor matches
    UNVERIFIABLE = "unverifiable"  # keyed rows exist but the key cannot be used now
    TAMPERED = "tampered"  # a row, the order, the start or the newest rows changed


@dataclass(frozen=True, slots=True)
class AuditVerification:
    state: AuditState
    checked: int
    mode: str  # "keyed", "unkeyed", "mixed" or "none"
    problem: str = ""
    first_bad_id: int | None = None

    @property
    def ok(self) -> bool:
        return self.state in (AuditState.OK, AuditState.EMPTY)

    def summary(self) -> str:
        if self.state is AuditState.EMPTY:
            return "Activity log: no entries yet"
        if self.state is AuditState.OK:
            note = "" if self.mode != "unkeyed" else " (unkeyed: no Credential Manager)"
            return f"Activity log: {self.checked} entries verified{note}"
        if self.state is AuditState.UNVERIFIABLE:
            return f"Activity log: cannot be verified now ({self.problem})"
        return f"Activity log: TAMPERED ({self.problem})"


@dataclass(frozen=True, slots=True)
class AuditEntry:
    id: int
    at: str
    correlation_id: str
    actor: str
    action: str
    target: str
    decision: str
    outcome: str
    chain: str


def _canonical(row_id: int, fields: tuple[str, ...], chain: str, prev_mac: str) -> bytes:
    payload = [row_id, *fields, chain, prev_mac]
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def _clean_target(target: str, redactor: Redactor) -> str:
    text = " ".join(redactor.redact(target).split())
    if len(text) > MAX_TARGET_CHARS:
        text = text[: MAX_TARGET_CHARS - 1] + "…"
    return text


def _install_id(storage: Storage) -> str:
    install_id = storage.get_meta("install_id")
    if install_id is None:  # every migrated database has one (schema v1 seed)
        raise ValueError("the database has no install id")
    return install_id


def _check_token(kind: str, value: str) -> None:
    if not _TOKEN.match(value):
        raise ValueError(f"invalid audit {kind} {value[:40]!r}")


class AuditLog:
    """Writes and verifies the audit chain. Thread-safe through Storage's lock."""

    def __init__(
        self,
        storage: Storage,
        signer: Signer,
        *,
        clock: Callable[[], str] = utc_now,
        redactor: Redactor = REDACTOR,
    ) -> None:
        self._storage = storage
        self._signer = signer
        self._clock = clock
        self._redactor = redactor
        self._marker = marker_name(MARKER_AUDIT_HEAD, _install_id(storage))

    @property
    def mode(self) -> ChainMode:
        return ChainMode.KEYED if self._signer.available else ChainMode.UNKEYED

    # ------------------------------------------------------------ MACs

    def _mac(self, chain: str, row_id: int, fields: tuple[str, ...], prev_mac: str) -> str:
        message = _canonical(row_id, fields, chain, prev_mac)
        if chain == ChainMode.KEYED:
            return self._signer.sign(PURPOSE_AUDIT_CHAIN, message).hex()
        return hashlib.sha256(_UNKEYED_DOMAIN + message).hexdigest()

    def _mac_for_append(
        self, chain: str, row_id: int, fields: tuple[str, ...], prev: str, prev_chain: str | None
    ) -> str:
        if prev_chain == ChainMode.KEYED and chain != ChainMode.KEYED:
            # Never downgrade a keyed log: an unkeyed entry after keyed ones could be
            # forged by anyone. Fail closed, so the action that needed it is not taken.
            raise AuditWriteError(
                "The activity log is protected by Credential Manager, which is unavailable",
                detail="no entry was written",
            )
        return self._mac(chain, row_id, fields, prev)

    def _mac_matches(self, row: AuditRow) -> bool:
        fields = (
            row.at, row.correlation_id, row.actor, row.action, row.target,
            row.decision, row.outcome,
        )  # fmt: skip
        message = _canonical(row.id, fields, row.chain, row.prev_mac)
        if row.chain == ChainMode.KEYED:
            try:
                signature = bytes.fromhex(row.row_mac)
            except ValueError:
                return False
            return self._signer.verify(PURPOSE_AUDIT_CHAIN, message, signature)
        if row.chain == ChainMode.UNKEYED:
            expected = hashlib.sha256(_UNKEYED_DOMAIN + message).hexdigest()
            return expected == row.row_mac
        return False

    # ------------------------------------------------------------ writing

    def record(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        decision: str,
        outcome: str,
        correlation_id: str | None = None,
    ) -> AuditEntry:
        """Append one entry. Raises AuditWriteError if it cannot be written."""
        if actor not in ACTORS:
            raise ValueError(f"invalid audit actor {actor[:20]!r}")
        for kind, value in (("action", action), ("decision", decision), ("outcome", outcome)):
            _check_token(kind, value)
        fields = (
            self._clock(),
            correlation_id or uuid.uuid4().hex,
            actor,
            action,
            _clean_target(target, self._redactor),
            decision,
            outcome,
        )
        return self._append(fields)

    def _append(self, fields: tuple[str, ...], delete_before_id: int | None = None) -> AuditEntry:
        chain = self.mode
        at, cid, actor, action, target, decision, outcome = fields
        try:
            row = self._storage.append_audit(
                (at, cid, actor, action, target, decision, outcome),
                chain,
                lambda row_id, prev, prev_chain: self._mac_for_append(
                    chain, row_id, fields, prev, prev_chain
                ),
                delete_before_id=delete_before_id,
            )
        except (StorageError, NovaError) as exc:
            logger.error("Audit entry could not be written: %s", exc.message)
            raise AuditWriteError(
                "The activity log could not be written, so the action was not taken",
                detail=exc.message,
            ) from None
        except Exception as exc:
            logger.error("Audit entry could not be written (%s)", type(exc).__name__)
            raise AuditWriteError(
                "The activity log could not be written, so the action was not taken",
                detail=type(exc).__name__,
            ) from None
        if chain == ChainMode.KEYED:
            try:
                self._signer.write_marker(self._marker, f"{row.id}:{row.row_mac}")
            except Exception as exc:  # the row is saved; the anchor lags behind
                logger.warning("Activity log anchor not updated (%s)", type(exc).__name__)
        return AuditEntry(
            row.id, row.at, row.correlation_id, row.actor, row.action, row.target,
            row.decision, row.outcome, row.chain,
        )  # fmt: skip

    # ------------------------------------------------------------ retention and export

    def prune(self, keep_days: int, *, now: datetime | None = None) -> int:
        """Delete entries older than ``keep_days`` (0 keeps all); returns how many.

        The deletion and an ``audit.prune`` entry stating the first entry kept are written
        in one transaction.
        """
        if keep_days <= 0:
            return 0
        moment = (now or datetime.now(UTC)) - timedelta(days=keep_days)
        cutoff = moment.isoformat(timespec="seconds")
        head = self._storage.audit_head()
        if head is None:
            return 0
        first_kept = self._storage.first_audit_id_since(cutoff) or head.id + 1
        oldest = self._storage.audit_rows(0, 1)
        if not oldest or oldest[0].id >= first_kept:
            return 0
        removed = first_kept - oldest[0].id
        fields = (
            self._clock(), uuid.uuid4().hex, "system", PRUNE_ACTION,
            f"first_kept={first_kept}", "retention", "deleted",
        )  # fmt: skip
        self._append(fields, delete_before_id=first_kept)
        return removed

    def entries(self) -> Iterator[AuditEntry]:
        after = 0
        while page := self._storage.audit_rows(after, _PAGE):
            for row in page:
                yield AuditEntry(
                    row.id, row.at, row.correlation_id, row.actor, row.action, row.target,
                    row.decision, row.outcome, row.chain,
                )  # fmt: skip
            after = page[-1].id

    def export_lines(self) -> Iterator[str]:
        """JSON lines: a header, then one object per entry (no MACs, no key material)."""
        yield json.dumps({"format": EXPORT_FORMAT, "verification": self.check_chain().summary()})
        for entry in self.entries():
            yield json.dumps(
                {
                    "id": entry.id, "at": entry.at, "correlation_id": entry.correlation_id,
                    "actor": entry.actor, "action": entry.action, "target": entry.target,
                    "decision": entry.decision, "outcome": entry.outcome,
                    "chain": entry.chain,
                },
                ensure_ascii=False,
            )  # fmt: skip

    # ------------------------------------------------------------ verification

    def check_chain(self) -> AuditVerification:
        """Check every row, the order, the start of the chain and the anchor."""
        try:
            return self._verify()
        except StorageError as exc:
            return AuditVerification(AuditState.UNVERIFIABLE, 0, "none", exc.message)

    def _verify(self) -> AuditVerification:
        checked = 0
        modes: set[str] = set()
        prev: AuditRow | None = None
        first: AuditRow | None = None
        stated_starts: set[int] = set()
        keyed_seen = False
        unverifiable = ""
        after = 0
        while page := self._storage.audit_rows(after, _PAGE):
            for row in page:
                modes.add(row.chain)
                if first is None:
                    first = row
                if row.chain == ChainMode.KEYED:
                    keyed_seen = True
                elif keyed_seen:
                    return self._tampered(
                        checked, modes, "an unkeyed entry follows keyed ones", row
                    )
                if row.chain == ChainMode.KEYED and not self._signer.available:
                    unverifiable = "Credential Manager is unavailable"
                elif not self._mac_matches(row):
                    return self._tampered(checked, modes, "an entry was changed", row)
                if prev is not None and (row.id != prev.id + 1 or row.prev_mac != prev.row_mac):
                    return self._tampered(checked, modes, "entries were removed or reordered", row)
                if row.action == PRUNE_ACTION and row.target.startswith("first_kept="):
                    stated = row.target.removeprefix("first_kept=")
                    if stated.isdigit():
                        stated_starts.add(int(stated))
                prev = row
                checked += 1
            after = page[-1].id
        mode = "none" if not modes else modes.pop() if len(modes) == 1 else "mixed"
        if first is None or prev is None:
            if self._anchor_id() is not None:
                return AuditVerification(
                    AuditState.TAMPERED, 0, mode, "entries recorded earlier are missing"
                )
            return AuditVerification(AuditState.EMPTY, 0, mode)
        if not (first.id == 1 and first.prev_mac == "") and first.id not in stated_starts:
            return self._tampered(checked, modes | {mode}, "the oldest entries are missing", first)
        anchor = self._anchor_problem(first, prev)
        if anchor:
            return AuditVerification(AuditState.TAMPERED, checked, mode, anchor, prev.id)
        if unverifiable:
            return AuditVerification(AuditState.UNVERIFIABLE, checked, mode, unverifiable)
        return AuditVerification(AuditState.OK, checked, mode)

    def _tampered(
        self, checked: int, modes: set[str], problem: str, row: AuditRow
    ) -> AuditVerification:
        mode = "mixed" if len(modes) > 1 else next(iter(modes), "none")
        return AuditVerification(AuditState.TAMPERED, checked, mode, problem, row.id)

    def _anchor(self) -> tuple[int, str] | None:
        if not self._signer.available:
            return None
        try:
            value = self._signer.read_marker(self._marker)
        except Exception:
            return None
        if value is None:
            return None
        row_id, _, mac = value.partition(":")
        return (int(row_id), mac) if row_id.isdigit() else (-1, "")

    def _anchor_id(self) -> int | None:
        anchor = self._anchor()
        return None if anchor is None else anchor[0]

    def _anchor_problem(self, first: AuditRow, head: AuditRow) -> str:
        anchor = self._anchor()
        if anchor is None:
            return ""
        anchored_id, anchored_mac = anchor
        if anchored_id < 1 or head.id < anchored_id:
            return "the newest entries were removed or an older copy was restored"
        if anchored_id < first.id:
            return ""  # removed by retention, which the checked prune entry accounts for
        anchored = self._storage.audit_rows(anchored_id - 1, 1)
        if not anchored or anchored[0].id != anchored_id or anchored[0].row_mac != anchored_mac:
            return "the entries do not match the anchor in Credential Manager"
        return ""
