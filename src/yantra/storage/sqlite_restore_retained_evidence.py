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

Whole-snapshot entry point
--------------------------
:func:`merge_restored_effect_evidence` reconciles one run the caller names.
:func:`reconcile_restored_effect_evidence` is the host entry point above it: it
derives the complete effect scope of the restored file with
:func:`inspect_restore_effect_inventory`, requires evidence that answers that
inventory run for run, accepts typed post-backup-only attempts that exist solely
in retained host records, and runs every run's merge in one writer transaction.
It also accepts :class:`RetainedPostBackupRun` entries for runs the host created
after the snapshot: those runs have no row in the file, so only their retained
claims and a conservative disposition are recorded — the merge never invents a
session, run, task or effect row. It still never releases the store.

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

from yantra import hostfs
from yantra.core.identity import Principal
from yantra.storage.artifact_metadata import (
    ArtifactMetadataError,
    ArtifactMetadataIntegrityError,
    ArtifactMetadataNotFound,
    ArtifactMetadataState,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    load_artifact_metadata_record,
    normalize_content_ref,
    tombstone_artifact_metadata_in_transaction,
)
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
_ARTIFACT_DELETION_TABLE: Final = "yantra_restore_artifact_deletion"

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

_ARTIFACT_DELETION_CREATE: Final = (
    "CREATE TABLE IF NOT EXISTS yantra_restore_artifact_deletion ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " artifact_id TEXT NOT NULL,"
    " expected_version INTEGER NOT NULL CHECK (expected_version >= 1),"
    " resulting_version INTEGER NOT NULL CHECK (resulting_version = expected_version + 1),"
    " content_ref TEXT NOT NULL,"
    " digest TEXT NOT NULL,"
    " evidence_digest TEXT NOT NULL,"
    " reason TEXT NOT NULL,"
    " tombstoned_at TEXT NOT NULL,"
    " marker_digest TEXT NOT NULL,"
    " applied_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, artifact_id)"
    ")"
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
    _ARTIFACT_DELETION_TABLE: (
        "owner_id",
        "tenant_id",
        "artifact_id",
        "expected_version",
        "resulting_version",
        "content_ref",
        "digest",
        "evidence_digest",
        "reason",
        "tombstoned_at",
        "marker_digest",
        "applied_at",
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
class RetainedArtifactDeletion:
    """One exact artifact revocation the host retained after the backup.

    The generic :class:`RetainedTombstone` carries only a resource digest, which
    cannot distinguish two owner-scoped artifacts that alias the same content.
    This type instead names the exact metadata row: owner, tenant, artifact id,
    current version, content digest, normalized content reference and the
    immutable evidence digest that covers the stored lineage. The restore merge
    applies it only to that row, through the established metadata tombstone CAS,
    and never to another artifact that happens to share the content digest.

    ``expires_at`` bounds how long the host treats this deletion as current.
    Physical bytes are not removed: revocation is immediate through the
    metadata state, and cleanup remains a later host sweep.
    """

    owner_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    expected_version: int
    digest: str
    content_ref: str
    evidence_digest: str
    reason: ArtifactTombstoneReason
    tombstoned_at: datetime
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


@dataclass(frozen=True, slots=True)
class RetainedPostBackupAttempt:
    """One attempt that exists only in retained host records, not in the snapshot.

    A verified backup is a point-in-time copy. Work that was authorized (and
    possibly dispatched) after the snapshot was taken leaves no row inside the
    restored file, so a host that only looks at the snapshot cannot see it and
    cannot tell whether it completed. This type is the typed, exact declaration
    of such an attempt: the effect, attempt sequence, invocation and claim
    digest the host retained, the conservative disposition of what happened, and
    the window in which the host still considers that evidence current.

    Attempts are keyed by the run they belong to (via the enclosing
    :class:`RestoreRunReconciliationEvidence`). An attempt that is present in
    the snapshot is not a post-backup attempt and is refused here.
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
class RetainedPostBackupRun:
    """A run that exists only in retained host records, never in the snapshot.

    A verified backup is a point-in-time copy. A run started after the snapshot
    was taken leaves no ``sessions``/``runs`` row and no effect row inside the
    restored file, so the snapshot inventory cannot see it at all. The host may
    still hold the claims it authorized for that run, and those claims must be
    fenced before anything resumes. This type declares that exact run and the
    exact attempts the host retained for it.

    The merge never fabricates snapshot rows for such a run: no session, run,
    task or effect row is inserted. Only the restore ledger records the claim
    invalidations and a conservative disposition, so the file stays a truthful
    copy of the backup while the retained claims are durably fenced.
    """

    scope: RecoveryEffectScope
    attempts: tuple[RetainedPostBackupAttempt, ...]


@dataclass(frozen=True, slots=True)
class RestoreUnresolvedAttempt:
    """One attempt the quarantined snapshot left without a final outcome."""

    effect_id: UUID
    attempt_sequence: int
    invocation_id: UUID
    claim_digest: str
    state: str


@dataclass(frozen=True, slots=True)
class RestoreRunInventory:
    """What one run inside the quarantined snapshot requires to be reconciled."""

    scope: RecoveryEffectScope
    effect_ids: tuple[UUID, ...]
    unresolved: tuple[RestoreUnresolvedAttempt, ...]


@dataclass(frozen=True, slots=True)
class RestoreSnapshotInventory:
    """The complete effect-journal scope of one quarantined restored file.

    Derived from the restored file itself, never from the caller's belief about
    it. ``digest`` is the exact value retained evidence must echo, so evidence
    assembled for a different or older snapshot cannot be admitted.
    """

    marker: RestoreQuarantineMarker
    runs: tuple[RestoreRunInventory, ...]
    digest: str


@dataclass(frozen=True, slots=True)
class RestoreRunReconciliationEvidence:
    """Retained evidence answering one run of the restored file."""

    bundle: RetainedRestoreEvidence
    post_backup_attempts: tuple[RetainedPostBackupAttempt, ...] = ()


@dataclass(frozen=True, slots=True)
class RestoreReconciliationEvidence:
    """Complete retained evidence for every run of one quarantined snapshot.

    ``inventory_digest`` binds the evidence to the exact inventory of the
    restored file; ``runs`` must answer that inventory run for run.
    ``post_backup_runs`` covers runs the host created after the snapshot was
    taken: they have no row in the file, so they can only be reconciled from
    trusted retained records, and the merge never invents snapshot rows for
    them.
    """

    inventory_digest: str
    runs: tuple[RestoreRunReconciliationEvidence, ...]
    generated_at: datetime
    post_backup_runs: tuple[RetainedPostBackupRun, ...] = ()
    artifact_deletions: tuple[RetainedArtifactDeletion, ...] = ()


@dataclass(frozen=True, slots=True)
class RestoreReconciliationAttestation:
    """A host verdict over one exact whole-snapshot evidence bundle."""

    evidence_digest: str
    marker_digest: str
    provenance_sha256: str
    inventory_digest: str
    run_ids: tuple[UUID, ...]


class RestoreReconciliationAuthority(Protocol):
    """Host-owned verifier of a whole-snapshot reconciliation bundle."""

    def attest(
        self,
        *,
        evidence_digest: str,
        inventory: RestoreSnapshotInventory,
    ) -> RestoreReconciliationAttestation | None:
        """Return the host attestation, or ``None`` when this host cannot vouch."""
        ...


@dataclass(frozen=True, slots=True)
class RestoreArtifactDeletionAttestation:
    """A host verdict over one exact bundle and its exact artifact deletions.

    ``artifact_ids`` is the complete sorted set of artifact ids the host
    actually retained deletion evidence for. It keeps an attestation for the
    effect bundle from being silently reused to authorize artifact deletions
    the host never reviewed.
    """

    bundle_digest: str
    marker_digest: str
    provenance_sha256: str
    inventory_digest: str
    artifact_ids: tuple[UUID, ...]


class RestoreArtifactDeletionAuthority(Protocol):
    """Host-owned verifier of the artifact-deletion half of a restore bundle."""

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        inventory: RestoreSnapshotInventory,
        deletions: tuple[RetainedArtifactDeletion, ...],
    ) -> RestoreArtifactDeletionAttestation | None:
        """Return the host verdict, or ``None`` when this host cannot vouch."""
        ...


@dataclass(frozen=True, slots=True)
class OutstandingRestoreEffect:
    """One effect whose outcome still requires provider evidence or review."""

    scope: RecoveryEffectScope
    effect_id: UUID
    unresolved_attempts: int


@dataclass(frozen=True, slots=True)
class RestoreReconciliationReport:
    """What one whole-snapshot reconciliation transaction recorded.

    An empty ``outstanding`` tuple means every restored effect now has a final
    disposition; it is not a release. The quarantine marker is never removed
    here, ordinary opens keep failing closed, and authorized release remains a
    separate unit.
    """

    marker_digest: str
    inventory_digest: str
    evidence_digest: str
    run_count: int
    outcome_count: int
    claim_count: int
    tombstone_count: int
    post_backup_count: int
    outstanding: tuple[OutstandingRestoreEffect, ...]
    first_merge: bool
    changed: bool
    post_backup_run_count: int = 0
    artifact_deletion_count: int = 0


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
    if hostfs.stat(parent).st_mode & 0o022:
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


def _validate_evidence_fields(
    *,
    disposition: RetainedEffectDisposition,
    evidence_kind: EvidenceKind,
    trusted_executor: bool,
    evidence_digest: str,
    observed_at: datetime,
    expires_at: datetime,
    now: datetime,
) -> None:
    """Validate the time and trust fields that any retained outcome carries."""
    _require_digest(evidence_digest, "evidence digest")
    observed = _require_utc(observed_at, "observation time")
    expiry = _require_utc(expires_at, "evidence expiry")
    if observed > now:
        raise RestoreEvidenceRefused("retained outcome was observed after the trusted clock")
    if now >= expiry:
        raise RestoreEvidenceRefused("retained outcome evidence has expired")
    if observed > expiry:
        raise RestoreEvidenceRefused("retained outcome evidence expires before it was observed")
    expected_kind, expected_trust = _DISPOSITION_RULES[disposition]
    if evidence_kind is not expected_kind:
        raise RestoreEvidenceRefused(
            "retained outcome disposition is not supported by its evidence kind"
        )
    if expected_trust is not None and trusted_executor is not expected_trust:
        raise RestoreEvidenceRefused(
            "retained outcome disposition requires the matching executor trust"
        )
    if disposition is RetainedEffectDisposition.DISPATCH_CONFIRMED and not trusted_executor:
        raise RestoreEvidenceRefused("a confirmed outcome requires a trusted executor")


def _validate_post_backup(
    attempts: tuple[RetainedPostBackupAttempt, ...],
    *,
    persisted: dict[UUID, dict[int, _PersistedAttempt]],
    now: datetime,
) -> None:
    """Validate attempts that exist only in retained host records.

    Such an attempt must not also be in the snapshot (that would contradict the
    file), must be unique, and must carry the same exact digests, trust and
    validity window as any other retained outcome.
    """
    seen: set[tuple[UUID, int]] = set()
    for attempt in attempts:
        if attempt.attempt_sequence < 1:
            raise RestoreEvidenceRefused("retained post-backup attempt sequence is invalid")
        key = (attempt.effect_id, attempt.attempt_sequence)
        if key in seen:
            raise RestoreEvidenceRefused("retained evidence holds duplicate post-backup attempts")
        seen.add(key)
        if attempt.attempt_sequence in persisted.get(attempt.effect_id, {}):
            raise RestoreEvidenceRefused(
                "retained post-backup attempt is already recorded in the snapshot"
            )
        _require_digest(attempt.claim_digest, "claim digest")
        _validate_evidence_fields(
            disposition=attempt.disposition,
            evidence_kind=attempt.evidence_kind,
            trusted_executor=attempt.trusted_executor,
            evidence_digest=attempt.evidence_digest,
            observed_at=attempt.observed_at,
            expires_at=attempt.expires_at,
            now=now,
        )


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
    _validate_evidence_fields(
        disposition=outcome.disposition,
        evidence_kind=outcome.evidence_kind,
        trusted_executor=outcome.trusted_executor,
        evidence_digest=outcome.evidence_digest,
        observed_at=outcome.observed_at,
        expires_at=outcome.expires_at,
        now=now,
    )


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
    post_backup: tuple[RetainedPostBackupAttempt, ...] = (),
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
    _validate_post_backup(post_backup, persisted=attempts, now=now)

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
    for attempt in post_backup:
        incoming_claims[(attempt.effect_id, attempt.attempt_sequence)] = (
            attempt.invocation_id,
            attempt.claim_digest,
            attempt.disposition.value,
            attempt.disposition.resolved,
        )
        classes_by_effect.setdefault(attempt.effect_id, []).append(attempt.disposition)
    incoming_tombstones = {
        (tombstone.kind.value, tombstone.resource_digest): (
            f"{tombstone.tombstone_digest}\x00{_utc_text(tombstone.revoked_at)}"
        )
        for tombstone in evidence.tombstones
    }
    return _persist_merge(
        connection,
        scope=scope,
        marker=marker,
        provenance=provenance,
        evidence_digest=bundle_digest,
        incoming_claims=incoming_claims,
        classes_by_effect=classes_by_effect,
        incoming_tombstones=incoming_tombstones,
        outcome_count=len(evidence.outcomes) + len(post_backup),
        tombstones=evidence.tombstones,
        now=now,
    )


def _persist_merge(
    connection: sqlite3.Connection,
    *,
    scope: RecoveryEffectScope,
    marker: RestoreQuarantineMarker,
    provenance: str,
    evidence_digest: str,
    incoming_claims: dict[tuple[UUID, int], tuple[UUID, str, str, bool]],
    classes_by_effect: dict[UUID, list[RetainedEffectDisposition]],
    incoming_tombstones: dict[tuple[str, str], str],
    outcome_count: int,
    tombstones: tuple[RetainedTombstone, ...],
    now: datetime,
) -> RestoreEvidenceMergeReport:
    """Write one scope's validated evidence inside the enclosing transaction.

    Shared by the snapshot-run merge and the retained post-backup-run merge. It
    reads only the restore ledger for this exact scope, enforces monotonicity
    against what was already merged, and never touches ``sessions``, ``runs``,
    ``tasks`` or the effect journal.
    """
    incoming_dispositions: dict[UUID, str] = {}
    unresolved_counts: dict[UUID, int] = {}
    for effect_id, classes in classes_by_effect.items():
        disposition, open_attempts = _effect_disposition(classes)
        incoming_dispositions[effect_id] = disposition
        unresolved_counts[effect_id] = open_attempts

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
    for tombstone in tombstones:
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
                outcome_count,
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
                outcome_count,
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


def _open_reader(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{path.as_uri()}?mode=ro",
        uri=True,
        timeout=_BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def _inventory_digest(
    marker: RestoreQuarantineMarker, runs: tuple[RestoreRunInventory, ...]
) -> str:
    parts: list[str] = [
        "yantra-restore-inventory",
        marker.provenance_sha256,
        str(marker.source_schema_version),
        marker.marker_digest,
    ]
    for run in runs:
        scope = run.scope
        parts.extend(("run", str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)))
        for effect_id in run.effect_ids:
            parts.extend(("effect", str(effect_id)))
        for attempt in run.unresolved:
            parts.extend(
                (
                    "attempt",
                    str(attempt.effect_id),
                    str(attempt.attempt_sequence),
                    str(attempt.invocation_id),
                    attempt.claim_digest,
                    attempt.state,
                )
            )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _read_inventory(
    connection: sqlite3.Connection, *, marker: RestoreQuarantineMarker
) -> RestoreSnapshotInventory:
    """Read the complete effect-journal scope of one quarantined snapshot."""
    _require_effect_journal(connection)
    rows = connection.execute(
        "SELECT e.owner_id, e.tenant_id, e.run_id, e.effect_id,"
        " a.sequence, a.invocation_id, a.state, a.claim_digest"
        " FROM effect_journal_effect AS e"
        " LEFT JOIN effect_journal_attempt AS a"
        "   ON a.owner_id = e.owner_id AND a.tenant_id = e.tenant_id"
        "  AND a.effect_id = e.effect_id"
        " ORDER BY e.owner_id, e.tenant_id, e.run_id, e.effect_id, a.sequence"
    ).fetchall()

    runs: dict[tuple[UUID, UUID, UUID], tuple[list[UUID], list[RestoreUnresolvedAttempt]]] = {}
    for (
        owner_text,
        tenant_text,
        run_text,
        effect_text,
        sequence,
        invocation_text,
        state,
        claim_digest,
    ) in rows:
        try:
            owner_id = UUID(str(owner_text))
            tenant_id = UUID(str(tenant_text))
            run_id = UUID(str(run_text))
            effect_id = UUID(str(effect_text))
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused(
                "restored effect journal metadata is not readable"
            ) from exc
        key = (owner_id, tenant_id, run_id)
        effects, unresolved = runs.setdefault(key, ([], []))
        if effect_id not in effects:
            effects.append(effect_id)
        if sequence is None:
            continue
        try:
            attempt_sequence = int(str(sequence))
            invocation_id = UUID(str(invocation_text))
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused(
                "restored effect attempt metadata is not readable"
            ) from exc
        if attempt_sequence < 1:
            raise RestoreEvidenceRefused("restored effect attempt sequence is invalid")
        state_text = str(state)
        if state_text not in _UNRESOLVED_ATTEMPT_STATES:
            if state_text in _RESOLVED_ATTEMPT_STATES:
                continue
            raise RestoreEvidenceRefused(
                "restored snapshot records an attempt state that cannot be classified"
            )
        unresolved.append(
            RestoreUnresolvedAttempt(
                effect_id=effect_id,
                attempt_sequence=attempt_sequence,
                invocation_id=invocation_id,
                claim_digest=str(claim_digest),
                state=state_text,
            )
        )

    inventory_runs: list[RestoreRunInventory] = []
    for owner_id, tenant_id, run_id in sorted(
        runs, key=lambda item: (str(item[0]), str(item[1]), str(item[2]))
    ):
        effects, unresolved = runs[(owner_id, tenant_id, run_id)]
        inventory_runs.append(
            RestoreRunInventory(
                scope=RecoveryEffectScope(owner_id=owner_id, tenant_id=tenant_id, run_id=run_id),
                effect_ids=tuple(sorted(effects, key=str)),
                unresolved=tuple(
                    sorted(
                        unresolved,
                        key=lambda item: (str(item.effect_id), item.attempt_sequence),
                    )
                ),
            )
        )
    frozen = tuple(inventory_runs)
    return RestoreSnapshotInventory(
        marker=marker,
        runs=frozen,
        digest=_inventory_digest(marker, frozen),
    )


def read_restore_snapshot_inventory(
    connection: sqlite3.Connection, *, marker: RestoreQuarantineMarker
) -> RestoreSnapshotInventory:
    """Read the restore inventory over an already-open connection.

    Companion modules that already hold a writer lock (for example authorized
    release) use this to re-derive the inventory inside their own transaction.
    The caller owns the connection; this function only reads.
    """
    return _read_inventory(connection, marker=marker)


def inspect_restore_effect_inventory(
    database: str | os.PathLike[str],
) -> RestoreSnapshotInventory:
    """Read the reconciliation scope of a quarantined restored file, read-only.

    The inventory comes from the restored file itself: every run that has an
    effect row, every effect id, and every attempt that is still unresolved.
    Evidence must echo :attr:`RestoreSnapshotInventory.digest`, so a bundle
    assembled for another snapshot (or for an incomplete view of this one)
    cannot be admitted. A file without the durable quarantine marker, without an
    effect journal, or with an unreadable attempt state is refused.
    """
    path = _validate_path(database)
    connection = _open_reader(path)
    try:
        try:
            marker = read_quarantine_marker(connection)
        except SQLiteQuarantineMarkerError as exc:
            raise RestoreEvidenceRefused("restore quarantine marker is not valid") from exc
        if marker is None:
            raise RestoreEvidenceRefused("database is not a quarantined restored snapshot")
        return _read_inventory(connection, marker=marker)
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _post_backup_digest_parts(attempt: RetainedPostBackupAttempt) -> tuple[str, ...]:
    return (
        "post-backup",
        str(attempt.effect_id),
        str(attempt.attempt_sequence),
        str(attempt.invocation_id),
        attempt.claim_digest,
        attempt.disposition.value,
        attempt.evidence_kind.value,
        attempt.evidence_digest,
        "trusted" if attempt.trusted_executor else "untrusted",
        _utc_text(attempt.observed_at),
        _utc_text(attempt.expires_at),
    )


def _run_evidence_digest(entry: RestoreRunReconciliationEvidence) -> str:
    """Digest one run's answer, including any post-backup-only attempts.

    With no post-backup attempts this is exactly
    :func:`canonical_retained_evidence_digest` over the bundle, so a run-level
    merge keeps the established evidence identity.
    """
    bundle_digest = canonical_retained_evidence_digest(entry.bundle)
    if not entry.post_backup_attempts:
        return bundle_digest
    parts: list[str] = ["yantra-restore-run-reconciliation", bundle_digest]
    for attempt in sorted(
        entry.post_backup_attempts,
        key=lambda item: (str(item.effect_id), item.attempt_sequence),
    ):
        parts.extend(_post_backup_digest_parts(attempt))
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _post_backup_run_digest(run: RetainedPostBackupRun) -> str:
    """Digest one retained post-backup run: its exact scope and attempts."""
    scope = run.scope
    parts: list[str] = [
        "yantra-restore-post-backup-run",
        str(scope.owner_id),
        str(scope.tenant_id),
        str(scope.run_id),
    ]
    for attempt in sorted(
        run.attempts, key=lambda item: (str(item.effect_id), item.attempt_sequence)
    ):
        parts.extend(_post_backup_digest_parts(attempt))
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def canonical_restore_reconciliation_digest(evidence: RestoreReconciliationEvidence) -> str:
    """Return the canonical digest of one whole-snapshot reconciliation bundle."""
    parts: list[str] = [
        "yantra-restore-reconciliation-evidence",
        evidence.inventory_digest,
        _utc_text(evidence.generated_at),
    ]
    for entry in sorted(evidence.runs, key=lambda item: str(item.bundle.scope.run_id)):
        scope = entry.bundle.scope
        parts.extend(
            (
                "run",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                _run_evidence_digest(entry),
            )
        )
    for run in sorted(evidence.post_backup_runs, key=lambda item: str(item.scope.run_id)):
        scope = run.scope
        parts.extend(
            (
                "post-backup-run",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                _post_backup_run_digest(run),
            )
        )
    for deletion in sorted(evidence.artifact_deletions, key=lambda item: str(item.artifact_id)):
        parts.extend(
            (
                "artifact-deletion",
                str(deletion.owner_id),
                str(deletion.tenant_id),
                str(deletion.artifact_id),
                str(deletion.expected_version),
                deletion.digest,
                deletion.content_ref,
                deletion.evidence_digest,
                deletion.reason.value,
                _utc_text(deletion.tombstoned_at),
                "" if deletion.expires_at is None else _utc_text(deletion.expires_at),
            )
        )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _require_reconciliation_authority(
    authority: RestoreReconciliationAuthority | None,
    *,
    evidence_digest: str,
    inventory: RestoreSnapshotInventory,
    run_ids: tuple[UUID, ...],
) -> None:
    """Require a host verdict over the exact whole-snapshot bundle and inventory.

    ``run_ids`` is every run the bundle answers: the restored runs in inventory
    order, then any retained post-backup-only runs. A verdict that omits a
    post-backup run the host did not actually retain is refused, so later-only
    evidence cannot be smuggled in under an attestation for the snapshot alone.
    """
    if authority is None:
        raise RestoreEvidenceRefused(
            "retained evidence requires a host-owned attestation authority"
        )
    try:
        attestation = authority.attest(evidence_digest=evidence_digest, inventory=inventory)
    except Exception as exc:
        raise RestoreEvidenceRefused(
            "host evidence authority could not attest the retained bundle"
        ) from exc
    if attestation is None:
        raise RestoreEvidenceRefused("host evidence authority did not attest the retained bundle")
    marker = inventory.marker
    if (
        attestation.evidence_digest != evidence_digest
        or attestation.inventory_digest != inventory.digest
        or attestation.marker_digest != marker.marker_digest
        or attestation.provenance_sha256 != marker.provenance_sha256
        or attestation.run_ids != run_ids
    ):
        raise RestoreEvidenceRefused(
            "host evidence authority attested a different bundle, marker or scope"
        )


def _require_artifact_deletion_authority(
    authority: RestoreArtifactDeletionAuthority | None,
    *,
    bundle_digest: str,
    marker: RestoreQuarantineMarker,
    inventory: RestoreSnapshotInventory,
    deletions: tuple[RetainedArtifactDeletion, ...],
) -> None:
    """Require a host verdict over the exact bundle and exact artifact ids.

    A bundle without artifact deletions needs no artifact authority. A bundle
    with deletions refuses an absent authority, a negative verdict, or a verdict
    that echoes different artifact ids, so effect reconciliation alone can never
    authorize a revocation.
    """
    if not deletions:
        return
    if authority is None:
        raise RestoreEvidenceRefused(
            "retained artifact deletions require a host-owned attestation authority"
        )
    expected_ids = tuple(sorted((deletion.artifact_id for deletion in deletions), key=str))
    try:
        attestation = authority.attest(
            bundle_digest=bundle_digest,
            marker=marker,
            inventory=inventory,
            deletions=deletions,
        )
    except Exception as exc:
        raise RestoreEvidenceRefused(
            "host artifact authority could not attest the retained deletions"
        ) from exc
    if attestation is None:
        raise RestoreEvidenceRefused(
            "host artifact authority did not attest the retained deletions"
        )
    if (
        attestation.bundle_digest != bundle_digest
        or attestation.marker_digest != marker.marker_digest
        or attestation.provenance_sha256 != marker.provenance_sha256
        or attestation.inventory_digest != inventory.digest
        or attestation.artifact_ids != expected_ids
    ):
        raise RestoreEvidenceRefused(
            "host artifact authority attested a different bundle, marker or artifact set"
        )


def _existing_artifact_deletions(
    connection: sqlite3.Connection,
    *,
    owner_id: UUID,
    tenant_id: UUID,
) -> dict[UUID, tuple[object, ...]]:
    """Read this principal's durable deletion ledger, if one was applied."""
    if not _table_present(connection, _ARTIFACT_DELETION_TABLE):
        return {}
    _require_table_shape(connection, _ARTIFACT_DELETION_TABLE)
    rows = connection.execute(
        "SELECT artifact_id, expected_version, resulting_version, content_ref, digest,"
        " evidence_digest, reason, tombstoned_at, marker_digest"
        " FROM yantra_restore_artifact_deletion"
        " WHERE owner_id = ? AND tenant_id = ?",
        (str(owner_id), str(tenant_id)),
    ).fetchall()
    result: dict[UUID, tuple[object, ...]] = {}
    for row in rows:
        try:
            artifact_id = UUID(str(row[0]))
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused(
                "persisted restore artifact deletion rows are not readable"
            ) from exc
        result[artifact_id] = tuple(row)
    return result


def _artifact_deletion_matches(
    existing: tuple[object, ...],
    *,
    deletion: RetainedArtifactDeletion,
    marker_digest: str,
) -> bool:
    return (
        int(str(existing[1])) == deletion.expected_version
        and int(str(existing[2])) == deletion.expected_version + 1
        and str(existing[3]) == deletion.content_ref
        and str(existing[4]) == deletion.digest
        and str(existing[5]) == deletion.evidence_digest
        and str(existing[6]) == deletion.reason.value
        and str(existing[7]) == _utc_text(deletion.tombstoned_at)
        and str(existing[8]) == marker_digest
    )


def _apply_artifact_deletions(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    deletions: tuple[RetainedArtifactDeletion, ...],
    now: datetime,
) -> tuple[int, bool]:
    """Validate and apply exact attested artifact revocations atomically.

    Every proposal must match one current ``artifact_metadata`` row on owner,
    tenant, artifact id, version, content digest, normalized reference and the
    immutable evidence digest that covers its lineage. A mismatch, a missing or
    foreign artifact, an expired proposal, a duplicate or an unreadable ledger
    refuses before any write; the enclosing transaction then rolls back every
    other change too. Only the exact row is tombstoned, so another artifact
    aliasing the same content stays active and readable. No bytes are removed.
    """
    existing = _existing_artifact_deletions(
        connection, owner_id=principal.owner_id, tenant_id=principal.tenant_id
    )
    if not deletions:
        if existing:
            raise RestoreEvidenceConflict(
                "retained evidence cannot withdraw a previously applied artifact deletion"
            )
        return 0, False
    if not _table_present(connection, "artifact_metadata"):
        raise RestoreEvidenceRefused(
            "restored snapshot has no artifact metadata to revoke; quarantine is preserved"
        )

    seen: set[UUID] = set()
    to_apply: list[RetainedArtifactDeletion] = []
    for deletion in deletions:
        if deletion.owner_id != principal.owner_id or deletion.tenant_id != principal.tenant_id:
            raise RestoreEvidenceRefused(
                "retained artifact deletion is outside the authenticated owner/tenant scope"
            )
        if deletion.artifact_id in seen:
            raise RestoreEvidenceRefused(
                "retained evidence holds duplicate deletions for one artifact"
            )
        seen.add(deletion.artifact_id)
        digest = _require_digest(deletion.digest, "artifact digest")
        evidence_digest = _require_digest(deletion.evidence_digest, "artifact evidence digest")
        if digest != deletion.digest or evidence_digest != deletion.evidence_digest:
            raise RestoreEvidenceRefused(
                "retained artifact digests must be lowercase SHA-256 hex values"
            )
        try:
            expected_ref = normalize_content_ref(digest)
            # Reuse the metadata request's bounded validation; the tombstone is
            # applied only after every proposal has been validated.
            ArtifactTombstoneRequest(
                artifact_id=deletion.artifact_id,
                expected_version=deletion.expected_version,
                reason=deletion.reason,
                tombstoned_at=deletion.tombstoned_at,
                expected_digest=digest,
                expected_evidence_digest=evidence_digest,
            )
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused(
                "retained artifact deletion is not a valid tombstone request"
            ) from exc
        if deletion.content_ref != expected_ref:
            raise RestoreEvidenceRefused(
                "retained artifact content reference is not the exact normalized form"
            )
        tombstoned_at = _require_utc(deletion.tombstoned_at, "artifact tombstone time")
        if tombstoned_at > now:
            raise RestoreEvidenceRefused(
                "retained artifact deletion was recorded after the trusted clock"
            )
        if deletion.expires_at is not None:
            expires_at = _require_utc(deletion.expires_at, "artifact deletion expiry")
            if now >= expires_at:
                raise RestoreEvidenceRefused("retained artifact deletion evidence has expired")
            if tombstoned_at > expires_at:
                raise RestoreEvidenceRefused(
                    "retained artifact deletion expires before it was recorded"
                )

        try:
            record = load_artifact_metadata_record(
                connection,
                owner_id=deletion.owner_id,
                tenant_id=deletion.tenant_id,
                artifact_id=deletion.artifact_id,
            )
        except ArtifactMetadataNotFound:
            raise RestoreEvidenceRefused(
                "retained artifact deletion names an artifact that is not in the restored snapshot"
            ) from None
        except ArtifactMetadataIntegrityError:
            raise RestoreEvidenceRefused(
                "restored artifact metadata does not match its immutable evidence"
            ) from None
        except ArtifactMetadataError:
            raise RestoreEvidenceRefused("restored artifact metadata is not readable") from None

        if (
            record.digest != digest
            or record.content_ref != expected_ref
            or record.evidence_digest != evidence_digest
        ):
            raise RestoreEvidenceRefused(
                "retained artifact deletion does not match the restored artifact evidence"
            )

        previous = existing.get(deletion.artifact_id)
        if previous is not None:
            if not _artifact_deletion_matches(
                previous, deletion=deletion, marker_digest=marker.marker_digest
            ):
                raise RestoreEvidenceConflict(
                    "retained evidence contradicts a previously applied artifact deletion"
                )
            if (
                record.state != ArtifactMetadataState.TOMBSTONED
                or record.version != deletion.expected_version + 1
            ):
                raise RestoreEvidenceRefused(
                    "the restored artifact does not match its recorded deletion"
                )
            row = connection.execute(
                "SELECT tombstoned_at, tombstone_reason FROM artifact_metadata"
                " WHERE owner_id = ? AND tenant_id = ? AND artifact_id = ?",
                (
                    str(deletion.owner_id),
                    str(deletion.tenant_id),
                    str(deletion.artifact_id),
                ),
            ).fetchone()
            if (
                row is None
                or str(row[0]) != _utc_text(deletion.tombstoned_at)
                or str(row[1]) != deletion.reason.value
            ):
                raise RestoreEvidenceRefused(
                    "the restored artifact does not match its recorded deletion"
                )
            continue

        if record.state != ArtifactMetadataState.ACTIVE:
            raise RestoreEvidenceRefused(
                "restored artifact is already tombstoned without a matching deletion record"
            )
        if record.version != deletion.expected_version:
            raise RestoreEvidenceRefused(
                "retained artifact deletion version does not match the restored artifact"
            )
        if tombstoned_at < record.registered_at:
            raise RestoreEvidenceRefused(
                "retained artifact deletion precedes the restored artifact registration"
            )
        to_apply.append(deletion)

    if set(existing) - seen:
        raise RestoreEvidenceConflict(
            "retained evidence cannot withdraw a previously applied artifact deletion"
        )
    if not to_apply:
        return len(deletions), False

    connection.execute(_ARTIFACT_DELETION_CREATE)
    _require_table_shape(connection, _ARTIFACT_DELETION_TABLE)
    now_text = _utc_text(now)
    for deletion in to_apply:
        try:
            tombstone_artifact_metadata_in_transaction(
                connection,
                principal=principal,
                request=ArtifactTombstoneRequest(
                    artifact_id=deletion.artifact_id,
                    expected_version=deletion.expected_version,
                    reason=deletion.reason,
                    tombstoned_at=deletion.tombstoned_at,
                    expected_digest=deletion.digest,
                    expected_evidence_digest=deletion.evidence_digest,
                ),
            )
        except ArtifactMetadataError as exc:
            raise RestoreEvidenceRefused(
                "restored artifact could not be revoked atomically"
            ) from exc
        connection.execute(
            "INSERT INTO yantra_restore_artifact_deletion"
            " (owner_id, tenant_id, artifact_id, expected_version, resulting_version,"
            "  content_ref, digest, evidence_digest, reason, tombstoned_at,"
            "  marker_digest, applied_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(deletion.owner_id),
                str(deletion.tenant_id),
                str(deletion.artifact_id),
                deletion.expected_version,
                deletion.expected_version + 1,
                deletion.content_ref,
                deletion.digest,
                deletion.evidence_digest,
                deletion.reason.value,
                _utc_text(deletion.tombstoned_at),
                marker.marker_digest,
                now_text,
            ),
        )
    return len(deletions), True


def _require_run_coverage(
    evidence: RestoreReconciliationEvidence,
    *,
    principal: Principal,
    inventory: RestoreSnapshotInventory,
) -> dict[UUID, RestoreRunReconciliationEvidence]:
    """Require evidence that answers the snapshot run for run, exactly once."""
    expected = {run.scope.run_id: run for run in inventory.runs}
    by_run: dict[UUID, RestoreRunReconciliationEvidence] = {}
    for entry in evidence.runs:
        scope = entry.bundle.scope
        _require_scope(principal, scope)
        if scope.run_id in by_run:
            raise RestoreEvidenceRefused(
                "retained evidence holds duplicate coverage for one restored run"
            )
        expected_run = expected.get(scope.run_id)
        if expected_run is None:
            raise RestoreEvidenceRefused(
                "retained evidence covers a run that is not in the restored snapshot"
            )
        if expected_run.scope != scope:
            raise RestoreEvidenceRefused(
                "retained evidence scope does not match the restored snapshot"
            )
        if entry.bundle.provenance_sha256 != inventory.marker.provenance_sha256:
            raise RestoreEvidenceRefused(
                "retained evidence provenance does not match the quarantine marker"
            )
        if len(
            {
                (attempt.effect_id, attempt.attempt_sequence)
                for attempt in entry.post_backup_attempts
            }
        ) != len(entry.post_backup_attempts):
            raise RestoreEvidenceRefused("retained evidence holds duplicate post-backup attempts")
        by_run[scope.run_id] = entry
    missing = set(expected) - set(by_run)
    if missing:
        raise RestoreEvidenceRefused(
            "retained evidence does not cover every run in the restored snapshot"
        )
    effect_runs = {
        effect_id: run_id for run_id, run in expected.items() for effect_id in run.effect_ids
    }
    for run_id, entry in by_run.items():
        for attempt in entry.post_backup_attempts:
            if effect_runs.setdefault(attempt.effect_id, run_id) != run_id:
                raise RestoreEvidenceRefused(
                    "retained post-backup attempt belongs to another restored run"
                )
    return by_run


def _require_post_backup_runs(
    evidence: RestoreReconciliationEvidence,
    *,
    principal: Principal,
    inventory: RestoreSnapshotInventory,
) -> tuple[RetainedPostBackupRun, ...]:
    """Validate runs the host says existed only after the backup.

    These runs are not in the restored file and must never be invented there.
    The checks are structural and happen before the writer lock; the exact
    time/trust validation of their attempts runs inside the transaction. A
    later-only run must:
    * be owned by the authenticated principal;
    * be absent from the restored inventory and carry at least one attempt;
    * be declared once, with no duplicate attempt key and no effect id that
      belongs to the snapshot or to a different later-only run (several distinct
      attempt sequences for one effect inside the same run are allowed);
    * carry each exact claim digest at most once, so one authorization is never
      fenced twice under different attempts.
    """
    expected_runs = {run.scope.run_id: run for run in inventory.runs}
    # Every effect id already spoken for maps to the one run that owns it. A
    # later-only run may add more attempt sequences for an effect it already
    # owns, but never claim an effect that belongs to the snapshot or to a
    # different later-only run: the disposition ledger is keyed per effect.
    effect_owner: dict[UUID, UUID] = {
        effect_id: run_id for run_id, run in expected_runs.items() for effect_id in run.effect_ids
    }
    snapshot_claims = {attempt.claim_digest for run in inventory.runs for attempt in run.unresolved}
    for entry in evidence.runs:
        for attempt in entry.post_backup_attempts:
            effect_owner.setdefault(attempt.effect_id, entry.bundle.scope.run_id)
            snapshot_claims.add(attempt.claim_digest)
    seen_runs: set[UUID] = set()
    seen_attempts: set[tuple[UUID, int]] = set()
    seen_claims: set[str] = snapshot_claims
    declared: list[RetainedPostBackupRun] = []
    for run in evidence.post_backup_runs:
        _require_scope(principal, run.scope)
        run_id = run.scope.run_id
        if run_id in seen_runs:
            raise RestoreEvidenceRefused(
                "retained evidence holds duplicate coverage for one post-backup run"
            )
        seen_runs.add(run_id)
        if run_id in expected_runs:
            raise RestoreEvidenceRefused(
                "a retained post-backup run is already present in the restored snapshot"
            )
        if not run.attempts:
            raise RestoreEvidenceRefused("a retained post-backup run carries no retained attempts")
        for attempt in run.attempts:
            if attempt.attempt_sequence < 1:
                raise RestoreEvidenceRefused("retained post-backup attempt sequence is invalid")
            key = (attempt.effect_id, attempt.attempt_sequence)
            if key in seen_attempts:
                raise RestoreEvidenceRefused(
                    "retained evidence holds duplicate post-backup attempts"
                )
            seen_attempts.add(key)
            owner = effect_owner.get(attempt.effect_id)
            if owner is None:
                effect_owner[attempt.effect_id] = run_id
            elif owner != run_id:
                if owner in expected_runs:
                    raise RestoreEvidenceRefused(
                        "a retained post-backup effect is already known to the restored snapshot"
                    )
                raise RestoreEvidenceRefused(
                    "a retained post-backup effect belongs to another post-backup run"
                )
            claim_digest = _require_digest(attempt.claim_digest, "claim digest")
            if claim_digest in seen_claims:
                raise RestoreEvidenceRefused(
                    "retained evidence reuses one claim for more than one attempt"
                )
            seen_claims.add(claim_digest)
        declared.append(run)
    return tuple(sorted(declared, key=lambda item: str(item.scope.run_id)))


def _require_durable_scope_coverage(
    connection: sqlite3.Connection,
    *,
    inventory: RestoreSnapshotInventory,
    post_backup_runs: tuple[RetainedPostBackupRun, ...],
    marker: RestoreQuarantineMarker,
) -> None:
    """Refuse a bundle that would withdraw a scope already merged in this file.

    The snapshot inventory cannot see the restore ledger, so a host that only
    reads the file would compute an inventory that a re-merge of live later-only
    runs also answers. Without this check a newer, fully attested bundle could
    omit a previously merged later-only run and quietly drop its claims and its
    ``outstanding`` entry. The durable scopes are read under the writer lock,
    before any mutation, and every scope that is not a snapshot run must still
    be declared with its exact owner/tenant/run.
    """
    if not _table_present(connection, _MERGE_TABLE):
        return
    rows = connection.execute(
        "SELECT owner_id, tenant_id, run_id, provenance_sha256, marker_digest"
        " FROM yantra_restore_evidence_merge"
    ).fetchall()
    inventory_scopes = {run.scope.run_id: run.scope for run in inventory.runs}
    declared_later = {run.scope.run_id: run.scope for run in post_backup_runs}
    for owner_text, tenant_text, run_text, provenance, marker_digest in rows:
        try:
            owner_id = UUID(str(owner_text))
            tenant_id = UUID(str(tenant_text))
            run_id = UUID(str(run_text))
        except (ValueError, TypeError) as exc:
            raise RestoreEvidenceRefused("persisted restore merge rows are not readable") from exc
        if str(provenance) != marker.provenance_sha256:
            raise RestoreEvidenceConflict(
                "the restored file holds merge state from another restore provenance"
            )
        if str(marker_digest) != marker.marker_digest:
            raise RestoreEvidenceConflict(
                "the restored file holds merge state for another quarantine marker"
            )
        scope = inventory_scopes.get(run_id)
        if scope is not None:
            if scope.owner_id != owner_id or scope.tenant_id != tenant_id:
                raise RestoreEvidenceConflict(
                    "a previously merged snapshot scope no longer matches the inventory"
                )
            continue
        declared = declared_later.get(run_id)
        if declared is None:
            raise RestoreEvidenceConflict(
                "retained evidence cannot withdraw a previously merged post-backup run"
            )
        if declared.owner_id != owner_id or declared.tenant_id != tenant_id:
            raise RestoreEvidenceConflict(
                "retained evidence contradicts a previously merged post-backup scope"
            )


def _outstanding_effects(
    evidence: RestoreReconciliationEvidence,
) -> tuple[OutstandingRestoreEffect, ...]:
    """List every effect whose retained evidence is still not final."""
    outstanding: list[OutstandingRestoreEffect] = []
    effects: list[tuple[RecoveryEffectScope, UUID, list[RetainedEffectDisposition]]] = []
    for entry in evidence.runs:
        classes: dict[UUID, list[RetainedEffectDisposition]] = {}
        for outcome in entry.bundle.outcomes:
            classes.setdefault(outcome.effect_id, []).append(outcome.disposition)
        for attempt in entry.post_backup_attempts:
            classes.setdefault(attempt.effect_id, []).append(attempt.disposition)
        for effect_id, dispositions in classes.items():
            effects.append((entry.bundle.scope, effect_id, dispositions))
    for run in evidence.post_backup_runs:
        classes: dict[UUID, list[RetainedEffectDisposition]] = {}
        for attempt in run.attempts:
            classes.setdefault(attempt.effect_id, []).append(attempt.disposition)
        for effect_id, dispositions in classes.items():
            effects.append((run.scope, effect_id, dispositions))
    for scope, effect_id, dispositions in effects:
        disposition, unresolved = _effect_disposition(dispositions)
        if disposition == _RECONCILING_DISPOSITION:
            outstanding.append(
                OutstandingRestoreEffect(
                    scope=scope,
                    effect_id=effect_id,
                    unresolved_attempts=unresolved,
                )
            )
    outstanding.sort(key=lambda item: (str(item.scope.run_id), str(item.effect_id)))
    return tuple(outstanding)


def reconcile_restored_effect_evidence(
    database: str | os.PathLike[str],
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    evidence: RestoreReconciliationEvidence,
    clock: RestoreEvidenceClock,
    authority: RestoreReconciliationAuthority | None = None,
    artifact_authority: RestoreArtifactDeletionAuthority | None = None,
) -> RestoreReconciliationReport:
    """Reconcile the whole effect journal of one quarantined restored file.

    This is the host entry point that follows the per-run merge. It derives the
    complete restore scope from the file, requires retained evidence that
    answers that scope run for run, and runs every run's merge plus any
    post-backup-only attempts in exactly one ``BEGIN IMMEDIATE`` transaction.
    Anything missing, stale, contradictory, foreign or expired refuses the
    whole call and leaves the file byte-for-byte quarantined.

    A bundle may also carry exact :class:`RetainedArtifactDeletion` proposals.
    They require their own host-owned ``RestoreArtifactDeletionAuthority``
    verdict over the same bundle, marker and inventory, and are applied to the
    exact ``artifact_metadata`` rows through the established tombstone CAS in
    the same transaction. A stale or foreign proposal rolls back the effect
    merges too. Deletion is metadata revocation only: physical bytes are not
    removed and the quarantine marker is never removed here.

    The quarantine marker is never removed here. A report with no
    ``outstanding`` effects is evidence that reconciliation is complete; it is
    not a release, and authorized release remains a separate unit.
    """
    path = _validate_path(database)
    inventory = inspect_restore_effect_inventory(path)
    if inventory.marker != marker:
        raise RestoreEvidenceRefused("supplied quarantine marker does not match the durable marker")
    _require_utc(evidence.generated_at, "generation time")
    if _require_digest(evidence.inventory_digest, "inventory digest") != inventory.digest:
        raise RestoreEvidenceRefused(
            "retained evidence does not answer the current restore inventory"
        )
    by_run = _require_run_coverage(evidence, principal=principal, inventory=inventory)
    post_backup_runs = _require_post_backup_runs(evidence, principal=principal, inventory=inventory)
    attested_run_ids = tuple(run.scope.run_id for run in inventory.runs) + tuple(
        run.scope.run_id for run in post_backup_runs
    )
    evidence_digest = canonical_restore_reconciliation_digest(evidence)

    connection = _open_writer(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            now = _sample_clock(clock)
            _require_reconciliation_authority(
                authority,
                evidence_digest=evidence_digest,
                inventory=inventory,
                run_ids=attested_run_ids,
            )
            _require_artifact_deletion_authority(
                artifact_authority,
                bundle_digest=evidence_digest,
                marker=marker,
                inventory=inventory,
                deletions=evidence.artifact_deletions,
            )
            durable_marker = read_quarantine_marker(connection)
            if durable_marker is None:
                raise RestoreEvidenceRefused("database is not a quarantined restored snapshot")
            if durable_marker != marker:
                raise RestoreEvidenceRefused(
                    "supplied quarantine marker does not match the durable marker"
                )
            durable_inventory = _read_inventory(connection, marker=durable_marker)
            if durable_inventory.digest != inventory.digest:
                raise RestoreEvidenceRefused(
                    "the restored snapshot changed while its inventory was examined"
                )
            report = _reconcile_in_transaction(
                connection,
                principal=principal,
                inventory=inventory,
                evidence=evidence,
                by_run=by_run,
                post_backup_runs=post_backup_runs,
                marker=marker,
                evidence_digest=evidence_digest,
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


def _reconcile_in_transaction(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    inventory: RestoreSnapshotInventory,
    evidence: RestoreReconciliationEvidence,
    by_run: dict[UUID, RestoreRunReconciliationEvidence],
    post_backup_runs: tuple[RetainedPostBackupRun, ...],
    marker: RestoreQuarantineMarker,
    evidence_digest: str,
    now: datetime,
) -> RestoreReconciliationReport:
    _require_durable_scope_coverage(
        connection,
        inventory=inventory,
        post_backup_runs=post_backup_runs,
        marker=marker,
    )
    first_merge = False
    changed = False
    claim_count = 0
    tombstone_count = 0
    post_backup_count = 0
    for run in inventory.runs:
        entry = by_run[run.scope.run_id]
        report = _merge_in_transaction(
            connection,
            marker=marker,
            principal=principal,
            evidence=entry.bundle,
            provenance=marker.provenance_sha256,
            bundle_digest=_run_evidence_digest(entry),
            now=now,
            post_backup=entry.post_backup_attempts,
        )
        first_merge = first_merge or report.first_merge
        changed = changed or report.changed
        claim_count += report.claim_count
        tombstone_count += report.tombstone_count
        post_backup_count += len(entry.post_backup_attempts)
    for later_run in post_backup_runs:
        report = _merge_post_backup_run_in_transaction(
            connection,
            marker=marker,
            principal=principal,
            run=later_run,
            now=now,
        )
        first_merge = first_merge or report.first_merge
        changed = changed or report.changed
        claim_count += report.claim_count
        tombstone_count += report.tombstone_count
        post_backup_count += len(later_run.attempts)
    artifact_deletion_count, artifacts_changed = _apply_artifact_deletions(
        connection,
        marker=marker,
        principal=principal,
        deletions=evidence.artifact_deletions,
        now=now,
    )
    changed = changed or artifacts_changed
    return RestoreReconciliationReport(
        marker_digest=marker.marker_digest,
        inventory_digest=inventory.digest,
        evidence_digest=evidence_digest,
        run_count=len(inventory.runs),
        outcome_count=sum(len(entry.bundle.outcomes) for entry in evidence.runs)
        + post_backup_count,
        claim_count=claim_count,
        tombstone_count=tombstone_count,
        post_backup_count=post_backup_count,
        outstanding=_outstanding_effects(evidence),
        first_merge=first_merge,
        changed=changed,
        post_backup_run_count=len(post_backup_runs),
        artifact_deletion_count=artifact_deletion_count,
    )


def _require_run_absent(connection: sqlite3.Connection, scope: RecoveryEffectScope) -> None:
    """Refuse a later-only run that the restored snapshot actually contains.

    The post-backup path must never be a shortcut past snapshot validation, and
    it must never write into ``runs`` or ``sessions``. If the run is already
    present, its evidence has to answer the inventory instead.
    """
    row = connection.execute("SELECT 1 FROM runs WHERE run_id = ?", (str(scope.run_id),)).fetchone()
    if row is not None:
        raise RestoreEvidenceRefused(
            "a retained post-backup run is already present in the restored snapshot"
        )


def _require_claims_not_in_snapshot(
    connection: sqlite3.Connection,
    *,
    scope: RecoveryEffectScope,
    attempts: tuple[RetainedPostBackupAttempt, ...],
) -> None:
    """Refuse a retained claim digest the restored journal already carries."""
    for attempt in attempts:
        row = connection.execute(
            "SELECT 1 FROM effect_journal_attempt"
            " WHERE owner_id = ? AND tenant_id = ? AND claim_digest = ?",
            (str(scope.owner_id), str(scope.tenant_id), attempt.claim_digest),
        ).fetchone()
        if row is not None:
            raise RestoreEvidenceRefused(
                "retained post-backup evidence reuses a claim recorded in the snapshot"
            )


def _merge_post_backup_run_in_transaction(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    run: RetainedPostBackupRun,
    now: datetime,
) -> RestoreEvidenceMergeReport:
    """Record one later-only run's retained claims without inventing snapshot rows.

    The run has no ``sessions``/``runs`` row and never gains one here. Only the
    restore ledger is written: one durable invalidation per exact claim and one
    conservative disposition per effect. A run that is nevertheless present in
    the file, or a claim digest the journal already stores, is refused.
    """
    scope = run.scope
    _require_scope(principal, scope)
    try:
        durable_marker = read_quarantine_marker(connection)
    except SQLiteQuarantineMarkerError as exc:
        raise RestoreEvidenceRefused("restore quarantine marker is not valid") from exc
    if durable_marker is None:
        raise RestoreEvidenceRefused("database is not a quarantined restored snapshot")
    if durable_marker != marker:
        raise RestoreEvidenceRefused("supplied quarantine marker does not match the durable marker")
    _require_run_absent(connection, scope)
    _validate_post_backup(run.attempts, persisted={}, now=now)
    _require_claims_not_in_snapshot(connection, scope=scope, attempts=run.attempts)

    incoming_claims: dict[tuple[UUID, int], tuple[UUID, str, str, bool]] = {}
    classes_by_effect: dict[UUID, list[RetainedEffectDisposition]] = {}
    for attempt in run.attempts:
        incoming_claims[(attempt.effect_id, attempt.attempt_sequence)] = (
            attempt.invocation_id,
            attempt.claim_digest,
            attempt.disposition.value,
            attempt.disposition.resolved,
        )
        classes_by_effect.setdefault(attempt.effect_id, []).append(attempt.disposition)
    return _persist_merge(
        connection,
        scope=scope,
        marker=marker,
        provenance=marker.provenance_sha256,
        evidence_digest=_post_backup_run_digest(run),
        incoming_claims=incoming_claims,
        classes_by_effect=classes_by_effect,
        incoming_tombstones={},
        outcome_count=len(run.attempts),
        tombstones=(),
        now=now,
    )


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
    "OutstandingRestoreEffect",
    "RestoreArtifactDeletionAttestation",
    "RestoreArtifactDeletionAuthority",
    "RestoreEvidenceConflict",
    "RestoreEvidenceError",
    "RestoreEvidenceMergeReport",
    "RestoreEvidenceRefused",
    "RestoreReconciliationAttestation",
    "RestoreReconciliationAuthority",
    "RestoreReconciliationEvidence",
    "RestoreReconciliationReport",
    "RestoreRunInventory",
    "RestoreRunReconciliationEvidence",
    "RestoreSnapshotInventory",
    "RestoreUnresolvedAttempt",
    "RetainedArtifactDeletion",
    "RetainedEffectDisposition",
    "RetainedEffectOutcome",
    "RetainedEvidenceAttestation",
    "RetainedPostBackupAttempt",
    "RetainedPostBackupRun",
    "RetainedRestoreEvidence",
    "RetainedTombstone",
    "RetainedTombstoneKind",
    "RestoreEvidenceAuthority",
    "RestoreEvidenceClock",
    "canonical_restore_reconciliation_digest",
    "canonical_retained_evidence_digest",
    "inspect_restore_effect_inventory",
    "merge_restored_effect_evidence",
    "read_effect_disposition",
    "read_restore_snapshot_inventory",
    "reconcile_restored_effect_evidence",
    "require_restore_claim_admissible",
]
