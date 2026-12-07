"""Host-only retained-evidence merge for a quarantined SQLite restore (§12.8, §13.4).

A verified SQLite restore is a *quarantined* snapshot: :mod:`yantra.storage.sqlite`
refuses to open it until the host has reconciled external effects and post-backup
evidence. This module is that reconciliation seam for the effect journal. It runs
one exact writer transaction against the restored file that binds the merge to
the durable quarantine marker, the authenticated owner/tenant and one explicit
run scope, and to host-supplied trusted retained evidence.

What one successful merge does
------------------------------
* requires a host-owned attestation over the exact canonical bundle, the exact
  durable quarantine marker and the exact owner/tenant/run scope before any row
  is written; an absent authority, a negative verdict or a verdict for another
  bundle is a refusal, so a caller cannot manufacture a trusted outcome;
* re-reads the quarantine marker on the same write connection and requires it to
  equal the caller's exact marker (format, backup SHA-256, source ledger version,
  integrity digest);
* refuses unless the run exists in the authenticated owner/tenant scope;
* requires every attempt that the restored snapshot left unresolved to be covered
  by exactly one retained outcome, keyed by the exact effect, attempt sequence,
  invocation and claim digest that were persisted before the backup;
* merges only monotone revocation/deletion tombstones, refusing any incoming set
  that would withdraw evidence already merged for this restore;
* records a durable invalidation for every old claim so it can never be replayed.
  Redemption re-reads that row inside its own write transaction and refuses the
  claim, so the guard holds for a stale worker and across a restart;
* records one conservative disposition per affected effect. An effect with any
  attempt still awaiting reconciliation is never recorded as ``confirmed``.

What it deliberately does not do
--------------------------------
* It does not remove the quarantine marker. Release remains a separate,
  explicitly authorized unit; ordinary opens keep failing closed after a merge.
* It does not dispatch, retry, contact a provider, or replay an effect. Missing,
  incomplete, contradictory, expired, future-dated or foreign evidence leaves
  the file quarantined and writes nothing.
* It accepts no unblock boolean and no caller-computed "safe to resume" flag.
  The trust inputs are a host-owned attestation authority over the exact
  canonical bundle and a host-owned clock; the evidence itself is typed and
  structurally validated against the restored rows.

Trust boundary
--------------
* The restored file path is host-supplied and must be a local regular file. The
  connection is opened writable only by this module, with ``foreign_keys=ON`` and
  ``synchronous=FULL``; every read, validation and write happens inside one
  ``BEGIN IMMEDIATE`` transaction, so a refusal or crash rolls back to the
  unchanged quarantined snapshot. Both host sources are sampled only after the
  write lock is held, and a sample ahead of them refuses the bundle.
* Error messages carry no SQL text, payloads, credentials or host paths.
* The marker proves provenance and quarantine state to cooperative readers, not
  tamper-proof authenticity against a hostile writer (see the marker module).
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID

from yantra.core.identity import Principal
from yantra.storage.effect_contract import EvidenceKind
from yantra.storage.effect_sql import (
    RecoveryEffectScope,
    invalidated_restore_claim_digest,
)
from yantra.storage.sqlite_restore_quarantine import (
    RestoreQuarantineMarker,
    SQLiteQuarantineMarkerError,
    read_quarantine_marker,
)

_MERGE_TABLE: Final = "yantra_restore_evidence_merge"
_CLAIM_TABLE: Final = "yantra_restore_claim_invalidation"
_TOMBSTONE_TABLE: Final = "yantra_restore_tombstone"
_DISPOSITION_TABLE: Final = "yantra_restore_effect_disposition"

_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}\Z")
_BUSY_TIMEOUT_MS: Final = 2000

_EFFECT_TABLES: Final[tuple[str, ...]] = (
    "effect_journal_effect",
    "effect_journal_attempt",
    "effect_journal_settlement",
    "effect_journal_predispatch_evidence",
)

_CREATE_STATEMENTS: Final[tuple[str, ...]] = (
    "CREATE TABLE IF NOT EXISTS yantra_restore_evidence_merge ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " run_id TEXT NOT NULL,"
    " provenance_sha256 TEXT NOT NULL,"
    " source_schema_version INTEGER NOT NULL CHECK (source_schema_version >= 1),"
    " marker_digest TEXT NOT NULL,"
    " evidence_digest TEXT NOT NULL,"
    " outcome_count INTEGER NOT NULL CHECK (outcome_count >= 0),"
    " claim_count INTEGER NOT NULL CHECK (claim_count >= 0),"
    " tombstone_count INTEGER NOT NULL CHECK (tombstone_count >= 0),"
    " disposition_count INTEGER NOT NULL CHECK (disposition_count >= 0),"
    " merged_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, run_id)"
    ")",
    "CREATE TABLE IF NOT EXISTS yantra_restore_claim_invalidation ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " run_id TEXT NOT NULL,"
    " effect_id TEXT NOT NULL,"
    " attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),"
    " invocation_id TEXT NOT NULL,"
    " claim_digest TEXT NOT NULL,"
    " classification TEXT NOT NULL,"
    " resolved INTEGER NOT NULL CHECK (resolved IN (0, 1)),"
    " evidence_digest TEXT NOT NULL,"
    " invalidated_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, effect_id, attempt_sequence)"
    ")",
    "CREATE TABLE IF NOT EXISTS yantra_restore_tombstone ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " run_id TEXT NOT NULL,"
    " kind TEXT NOT NULL CHECK (kind IN ('revocation', 'deletion')),"
    " resource_digest TEXT NOT NULL,"
    " tombstone_digest TEXT NOT NULL,"
    " revoked_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, run_id, kind, resource_digest)"
    ")",
    "CREATE TABLE IF NOT EXISTS yantra_restore_effect_disposition ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " run_id TEXT NOT NULL,"
    " effect_id TEXT NOT NULL,"
    " disposition TEXT NOT NULL,"
    " unresolved_attempts INTEGER NOT NULL CHECK (unresolved_attempts >= 0),"
    " evidence_digest TEXT NOT NULL,"
    " classified_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, effect_id)"
    ")",
)

_EXPECTED_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    _MERGE_TABLE: (
        "owner_id",
        "tenant_id",
        "run_id",
        "provenance_sha256",
        "source_schema_version",
        "marker_digest",
        "evidence_digest",
        "outcome_count",
        "claim_count",
        "tombstone_count",
        "disposition_count",
        "merged_at",
        "updated_at",
    ),
    _CLAIM_TABLE: (
        "owner_id",
        "tenant_id",
        "run_id",
        "effect_id",
        "attempt_sequence",
        "invocation_id",
        "claim_digest",
        "classification",
        "resolved",
        "evidence_digest",
        "invalidated_at",
    ),
    _TOMBSTONE_TABLE: (
        "owner_id",
        "tenant_id",
        "run_id",
        "kind",
        "resource_digest",
        "tombstone_digest",
        "revoked_at",
    ),
    _DISPOSITION_TABLE: (
        "owner_id",
        "tenant_id",
        "run_id",
        "effect_id",
        "disposition",
        "unresolved_attempts",
        "evidence_digest",
        "classified_at",
    ),
}

# Attempt states the journal can persist without a final receipt or proven
# non-dispatch. Any of these in the restored snapshot must be reconciled.
_UNRESOLVED_ATTEMPT_STATES: Final[frozenset[str]] = frozenset(
    {"recorded", "claimed", "redeemed", "outbound_started", "unknown"}
)
_RESOLVED_ATTEMPT_STATES: Final[frozenset[str]] = frozenset(
    {"receipt_recorded", "pre_dispatch_failed"}
)


class RestoreEvidenceError(Exception):
    """Base class for retained-evidence merge failures."""

    code = "sqlite_restore_evidence_error"


class RestoreEvidenceRefused(RestoreEvidenceError):
    """The evidence or scope does not permit a merge; nothing was written."""

    code = "sqlite_restore_evidence_refused"


class RestoreEvidenceConflict(RestoreEvidenceError):
    """Incoming evidence regresses already-merged evidence for this restore."""

    code = "sqlite_restore_evidence_conflict"


class RetainedTombstoneKind(StrEnum):
    """The two monotone retained tombstone kinds §12.8 merges."""

    REVOCATION = "revocation"
    DELETION = "deletion"


class RetainedEffectDisposition(StrEnum):
    """Conservative classification of one attempt's retained outcome."""

    NO_EXTERNAL_REQUEST = "no_external_request"
    DISPATCH_CONFIRMED = "confirmed"
    FAILED = "failed"
    PARTIAL = "partial"
    ACCEPTED = "accepted"
    UNKNOWN = "unknown"

    @property
    def resolved(self) -> bool:
        """True only for a proven, final outcome recovery may build on."""
        return self in _RESOLVED_DISPOSITIONS

    @property
    def requires_reconciliation(self) -> bool:
        """True when only provider evidence or human review can settle it."""
        return not self.resolved


_RESOLVED_DISPOSITIONS: Final[frozenset[RetainedEffectDisposition]] = frozenset(
    {
        RetainedEffectDisposition.NO_EXTERNAL_REQUEST,
        RetainedEffectDisposition.DISPATCH_CONFIRMED,
        RetainedEffectDisposition.FAILED,
        RetainedEffectDisposition.PARTIAL,
    }
)

# Only these kind/trust combinations may produce each disposition. Anything else
# is contradictory evidence and is refused rather than downgraded silently. A
# resolved disposition always requires a trusted executor: an untrusted report
# of success, failure or non-dispatch is not proof recovery may act on.
_DISPOSITION_RULES: Final[dict[RetainedEffectDisposition, tuple[EvidenceKind, bool | None]]] = {
    RetainedEffectDisposition.NO_EXTERNAL_REQUEST: (EvidenceKind.PRE_DISPATCH_FAILED, True),
    RetainedEffectDisposition.DISPATCH_CONFIRMED: (EvidenceKind.PROVIDER_CONFIRMED, True),
    RetainedEffectDisposition.FAILED: (EvidenceKind.PROVIDER_REJECTED, True),
    RetainedEffectDisposition.PARTIAL: (EvidenceKind.PROVIDER_CONFIRMED, True),
    RetainedEffectDisposition.ACCEPTED: (EvidenceKind.PROVIDER_ACKNOWLEDGED, None),
    RetainedEffectDisposition.UNKNOWN: (EvidenceKind.DISPATCH_UNCERTAIN, None),
}

_EFFECT_DISPOSITIONS: Final[frozenset[str]] = frozenset(
    {
        "reconciling",
        RetainedEffectDisposition.NO_EXTERNAL_REQUEST.value,
        RetainedEffectDisposition.DISPATCH_CONFIRMED.value,
        RetainedEffectDisposition.FAILED.value,
        RetainedEffectDisposition.PARTIAL.value,
    }
)
_RECONCILING_DISPOSITION: Final = "reconciling"


@dataclass(frozen=True, slots=True)
class RetainedEffectOutcome:
    """Host-retained evidence for one attempt that is unresolved in the snapshot.

    Every field is exact: the effect, attempt, invocation and claim digest must
    match the row persisted before the backup. ``expires_at`` bounds how long the
    host is willing to treat this evidence as current.
    """

    effect_id: UUID
    attempt_sequence: int
    invocation_id: UUID
    claim_digest: str
    disposition: RetainedEffectDisposition
    evidence_kind: EvidenceKind
    evidence_digest: str
    trusted_executor: bool
    observed_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class RetainedTombstone:
    """One monotone revocation or deletion retained after the backup."""

    kind: RetainedTombstoneKind
    resource_digest: str
    revoked_at: datetime
    tombstone_digest: str
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class RetainedRestoreEvidence:
    """Trusted retained evidence for one exact owner/tenant/run scope."""

    provenance_sha256: str
    scope: RecoveryEffectScope
    outcomes: tuple[RetainedEffectOutcome, ...]
    tombstones: tuple[RetainedTombstone, ...]
    generated_at: datetime


@dataclass(frozen=True, slots=True)
class RestoreEvidenceMergeReport:
    """What one merge transaction durably recorded for a scope."""

    provenance_sha256: str
    evidence_digest: str
    claim_count: int
    tombstone_count: int
    disposition_count: int
    first_merge: bool
    changed: bool


@dataclass(frozen=True, slots=True)
class RetainedEvidenceAttestation:
    """A host verdict that one exact canonical evidence bundle is authoritative.

    Every field is an echo of what the host actually retained. The merge
    refuses unless all of them match the bundle, marker and scope being
    admitted, so a caller cannot satisfy admission with a bare boolean or a
    digest-shaped string.
    """

    bundle_digest: str
    marker_digest: str
    provenance_sha256: str
    owner_id: UUID
    tenant_id: UUID
    run_id: UUID


class RestoreEvidenceClock(Protocol):
    """Host-owned source of the current trusted time for evidence expiry."""

    def sample(self) -> datetime:
        """Return the current timezone-aware UTC instant."""
        ...


class RestoreEvidenceAuthority(Protocol):
    """Host-owned verifier over the exact canonical bundle, marker and scope.

    ``attest`` must be local and bounded: the merge calls it after acquiring
    the writer lock. It receives the canonical digest of the bundle being
    admitted and returns an attestation only when this host actually retained
    that exact bundle for that exact quarantine marker and scope. An absent
    authority, a ``None`` verdict, an exception, or a verdict for another bundle
    is a refusal; a caller cannot manufacture a trusted outcome by setting
    ``trusted_executor`` or by supplying a well-formed SHA-256 string.
    """

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        scope: RecoveryEffectScope,
    ) -> RetainedEvidenceAttestation | None:
        """Return the host attestation, or ``None`` when this host cannot vouch."""
        ...


class _PersistedAttempt:
    """One attempt row read from the quarantined snapshot inside the write lock."""

    __slots__ = ("claim_digest", "invocation_id", "sequence", "state")

    def __init__(
        self, *, sequence: int, invocation_id: UUID, claim_digest: str, state: str
    ) -> None:
        self.sequence = sequence
        self.invocation_id = invocation_id
        self.claim_digest = claim_digest
        self.state = state


def _require_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise RestoreEvidenceRefused(f"retained {label} must be a timezone-aware UTC instant")
    return value.astimezone(UTC)


def _require_digest(value: str, label: str) -> str:
    lowered = value.lower()
    if _DIGEST_PATTERN.fullmatch(lowered) is None:
        raise RestoreEvidenceRefused(f"retained {label} is not a SHA-256 hex digest")
    return lowered


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _validate_path(path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        raise RestoreEvidenceRefused("restore evidence requires a local database file path")
    resolved = Path(raw)
    if not resolved.exists():
        raise RestoreEvidenceRefused("restore evidence target does not exist")
    if os.path.islink(resolved):
        raise RestoreEvidenceRefused("restore evidence target is a symlink")
    if not resolved.is_file():
        raise RestoreEvidenceRefused("restore evidence target is not a regular file")
    parent = resolved.parent if str(resolved.parent) else Path(".")
    if parent.is_symlink():
        raise RestoreEvidenceRefused("restore evidence directory is a symlink")
    if not parent.is_dir():
        raise RestoreEvidenceRefused("restore evidence directory does not exist")
    if os.name == "posix" and parent.stat().st_mode & 0o022:
        raise RestoreEvidenceRefused("restore evidence directory is group- or world-writable")
    return resolved.absolute()


def _open_writer(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{path.as_uri()}?mode=rw",
        uri=True,
        timeout=_BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _table_present(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _require_scope(principal: Principal, scope: RecoveryEffectScope) -> None:
    if principal.owner_id != scope.owner_id or principal.tenant_id != scope.tenant_id:
        raise RestoreEvidenceRefused(
            "authenticated principal does not own the retained evidence scope"
        )


def _require_run_in_scope(
    connection: sqlite3.Connection, principal: Principal, scope: RecoveryEffectScope
) -> None:
    statement = (
        "SELECT 1 FROM runs AS r JOIN sessions AS s ON s.session_id = r.session_id"
        " WHERE r.run_id = ? AND s.owner_id = ? AND s.tenant_id = ?"
    )
    row = connection.execute(
        statement, (str(scope.run_id), str(principal.owner_id), str(principal.tenant_id))
    ).fetchone()
    if row is None:
        raise RestoreEvidenceRefused(
            "retained evidence run is not a committed run of the authenticated scope"
        )


def _require_effect_journal(connection: sqlite3.Connection) -> None:
    missing = [name for name in _EFFECT_TABLES if not _table_present(connection, name)]
    if missing:
        raise RestoreEvidenceRefused(
            "restored snapshot has no effect journal to reconcile; quarantine is preserved"
        )


def _read_attempts(
    connection: sqlite3.Connection, scope: RecoveryEffectScope
) -> dict[UUID, dict[int, _PersistedAttempt]]:
    rows = connection.execute(
        "SELECT e.effect_id, a.sequence, a.invocation_id, a.state, a.claim_digest"
        " FROM effect_journal_effect AS e"
        " JOIN effect_journal_attempt AS a"
        "   ON a.owner_id = e.owner_id AND a.tenant_id = e.tenant_id"
        "  AND a.effect_id = e.effect_id"
        " WHERE e.owner_id = ? AND e.tenant_id = ? AND e.run_id = ?"
        " ORDER BY e.effect_id, a.sequence",
        (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
    ).fetchall()
    attempts: dict[UUID, dict[int, _PersistedAttempt]] = {}
    for effect_text, sequence, invocation_text, state, claim_digest in rows:
        try:
            effect_id = UUID(str(effect_text))
            invocation_id = UUID(str(invocation_text))
            attempt_sequence = int(str(sequence))
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused(
                "restored effect attempt metadata is not readable"
            ) from exc
        if attempt_sequence < 1:
            raise RestoreEvidenceRefused("restored effect attempt sequence is invalid")
        attempts.setdefault(effect_id, {})[attempt_sequence] = _PersistedAttempt(
            sequence=attempt_sequence,
            invocation_id=invocation_id,
            claim_digest=str(claim_digest),
            state=str(state),
        )
    return attempts


def _require_resolved_evidence_rows(
    connection: sqlite3.Connection,
    scope: RecoveryEffectScope,
    attempts: dict[UUID, dict[int, _PersistedAttempt]],
) -> None:
    """Prove a resolved attempt still carries the proof its state implies."""
    for effect_id, by_sequence in attempts.items():
        for attempt in by_sequence.values():
            if attempt.state == "receipt_recorded":
                row = connection.execute(
                    "SELECT 1 FROM effect_journal_settlement"
                    " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                    "   AND attempt_sequence = ?",
                    (
                        str(scope.owner_id),
                        str(scope.tenant_id),
                        str(effect_id),
                        attempt.sequence,
                    ),
                ).fetchone()
            elif attempt.state == "pre_dispatch_failed":
                row = connection.execute(
                    "SELECT 1 FROM effect_journal_predispatch_evidence"
                    " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                    "   AND attempt_sequence = ?",
                    (
                        str(scope.owner_id),
                        str(scope.tenant_id),
                        str(effect_id),
                        attempt.sequence,
                    ),
                ).fetchone()
            else:
                continue
            if row is None:
                raise RestoreEvidenceRefused(
                    "restored snapshot records a resolved attempt without its proof"
                )


def _unresolved_attempts(
    attempts: dict[UUID, dict[int, _PersistedAttempt]],
) -> dict[tuple[UUID, int], _PersistedAttempt]:
    unresolved: dict[tuple[UUID, int], _PersistedAttempt] = {}
    for effect_id, by_sequence in attempts.items():
        for sequence, attempt in by_sequence.items():
            if attempt.state in _UNRESOLVED_ATTEMPT_STATES:
                unresolved[(effect_id, sequence)] = attempt
            elif attempt.state not in _RESOLVED_ATTEMPT_STATES:
                raise RestoreEvidenceRefused(
                    "restored snapshot records an attempt state that cannot be classified"
                )
    return unresolved


def canonical_retained_evidence_digest(evidence: RetainedRestoreEvidence) -> str:
    """Return the canonical digest of one exact retained-evidence bundle.

    The digest covers the scope, provenance, every outcome field (including the
    executor-trust bit) and every tombstone field. A host authority computes it
    over the bundle it retained and attests that exact value; changing any field
    — for example flipping an unresolved attempt to a trusted confirmation —
    yields a different digest the host never attested.
    """
    digest = hashlib.sha256()
    scope = evidence.scope
    parts: list[str] = [
        "yantra-restore-retained-evidence",
        str(scope.owner_id),
        str(scope.tenant_id),
        str(scope.run_id),
        evidence.provenance_sha256,
        _utc_text(evidence.generated_at),
    ]
    for outcome in sorted(
        evidence.outcomes, key=lambda item: (str(item.effect_id), item.attempt_sequence)
    ):
        parts.extend(
            (
                "outcome",
                str(outcome.effect_id),
                str(outcome.attempt_sequence),
                str(outcome.invocation_id),
                outcome.claim_digest,
                outcome.disposition.value,
                outcome.evidence_kind.value,
                outcome.evidence_digest,
                "trusted" if outcome.trusted_executor else "untrusted",
                _utc_text(outcome.observed_at),
                _utc_text(outcome.expires_at),
            )
        )
    for tombstone in sorted(
        evidence.tombstones, key=lambda item: (item.kind.value, item.resource_digest)
    ):
        parts.extend(
            (
                "tombstone",
                tombstone.kind.value,
                tombstone.resource_digest,
                tombstone.tombstone_digest,
                _utc_text(tombstone.revoked_at),
                "" if tombstone.expires_at is None else _utc_text(tombstone.expires_at),
            )
        )
    digest.update("\x00".join(parts).encode("utf-8"))
    return digest.hexdigest()


def _validate_outcome(
    outcome: RetainedEffectOutcome,
    *,
    persisted: dict[tuple[UUID, int], _PersistedAttempt],
    now: datetime,
) -> None:
    if outcome.attempt_sequence < 1:
        raise RestoreEvidenceRefused("retained outcome attempt sequence is invalid")
    key = (outcome.effect_id, outcome.attempt_sequence)
    attempt = persisted.get(key)
    if attempt is None:
        raise RestoreEvidenceRefused(
            "retained outcome refers to an effect attempt that is not unresolved in the snapshot"
        )
    if attempt.invocation_id != outcome.invocation_id:
        raise RestoreEvidenceRefused("retained outcome invocation does not match the snapshot")
    if _require_digest(outcome.claim_digest, "claim digest") != attempt.claim_digest:
        raise RestoreEvidenceRefused("retained outcome claim does not match the snapshot")
    _require_digest(outcome.evidence_digest, "evidence digest")
    observed_at = _require_utc(outcome.observed_at, "observation time")
    expires_at = _require_utc(outcome.expires_at, "evidence expiry")
    if observed_at > now:
        raise RestoreEvidenceRefused("retained outcome was observed after the trusted clock")
    if now >= expires_at:
        raise RestoreEvidenceRefused("retained outcome evidence has expired")
    if observed_at > expires_at:
        raise RestoreEvidenceRefused("retained outcome evidence expires before it was observed")
    expected_kind, expected_trust = _DISPOSITION_RULES[outcome.disposition]
    if outcome.evidence_kind is not expected_kind:
        raise RestoreEvidenceRefused(
            "retained outcome disposition is not supported by its evidence kind"
        )
    if expected_trust is not None and outcome.trusted_executor is not expected_trust:
        raise RestoreEvidenceRefused(
            "retained outcome disposition requires the matching executor trust"
        )
    if outcome.disposition is RetainedEffectDisposition.DISPATCH_CONFIRMED and (
        not outcome.trusted_executor
    ):
        raise RestoreEvidenceRefused("a confirmed outcome requires a trusted executor")


def _validate_tombstone(tombstone: RetainedTombstone, *, now: datetime) -> None:
    _require_digest(tombstone.resource_digest, "tombstone resource digest")
    _require_digest(tombstone.tombstone_digest, "tombstone digest")
    revoked_at = _require_utc(tombstone.revoked_at, "tombstone time")
    if revoked_at > now:
        raise RestoreEvidenceRefused("retained tombstone was recorded after the trusted clock")
    if tombstone.expires_at is not None:
        expires_at = _require_utc(tombstone.expires_at, "tombstone expiry")
        if now >= expires_at:
            raise RestoreEvidenceRefused("retained tombstone evidence has expired")
        if revoked_at > expires_at:
            raise RestoreEvidenceRefused("retained tombstone expires before it was recorded")


def _effect_disposition(
    classes: list[RetainedEffectDisposition],
) -> tuple[str, int]:
    """Derive the conservative effect disposition from its attempt classes."""
    unresolved = sum(1 for item in classes if item.requires_reconciliation)
    if unresolved:
        return _RECONCILING_DISPOSITION, unresolved
    if any(item is RetainedEffectDisposition.DISPATCH_CONFIRMED for item in classes):
        return RetainedEffectDisposition.DISPATCH_CONFIRMED.value, 0
    if any(item is RetainedEffectDisposition.PARTIAL for item in classes):
        return RetainedEffectDisposition.PARTIAL.value, 0
    if any(item is RetainedEffectDisposition.FAILED for item in classes):
        return RetainedEffectDisposition.FAILED.value, 0
    return RetainedEffectDisposition.NO_EXTERNAL_REQUEST.value, 0


class _Rows:
    """Tiny typed wrappers over fetched rows to keep pyright strict happy."""

    @staticmethod
    def existing_invalidations(
        connection: sqlite3.Connection, scope: RecoveryEffectScope
    ) -> dict[tuple[UUID, int], tuple[UUID, str, str, bool]]:
        if not _table_present(connection, _CLAIM_TABLE):
            return {}
        rows = connection.execute(
            "SELECT effect_id, attempt_sequence, invocation_id, claim_digest,"
            " classification, resolved FROM yantra_restore_claim_invalidation"
            " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
            (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
        ).fetchall()
        result: dict[tuple[UUID, int], tuple[UUID, str, str, bool]] = {}
        for effect_text, sequence, invocation_text, claim_digest, classification, resolved in rows:
            try:
                key = (UUID(str(effect_text)), int(str(sequence)))
                value = (
                    UUID(str(invocation_text)),
                    str(claim_digest),
                    str(classification),
                    bool(int(str(resolved))),
                )
            except (ValueError, TypeError) as exc:
                raise RestoreEvidenceRefused(
                    "persisted restore invalidation rows are not readable"
                ) from exc
            result[key] = value
        return result

    @staticmethod
    def existing_tombstones(
        connection: sqlite3.Connection, scope: RecoveryEffectScope
    ) -> dict[tuple[str, str], str]:
        if not _table_present(connection, _TOMBSTONE_TABLE):
            return {}
        rows = connection.execute(
            "SELECT kind, resource_digest, tombstone_digest, revoked_at"
            " FROM yantra_restore_tombstone"
            " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
            (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
        ).fetchall()
        return {
            (str(kind), str(resource)): f"{digest}\x00{revoked}"
            for kind, resource, digest, revoked in rows
        }

    @staticmethod
    def existing_dispositions(
        connection: sqlite3.Connection, scope: RecoveryEffectScope
    ) -> dict[UUID, str]:
        if not _table_present(connection, _DISPOSITION_TABLE):
            return {}
        rows = connection.execute(
            "SELECT effect_id, disposition FROM yantra_restore_effect_disposition"
            " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
            (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
        ).fetchall()
        return {UUID(str(effect)): str(disposition) for effect, disposition in rows}

    @staticmethod
    def merge_row(
        connection: sqlite3.Connection, scope: RecoveryEffectScope
    ) -> tuple[str, str, int, str] | None:
        if not _table_present(connection, _MERGE_TABLE):
            return None
        row = connection.execute(
            "SELECT provenance_sha256, marker_digest, source_schema_version, evidence_digest"
            " FROM yantra_restore_evidence_merge"
            " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
            (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
        ).fetchone()
        if row is None:
            return None
        return (str(row[0]), str(row[1]), int(str(row[2])), str(row[3]))


def _require_table_shape(connection: sqlite3.Connection, name: str) -> None:
    if not _table_present(connection, name):
        return
    info = connection.execute(f"PRAGMA table_info({name})").fetchall()
    names = tuple(str(row[1]).lower() for row in info)
    if names != _EXPECTED_COLUMNS[name]:
        raise RestoreEvidenceRefused(
            "an existing restore evidence table has an unrecognized structure"
        )


def _require_monotone(
    *,
    scope: RecoveryEffectScope,
    existing_claims: dict[tuple[UUID, int], tuple[UUID, str, str, bool]],
    incoming_claims: dict[tuple[UUID, int], tuple[UUID, str, str, bool]],
    existing_tombstones: dict[tuple[str, str], str],
    incoming_tombstones: dict[tuple[str, str], str],
    existing_dispositions: dict[UUID, str],
    incoming_dispositions: dict[UUID, str],
) -> None:
    for key, previous in existing_claims.items():
        current = incoming_claims.get(key)
        if current is None:
            raise RestoreEvidenceConflict(
                "retained evidence cannot withdraw a previously invalidated claim"
            )
        if current != previous:
            raise RestoreEvidenceConflict(
                "retained evidence contradicts a previously recorded claim invalidation"
            )
    for key, previous in existing_tombstones.items():
        current = incoming_tombstones.get(key)
        if current is None:
            raise RestoreEvidenceConflict(
                "retained evidence cannot withdraw a previously merged tombstone"
            )
        if current != previous:
            raise RestoreEvidenceConflict(
                "retained evidence contradicts a previously merged tombstone"
            )
    for effect_id, previous in existing_dispositions.items():
        current = incoming_dispositions.get(effect_id)
        if current is None:
            raise RestoreEvidenceConflict(
                "retained evidence cannot withdraw a previously classified effect"
            )
        if previous != _RECONCILING_DISPOSITION and current != previous:
            raise RestoreEvidenceConflict(
                "a final effect disposition cannot be replaced by newer evidence"
            )
    del scope


def _sample_clock(clock: RestoreEvidenceClock) -> datetime:
    """Sample the host clock and require one timezone-aware UTC instant."""
    sample = clock.sample()
    if sample.tzinfo is None or sample.utcoffset() != timedelta(0):
        raise RestoreEvidenceRefused("trusted restore clock is not a UTC instant")
    return sample.astimezone(UTC)


def _require_authority(
    authority: RestoreEvidenceAuthority | None,
    *,
    bundle_digest: str,
    marker: RestoreQuarantineMarker,
    scope: RecoveryEffectScope,
) -> None:
    """Require a host attestation over the exact bundle, marker and scope.

    No authority is a refusal, not an implicit trust. The returned attestation
    must echo the exact digest, marker and scope; a ``None`` verdict, an
    exception, or any mismatch is refused, which also rejects a
    digest-shaped string presented in place of an attestation.
    """
    if authority is None:
        raise RestoreEvidenceRefused(
            "retained evidence requires a host-owned attestation authority"
        )
    try:
        attestation = authority.attest(bundle_digest=bundle_digest, marker=marker, scope=scope)
    except Exception as exc:
        raise RestoreEvidenceRefused(
            "host evidence authority could not attest the retained bundle"
        ) from exc
    if attestation is None:
        raise RestoreEvidenceRefused("host evidence authority did not attest the retained bundle")
    if (
        attestation.bundle_digest != bundle_digest
        or attestation.marker_digest != marker.marker_digest
        or attestation.provenance_sha256 != marker.provenance_sha256
        or attestation.owner_id != scope.owner_id
        or attestation.tenant_id != scope.tenant_id
        or attestation.run_id != scope.run_id
    ):
        raise RestoreEvidenceRefused(
            "host evidence authority attested a different bundle, marker or scope"
        )


def merge_restored_effect_evidence(
    database: str | os.PathLike[str],
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    evidence: RetainedRestoreEvidence,
    clock: RestoreEvidenceClock,
    authority: RestoreEvidenceAuthority | None = None,
) -> RestoreEvidenceMergeReport:
    """Merge trusted retained evidence into one quarantined restored database.

    Runs exactly one ``BEGIN IMMEDIATE`` transaction. The host clock and
    attestation authority are sampled only after the write lock is held, and
    every validation happens before the first write, so any refusal or failure
    rolls the whole transaction back, leaving the file quarantined and
    unchanged. The quarantine marker is never removed here; release is a
    separate authorized unit.
    """
    path = _validate_path(database)
    scope = evidence.scope
    _require_scope(principal, scope)
    provenance = _require_digest(evidence.provenance_sha256, "provenance")
    if provenance != marker.provenance_sha256:
        raise RestoreEvidenceRefused(
            "retained evidence provenance does not match the quarantine marker"
        )
    _require_utc(evidence.generated_at, "generation time")
    bundle_digest = canonical_retained_evidence_digest(evidence)

    # Duplicate outcomes for one attempt are ambiguous evidence, never merged.
    seen: set[tuple[UUID, int]] = set()
    for outcome in evidence.outcomes:
        key = (outcome.effect_id, outcome.attempt_sequence)
        if key in seen:
            raise RestoreEvidenceRefused(
                "retained evidence holds duplicate outcomes for one attempt"
            )
        seen.add(key)

    connection = _open_writer(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            now = _sample_clock(clock)
            _require_authority(
                authority,
                bundle_digest=bundle_digest,
                marker=marker,
                scope=scope,
            )
            report = _merge_in_transaction(
                connection,
                marker=marker,
                principal=principal,
                evidence=evidence,
                provenance=provenance,
                bundle_digest=bundle_digest,
                now=now,
            )
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            connection.execute("COMMIT")
            return report
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _merge_in_transaction(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    evidence: RetainedRestoreEvidence,
    provenance: str,
    bundle_digest: str,
    now: datetime,
) -> RestoreEvidenceMergeReport:
    scope = evidence.scope
    try:
        durable_marker = read_quarantine_marker(connection)
    except SQLiteQuarantineMarkerError as exc:
        raise RestoreEvidenceRefused("restore quarantine marker is not valid") from exc
    if durable_marker is None:
        raise RestoreEvidenceRefused("database is not a quarantined restored snapshot")
    if durable_marker != marker:
        raise RestoreEvidenceRefused("supplied quarantine marker does not match the durable marker")

    _require_run_in_scope(connection, principal, scope)
    _require_effect_journal(connection)
    if evidence.generated_at > now:
        raise RestoreEvidenceRefused("retained evidence was generated after the trusted clock")
    attempts = _read_attempts(connection, scope)
    _require_resolved_evidence_rows(connection, scope, attempts)
    unresolved = _unresolved_attempts(attempts)

    for outcome in evidence.outcomes:
        _validate_outcome(outcome, persisted=unresolved, now=now)
    missing = set(unresolved) - {
        (outcome.effect_id, outcome.attempt_sequence) for outcome in evidence.outcomes
    }
    if missing:
        raise RestoreEvidenceRefused(
            "retained evidence is incomplete for the restored unresolved attempts"
        )
    for tombstone in evidence.tombstones:
        _validate_tombstone(tombstone, now=now)

    incoming_claims: dict[tuple[UUID, int], tuple[UUID, str, str, bool]] = {}
    classes_by_effect: dict[UUID, list[RetainedEffectDisposition]] = {}
    for outcome in evidence.outcomes:
        incoming_claims[(outcome.effect_id, outcome.attempt_sequence)] = (
            outcome.invocation_id,
            outcome.claim_digest,
            outcome.disposition.value,
            outcome.disposition.resolved,
        )
        classes_by_effect.setdefault(outcome.effect_id, []).append(outcome.disposition)
    incoming_dispositions: dict[UUID, str] = {}
    unresolved_counts: dict[UUID, int] = {}
    for effect_id, classes in classes_by_effect.items():
        disposition, open_attempts = _effect_disposition(classes)
        incoming_dispositions[effect_id] = disposition
        unresolved_counts[effect_id] = open_attempts
    incoming_tombstones = {
        (tombstone.kind.value, tombstone.resource_digest): (
            f"{tombstone.tombstone_digest}\x00{_utc_text(tombstone.revoked_at)}"
        )
        for tombstone in evidence.tombstones
    }

    existing_merge = _Rows.merge_row(connection, scope)
    existing_claims = _Rows.existing_invalidations(connection, scope)
    existing_tombstones = _Rows.existing_tombstones(connection, scope)
    existing_dispositions = _Rows.existing_dispositions(connection, scope)
    if existing_merge is not None:
        recorded_provenance, recorded_marker, recorded_version, _recorded_digest = existing_merge
        if (
            recorded_provenance != provenance
            or recorded_marker != marker.marker_digest
            or recorded_version != marker.source_schema_version
        ):
            raise RestoreEvidenceConflict(
                "a different retained evidence provenance was already merged for this scope"
            )
        _require_monotone(
            scope=scope,
            existing_claims=existing_claims,
            incoming_claims=incoming_claims,
            existing_tombstones=existing_tombstones,
            incoming_tombstones=incoming_tombstones,
            existing_dispositions=existing_dispositions,
            incoming_dispositions=incoming_dispositions,
        )

    evidence_digest = bundle_digest
    if existing_merge is not None and existing_merge[3] == evidence_digest:
        return RestoreEvidenceMergeReport(
            provenance_sha256=provenance,
            evidence_digest=evidence_digest,
            claim_count=len(existing_claims),
            tombstone_count=len(existing_tombstones),
            disposition_count=len(existing_dispositions),
            first_merge=False,
            changed=False,
        )

    for statement in _CREATE_STATEMENTS:
        connection.execute(statement)
    for name in _EXPECTED_COLUMNS:
        _require_table_shape(connection, name)

    now_text = _utc_text(now)
    for (effect_id, attempt_sequence), (
        invocation_id,
        claim_digest,
        classification,
        resolved,
    ) in incoming_claims.items():
        connection.execute(
            "INSERT OR IGNORE INTO yantra_restore_claim_invalidation"
            " (owner_id, tenant_id, run_id, effect_id, attempt_sequence, invocation_id,"
            "  claim_digest, classification, resolved, evidence_digest, invalidated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                str(effect_id),
                attempt_sequence,
                str(invocation_id),
                claim_digest,
                classification,
                int(resolved),
                evidence_digest,
                now_text,
            ),
        )
    for tombstone in evidence.tombstones:
        connection.execute(
            "INSERT OR IGNORE INTO yantra_restore_tombstone"
            " (owner_id, tenant_id, run_id, kind, resource_digest, tombstone_digest, revoked_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                tombstone.kind.value,
                tombstone.resource_digest,
                tombstone.tombstone_digest,
                _utc_text(tombstone.revoked_at),
            ),
        )
    for effect_id, disposition in incoming_dispositions.items():
        connection.execute(
            "INSERT INTO yantra_restore_effect_disposition"
            " (owner_id, tenant_id, run_id, effect_id, disposition, unresolved_attempts,"
            "  evidence_digest, classified_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (owner_id, tenant_id, effect_id) DO UPDATE SET"
            "  disposition = excluded.disposition,"
            "  unresolved_attempts = excluded.unresolved_attempts,"
            "  evidence_digest = excluded.evidence_digest,"
            "  classified_at = excluded.classified_at",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                str(effect_id),
                disposition,
                unresolved_counts[effect_id],
                evidence_digest,
                now_text,
            ),
        )

    claim_count = _count(connection, _CLAIM_TABLE, scope)
    tombstone_count = _count(connection, _TOMBSTONE_TABLE, scope)
    disposition_count = _count(connection, _DISPOSITION_TABLE, scope)
    if existing_merge is None:
        connection.execute(
            "INSERT INTO yantra_restore_evidence_merge"
            " (owner_id, tenant_id, run_id, provenance_sha256, source_schema_version,"
            "  marker_digest, evidence_digest, outcome_count, claim_count, tombstone_count,"
            "  disposition_count, merged_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                provenance,
                marker.source_schema_version,
                marker.marker_digest,
                evidence_digest,
                len(evidence.outcomes),
                claim_count,
                tombstone_count,
                disposition_count,
                now_text,
                now_text,
            ),
        )
    else:
        connection.execute(
            "UPDATE yantra_restore_evidence_merge SET evidence_digest = ?,"
            " outcome_count = ?, claim_count = ?, tombstone_count = ?,"
            " disposition_count = ?, updated_at = ?"
            " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
            (
                evidence_digest,
                len(evidence.outcomes),
                claim_count,
                tombstone_count,
                disposition_count,
                now_text,
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
            ),
        )

    return RestoreEvidenceMergeReport(
        provenance_sha256=provenance,
        evidence_digest=evidence_digest,
        claim_count=claim_count,
        tombstone_count=tombstone_count,
        disposition_count=disposition_count,
        first_merge=existing_merge is None,
        changed=True,
    )


def _count(connection: sqlite3.Connection, table: str, scope: RecoveryEffectScope) -> int:
    row = connection.execute(
        f"SELECT COUNT(*) FROM {table} WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
        (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
    ).fetchone()
    return 0 if row is None else int(str(row[0]))


def read_effect_disposition(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    scope: RecoveryEffectScope,
    effect_id: UUID,
) -> str | None:
    """Return the merged conservative disposition for one effect, if recorded."""
    _require_scope(principal, scope)
    if not _table_present(connection, _DISPOSITION_TABLE):
        return None
    row = connection.execute(
        "SELECT disposition FROM yantra_restore_effect_disposition"
        " WHERE owner_id = ? AND tenant_id = ? AND run_id = ? AND effect_id = ?",
        (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id), str(effect_id)),
    ).fetchone()
    return None if row is None else str(row[0])


def require_restore_claim_admissible(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    scope: RecoveryEffectScope,
    effect_id: UUID,
    attempt_sequence: int,
    claim_digest: str,
) -> None:
    """Deny replay of a claim invalidated by a retained-evidence merge.

    The invalidation is durable, so the denial survives a restart; ordinary
    redemption reads the same row through
    :func:`yantra.storage.effect_sql.invalidated_restore_claim_digest` inside its
    own write transaction. A row that exists for the attempt with a different
    claim digest is also denied: the caller is presenting evidence for a claim
    this restore never recorded.
    """
    _require_scope(principal, scope)
    invalidated = invalidated_restore_claim_digest(
        connection,
        owner_id=scope.owner_id,
        tenant_id=scope.tenant_id,
        run_id=scope.run_id,
        effect_id=effect_id,
        attempt_sequence=attempt_sequence,
    )
    if invalidated is None:
        return
    if invalidated != _require_digest(claim_digest, "claim digest"):
        raise RestoreEvidenceRefused(
            "restore claim invalidation does not match the presented claim"
        )
    raise RestoreEvidenceRefused(
        "this claim was invalidated by the restore reconciliation and cannot be replayed"
    )


__all__ = [
    "RetainedEffectDisposition",
    "RetainedEffectOutcome",
    "RetainedEvidenceAttestation",
    "RetainedRestoreEvidence",
    "RetainedTombstone",
    "RetainedTombstoneKind",
    "RestoreEvidenceAuthority",
    "RestoreEvidenceClock",
    "RestoreEvidenceConflict",
    "RestoreEvidenceError",
    "RestoreEvidenceMergeReport",
    "RestoreEvidenceRefused",
    "canonical_retained_evidence_digest",
    "merge_restored_effect_evidence",
    "read_effect_disposition",
    "require_restore_claim_admissible",
]
