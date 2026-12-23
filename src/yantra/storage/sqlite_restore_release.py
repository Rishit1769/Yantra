"""Explicit host-authorized release of a fully reconciled SQLite restore (§12.8, §13.4).

A verified restore stays quarantined until the host has reconciled every
external effect, retained claim, revocation and exact artifact deletion. The
merge modules record that work durably but never remove the marker. This module
is the one seam that may retire it, and only with an explicit host authorization.

What a release requires
-----------------------
* A :class:`RestoreReleaseState` read from the restored file itself. It carries
  the exact quarantine marker, the exact snapshot inventory digest and a
  canonical digest over every durable reconciliation row: merge rows, claim
  invalidations, effect dispositions, generic tombstones and artifact
  deletions. The host attests that exact state digest.
* A host-owned :class:`RestoreReleaseAuthority`. It receives the exact marker,
  inventory and state and returns a :class:`RestoreReleaseAttestation` echoing
  every one of them, the exact run set, the exact artifact-id set and the exact
  set of generic revocations the host can prove an existing consumer enforces.
  An absent authority, a negative verdict, an exception, an expired verdict or
  an attestation for another marker, inventory, run set, artifact set or
  revocation set is refused. A :class:`RestoreReleaseState` or a path alone is
  never enough.
* Under one ``BEGIN IMMEDIATE`` transaction, the marker, inventory and durable
  ledger are re-read and must match the attested state digest exactly. Every
  snapshot run must have a merge row; every unresolved attempt must have its
  exact durable invalidation; every invalidation must be resolved; every effect
  disposition must be final; every later-only scope must remain absent from
  ``sessions``/``runs``; every artifact deletion must still match a tombstoned
  ``artifact_metadata`` row with the exact version, digest, reference, evidence
  and tombstone fields; and every generic tombstone must have a declared
  enforcing consumer. A missing, ambiguous or foreign row refuses the release.

What one release does
---------------------
It inserts one durable ``yantra_restore_release`` audit row and then drops the
``yantra_restore_quarantine`` table in the same transaction, so ordinary opens
succeed only after the whole commit. A refusal or crash before commit rolls
back to the unchanged quarantined file: the marker stays readable, no release
row exists, and every reconciliation row remains. Claim invalidations are never
deleted, so an old claim stays fenced across the release and every restart.

Limits
------
* The marker is cooperative state, not tamper protection: an actor who can
  rewrite the file can remove it without this module. The durable release row
  records that a legitimate release happened for cooperative readers.
* The host authority, clock and artifact store are host wiring. This unit
  contacts no provider, dispatches no effect, removes no artifact bytes and
  performs no physical cleanup.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
    load_artifact_metadata_record,
)
from yantra.storage.effect_sql import RecoveryEffectScope
from yantra.storage.sqlite_restore_memory import (
    MemoryRestoreScope,
    RestoredMemoryDeletionProof,
    RestoredMemoryReleaseState,
    RestoreMemoryAuthority,
    RestoreMemoryConflict,
    RestoreMemoryRefused,
    RetainedMemoryEvidence,
    canonical_retained_memory_evidence_digest,
    read_restored_memory_release_state,
    require_restored_memory_attestation,
    verify_restored_memory_deletion_proof,
)
from yantra.storage.sqlite_restore_quarantine import (
    QUARANTINE_TABLE,
    RestoreQuarantineMarker,
    SQLiteQuarantineMarkerError,
    read_quarantine_marker,
)
from yantra.storage.sqlite_restore_retained_evidence import (
    RestoreEvidenceClock,
    RestoreEvidenceError,
    RestoreRunInventory,
    RestoreSnapshotInventory,
    read_restore_snapshot_inventory,
)

# Companion restore modules own the reconciliation ledger. Release re-reads the
# same tables with their exact expected shape; the names and column order are
# restated here so this module depends only on the public inventory reader.
_ARTIFACT_DELETION_TABLE: Final = "yantra_restore_artifact_deletion"
_CLAIM_TABLE: Final = "yantra_restore_claim_invalidation"
_DISPOSITION_TABLE: Final = "yantra_restore_effect_disposition"
_MERGE_TABLE: Final = "yantra_restore_evidence_merge"
_TOMBSTONE_TABLE: Final = "yantra_restore_tombstone"
_RECONCILING_DISPOSITION: Final = "reconciling"

_TABLE_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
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

_RELEASE_TABLE: Final = "yantra_restore_release"
_RELEASE_COLUMNS: Final[tuple[str, ...]] = (
    "owner_id",
    "tenant_id",
    "marker_digest",
    "provenance_sha256",
    "source_schema_version",
    "inventory_digest",
    "state_digest",
    "run_count",
    "effect_count",
    "artifact_deletion_count",
    "tombstone_count",
    "enforced_tombstone_count",
    "released_at",
)
_RELEASE_CREATE: Final = (
    "CREATE TABLE IF NOT EXISTS yantra_restore_release ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " marker_digest TEXT NOT NULL,"
    " provenance_sha256 TEXT NOT NULL,"
    " source_schema_version INTEGER NOT NULL CHECK (source_schema_version >= 1),"
    " inventory_digest TEXT NOT NULL,"
    " state_digest TEXT NOT NULL,"
    " run_count INTEGER NOT NULL CHECK (run_count >= 0),"
    " effect_count INTEGER NOT NULL CHECK (effect_count >= 0),"
    " artifact_deletion_count INTEGER NOT NULL CHECK (artifact_deletion_count >= 0),"
    " tombstone_count INTEGER NOT NULL CHECK (tombstone_count >= 0),"
    " enforced_tombstone_count INTEGER NOT NULL CHECK (enforced_tombstone_count >= 0),"
    " released_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id)"
    ")"
)

_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}\Z")
_BUSY_TIMEOUT_MS: Final = 2000

_FINAL_DISPOSITIONS: Final[frozenset[str]] = frozenset(
    {
        "no_external_request",
        "confirmed",
        "failed",
        "partial",
    }
)


class RestoreReleaseError(RestoreEvidenceError):
    """Base class for authorized-release failures."""

    code = "sqlite_restore_release_error"


class RestoreReleaseRefused(RestoreReleaseError):
    """The release evidence does not permit retiring quarantine; nothing was written."""

    code = "sqlite_restore_release_refused"


class RestoreReleaseConflict(RestoreReleaseError):
    """The durable store contradicts the attested release state."""

    code = "sqlite_restore_release_conflict"


@dataclass(frozen=True, slots=True)
class _MergeRow:
    scope: RecoveryEffectScope
    provenance_sha256: str
    source_schema_version: int
    marker_digest: str
    evidence_digest: str
    outcome_count: int
    claim_count: int
    tombstone_count: int
    disposition_count: int
    merged_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class _DispositionRow:
    scope: RecoveryEffectScope
    effect_id: UUID
    disposition: str
    unresolved_attempts: int
    evidence_digest: str
    classified_at: str


@dataclass(frozen=True, slots=True)
class _InvalidationRow:
    scope: RecoveryEffectScope
    effect_id: UUID
    attempt_sequence: int
    invocation_id: UUID
    claim_digest: str
    classification: str
    resolved: bool
    evidence_digest: str
    invalidated_at: str


@dataclass(frozen=True, slots=True)
class _TombstoneRow:
    scope: RecoveryEffectScope
    kind: str
    resource_digest: str
    tombstone_digest: str
    revoked_at: str


@dataclass(frozen=True, slots=True)
class _ArtifactDeletionRow:
    owner_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    expected_version: int
    resulting_version: int
    content_ref: str
    digest: str
    evidence_digest: str
    reason: str
    tombstoned_at: str
    marker_digest: str
    applied_at: str


@dataclass(frozen=True, slots=True)
class _Ledger:
    merges: tuple[_MergeRow, ...]
    dispositions: tuple[_DispositionRow, ...]
    invalidations: tuple[_InvalidationRow, ...]
    tombstones: tuple[_TombstoneRow, ...]
    artifact_deletions: tuple[_ArtifactDeletionRow, ...]


@dataclass(frozen=True, slots=True)
class RestoreReleaseState:
    """The exact durable state one host release authority must vouch for."""

    marker: RestoreQuarantineMarker
    inventory: RestoreSnapshotInventory
    run_ids: tuple[UUID, ...]
    effect_ids: tuple[UUID, ...]
    artifact_ids: tuple[UUID, ...]
    tombstone_digests: tuple[str, ...]
    pending_effect_ids: tuple[UUID, ...]
    memory_scope: MemoryRestoreScope | None
    memory_evidence_digest: str | None
    memory_tombstone_count: int
    memory_state_digest: str
    digest: str


@dataclass(frozen=True, slots=True)
class RestoreReleaseAttestation:
    """A host verdict over one exact release state and its enforced revocations.

    Every field echoes what the host actually reviewed. ``enforced_tombstone_digests``
    is the complete sorted set of generic revocations the host can prove an
    existing consumer enforces; an empty tuple means the host attests that the
    store has no generic revocations to honour. A revocation the host cannot
    prove is enforced must be absent, which refuses the release.
    """

    marker_digest: str
    provenance_sha256: str
    inventory_digest: str
    state_digest: str
    run_ids: tuple[UUID, ...]
    artifact_ids: tuple[UUID, ...]
    enforced_tombstone_digests: tuple[str, ...]
    valid_until: datetime


class RestoreReleaseAuthority(Protocol):
    """Host-owned verifier that authorizes one exact release state.

    ``attest`` must be local and bounded: it is called after the writer lock is
    held. Returning ``None``, raising, or echoing any different field is a
    refusal. A caller cannot manufacture trust by constructing the attestation
    type directly; the release function accepts only the value this authority
    returns for this exact state.
    """

    def attest(self, *, state: RestoreReleaseState) -> RestoreReleaseAttestation | None:
        """Return the host verdict, or ``None`` when this host cannot vouch."""
        ...


@dataclass(frozen=True, slots=True)
class RestoreReleaseReport:
    """What one authorized release durably recorded."""

    marker_digest: str
    provenance_sha256: str
    inventory_digest: str
    state_digest: str
    run_count: int
    effect_count: int
    artifact_deletion_count: int
    tombstone_count: int
    enforced_tombstone_count: int
    released_at: datetime


def _require_digest(value: str, label: str) -> str:
    lowered = value.lower()
    if _DIGEST_PATTERN.fullmatch(lowered) is None:
        raise RestoreReleaseRefused(f"release {label} is not a SHA-256 hex digest")
    return lowered


def _require_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise RestoreReleaseRefused(f"release {label} must be a timezone-aware UTC instant")
    return value.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _uuid(value: object, label: str) -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise RestoreReleaseRefused(f"persisted release {label} is not readable") from exc


def _int(value: object, label: str) -> int:
    try:
        return int(str(value))
    except (ValueError, TypeError) as exc:
        raise RestoreReleaseRefused(f"persisted release {label} is not readable") from exc


def _validate_path(path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        raise RestoreReleaseRefused("restore release requires a local database file path")
    resolved = Path(raw)
    if not resolved.exists():
        raise RestoreReleaseRefused("restore release target does not exist")
    if os.path.islink(resolved):
        raise RestoreReleaseRefused("restore release target is a symlink")
    if not resolved.is_file():
        raise RestoreReleaseRefused("restore release target is not a regular file")
    parent = resolved.parent if str(resolved.parent) else Path(".")
    if parent.is_symlink():
        raise RestoreReleaseRefused("restore release directory is a symlink")
    if not parent.is_dir():
        raise RestoreReleaseRefused("restore release directory does not exist")
    if hostfs.stat(parent).st_mode & 0o022:
        raise RestoreReleaseRefused("restore release directory is group- or world-writable")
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


def _require_table_shape(connection: sqlite3.Connection, name: str) -> None:
    if not _table_present(connection, name):
        return
    info = connection.execute(f"PRAGMA table_info({name})").fetchall()
    names = tuple(str(row[1]).lower() for row in info)
    if names != _TABLE_COLUMNS[name]:
        raise RestoreReleaseRefused(
            "an existing restore ledger table has an unrecognized structure"
        )


def _sample_clock(clock: RestoreEvidenceClock) -> datetime:
    sample = clock.sample()
    if sample.tzinfo is None or sample.utcoffset() != timedelta(0):
        raise RestoreReleaseRefused("trusted release clock is not a UTC instant")
    return sample.astimezone(UTC)


def _tombstone_token(kind: str, resource_digest: str, tombstone_digest: str) -> str:
    return f"{kind}:{resource_digest}:{tombstone_digest}"


def _conservative_disposition(classes: list[str]) -> str:
    """Re-derive the same conservative effect disposition the merge records."""
    if "confirmed" in classes:
        return "confirmed"
    if "partial" in classes:
        return "partial"
    if "failed" in classes:
        return "failed"
    return "no_external_request"


def _artifact_digest(ledger: _Ledger) -> str:
    """Canonical digest over every artifact-deletion row (owner/tenant wide)."""
    parts: list[str] = ["yantra-restore-artifact-deletions"]
    for row in sorted(ledger.artifact_deletions, key=lambda item: str(item.artifact_id)):
        parts.extend(
            (
                "artifact-deletion",
                str(row.owner_id),
                str(row.tenant_id),
                str(row.artifact_id),
                str(row.expected_version),
                str(row.resulting_version),
                row.content_ref,
                row.digest,
                row.evidence_digest,
                row.reason,
                row.tombstoned_at,
                row.marker_digest,
                row.applied_at,
            )
        )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _state_digest(
    marker: RestoreQuarantineMarker,
    inventory_digest: str,
    ledger: _Ledger,
    memory_state: RestoredMemoryReleaseState,
) -> str:
    """Canonical digest of the exact durable release state.

    Every merge, invalidation, disposition, tombstone and artifact-deletion row
    contributes, as does the exact retained-memory presence, scope and durable
    memory merge/ledger state. Changing any field the host reviewed — including
    deleting a disposition, adding a claim or altering memory evidence — yields
    a digest the host never attested.
    """
    parts: list[str] = [
        "yantra-restore-release-state",
        marker.provenance_sha256,
        str(marker.source_schema_version),
        marker.marker_digest,
        inventory_digest,
        "memory",
        memory_state.digest,
    ]
    for merge in sorted(ledger.merges, key=lambda item: str(item.scope.run_id)):
        scope = merge.scope
        parts.extend(
            (
                "merge",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                merge.provenance_sha256,
                str(merge.source_schema_version),
                merge.marker_digest,
                merge.evidence_digest,
                str(merge.outcome_count),
                str(merge.claim_count),
                str(merge.tombstone_count),
                str(merge.disposition_count),
                merge.merged_at,
                merge.updated_at,
            )
        )
    for disposition in sorted(
        ledger.dispositions, key=lambda item: (str(item.scope.run_id), str(item.effect_id))
    ):
        scope = disposition.scope
        parts.extend(
            (
                "disposition",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                str(disposition.effect_id),
                disposition.disposition,
                str(disposition.unresolved_attempts),
                disposition.evidence_digest,
                disposition.classified_at,
            )
        )
    for invalidation in sorted(
        ledger.invalidations,
        key=lambda item: (str(item.scope.run_id), str(item.effect_id), item.attempt_sequence),
    ):
        scope = invalidation.scope
        parts.extend(
            (
                "invalidation",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                str(invalidation.effect_id),
                str(invalidation.attempt_sequence),
                str(invalidation.invocation_id),
                invalidation.claim_digest,
                invalidation.classification,
                "1" if invalidation.resolved else "0",
                invalidation.evidence_digest,
                invalidation.invalidated_at,
            )
        )
    for tombstone in sorted(
        ledger.tombstones,
        key=lambda item: (
            str(item.scope.run_id),
            item.kind,
            item.resource_digest,
            item.tombstone_digest,
        ),
    ):
        scope = tombstone.scope
        parts.extend(
            (
                "tombstone",
                str(scope.owner_id),
                str(scope.tenant_id),
                str(scope.run_id),
                tombstone.kind,
                tombstone.resource_digest,
                tombstone.tombstone_digest,
                tombstone.revoked_at,
            )
        )
    parts.append(_artifact_digest(ledger))
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _read_ledger(connection: sqlite3.Connection) -> _Ledger:
    """Read every durable reconciliation row, refusing an unrecognized shape."""
    for name in (
        _MERGE_TABLE,
        _CLAIM_TABLE,
        _TOMBSTONE_TABLE,
        _DISPOSITION_TABLE,
        _ARTIFACT_DELETION_TABLE,
    ):
        _require_table_shape(connection, name)

    merges: list[_MergeRow] = []
    if _table_present(connection, _MERGE_TABLE):
        rows = connection.execute(
            "SELECT owner_id, tenant_id, run_id, provenance_sha256, source_schema_version,"
            " marker_digest, evidence_digest, outcome_count, claim_count, tombstone_count,"
            " disposition_count, merged_at, updated_at"
            " FROM yantra_restore_evidence_merge"
        ).fetchall()
        for row in rows:
            merges.append(
                _MergeRow(
                    scope=RecoveryEffectScope(
                        owner_id=_uuid(row[0], "merge owner"),
                        tenant_id=_uuid(row[1], "merge tenant"),
                        run_id=_uuid(row[2], "merge run"),
                    ),
                    provenance_sha256=str(row[3]),
                    source_schema_version=_int(row[4], "merge schema version"),
                    marker_digest=str(row[5]),
                    evidence_digest=str(row[6]),
                    outcome_count=_int(row[7], "merge outcome count"),
                    claim_count=_int(row[8], "merge claim count"),
                    tombstone_count=_int(row[9], "merge tombstone count"),
                    disposition_count=_int(row[10], "merge disposition count"),
                    merged_at=str(row[11]),
                    updated_at=str(row[12]),
                )
            )

    dispositions: list[_DispositionRow] = []
    if _table_present(connection, _DISPOSITION_TABLE):
        rows = connection.execute(
            "SELECT owner_id, tenant_id, run_id, effect_id, disposition,"
            " unresolved_attempts, evidence_digest, classified_at"
            " FROM yantra_restore_effect_disposition"
        ).fetchall()
        for row in rows:
            dispositions.append(
                _DispositionRow(
                    scope=RecoveryEffectScope(
                        owner_id=_uuid(row[0], "disposition owner"),
                        tenant_id=_uuid(row[1], "disposition tenant"),
                        run_id=_uuid(row[2], "disposition run"),
                    ),
                    effect_id=_uuid(row[3], "disposition effect"),
                    disposition=str(row[4]),
                    unresolved_attempts=_int(row[5], "disposition unresolved count"),
                    evidence_digest=str(row[6]),
                    classified_at=str(row[7]),
                )
            )

    invalidations: list[_InvalidationRow] = []
    if _table_present(connection, _CLAIM_TABLE):
        rows = connection.execute(
            "SELECT owner_id, tenant_id, run_id, effect_id, attempt_sequence, invocation_id,"
            " claim_digest, classification, resolved, evidence_digest, invalidated_at"
            " FROM yantra_restore_claim_invalidation"
        ).fetchall()
        for row in rows:
            invalidations.append(
                _InvalidationRow(
                    scope=RecoveryEffectScope(
                        owner_id=_uuid(row[0], "invalidation owner"),
                        tenant_id=_uuid(row[1], "invalidation tenant"),
                        run_id=_uuid(row[2], "invalidation run"),
                    ),
                    effect_id=_uuid(row[3], "invalidation effect"),
                    attempt_sequence=_int(row[4], "invalidation attempt sequence"),
                    invocation_id=_uuid(row[5], "invalidation invocation"),
                    claim_digest=str(row[6]),
                    classification=str(row[7]),
                    resolved=bool(_int(row[8], "invalidation resolved flag")),
                    evidence_digest=str(row[9]),
                    invalidated_at=str(row[10]),
                )
            )

    tombstones: list[_TombstoneRow] = []
    if _table_present(connection, _TOMBSTONE_TABLE):
        rows = connection.execute(
            "SELECT owner_id, tenant_id, run_id, kind, resource_digest, tombstone_digest,"
            " revoked_at FROM yantra_restore_tombstone"
        ).fetchall()
        for row in rows:
            tombstones.append(
                _TombstoneRow(
                    scope=RecoveryEffectScope(
                        owner_id=_uuid(row[0], "tombstone owner"),
                        tenant_id=_uuid(row[1], "tombstone tenant"),
                        run_id=_uuid(row[2], "tombstone run"),
                    ),
                    kind=str(row[3]),
                    resource_digest=str(row[4]),
                    tombstone_digest=str(row[5]),
                    revoked_at=str(row[6]),
                )
            )

    artifact_deletions: list[_ArtifactDeletionRow] = []
    if _table_present(connection, _ARTIFACT_DELETION_TABLE):
        rows = connection.execute(
            "SELECT owner_id, tenant_id, artifact_id, expected_version, resulting_version,"
            " content_ref, digest, evidence_digest, reason, tombstoned_at, marker_digest,"
            " applied_at FROM yantra_restore_artifact_deletion"
        ).fetchall()
        for row in rows:
            artifact_deletions.append(
                _ArtifactDeletionRow(
                    owner_id=_uuid(row[0], "artifact deletion owner"),
                    tenant_id=_uuid(row[1], "artifact deletion tenant"),
                    artifact_id=_uuid(row[2], "artifact deletion id"),
                    expected_version=_int(row[3], "artifact deletion version"),
                    resulting_version=_int(row[4], "artifact deletion resulting version"),
                    content_ref=str(row[5]),
                    digest=str(row[6]),
                    evidence_digest=str(row[7]),
                    reason=str(row[8]),
                    tombstoned_at=str(row[9]),
                    marker_digest=str(row[10]),
                    applied_at=str(row[11]),
                )
            )

    return _Ledger(
        merges=tuple(merges),
        dispositions=tuple(dispositions),
        invalidations=tuple(invalidations),
        tombstones=tuple(tombstones),
        artifact_deletions=tuple(artifact_deletions),
    )


def _build_state(
    marker: RestoreQuarantineMarker,
    inventory: RestoreSnapshotInventory,
    ledger: _Ledger,
    memory_state: RestoredMemoryReleaseState,
) -> RestoreReleaseState:
    snapshot_ids = {run.scope.run_id for run in inventory.runs}
    later_ids = sorted(
        (merge.scope.run_id for merge in ledger.merges if merge.scope.run_id not in snapshot_ids),
        key=str,
    )
    run_ids: tuple[UUID, ...] = tuple(run.scope.run_id for run in inventory.runs) + tuple(later_ids)
    effect_ids = sorted(
        {effect_id for run in inventory.runs for effect_id in run.effect_ids}
        | {row.effect_id for row in ledger.dispositions},
        key=str,
    )
    dispositions = {(row.scope.run_id, row.effect_id): row for row in ledger.dispositions}
    pending: set[UUID] = set()
    for run in inventory.runs:
        invalidated = {
            (row.effect_id, row.attempt_sequence): row
            for row in ledger.invalidations
            if row.scope.run_id == run.scope.run_id
        }
        for attempt in run.unresolved:
            if (row := invalidated.get((attempt.effect_id, attempt.attempt_sequence))) is None or (
                not row.resolved
            ):
                pending.add(attempt.effect_id)
        for effect_id in {row.effect_id for row in invalidated.values()}:
            if (row := dispositions.get((run.scope.run_id, effect_id))) is None or (
                row.disposition == _RECONCILING_DISPOSITION
            ):
                pending.add(effect_id)
    for row in ledger.dispositions:
        if row.disposition == _RECONCILING_DISPOSITION or row.unresolved_attempts != 0:
            pending.add(row.effect_id)
    return RestoreReleaseState(
        marker=marker,
        inventory=inventory,
        run_ids=run_ids,
        effect_ids=tuple(effect_ids),
        artifact_ids=tuple(sorted((row.artifact_id for row in ledger.artifact_deletions), key=str)),
        tombstone_digests=tuple(
            sorted(
                _tombstone_token(row.kind, row.resource_digest, row.tombstone_digest)
                for row in ledger.tombstones
            )
        ),
        pending_effect_ids=tuple(sorted(pending, key=str)),
        memory_scope=memory_state.scope,
        memory_evidence_digest=memory_state.evidence_digest,
        memory_tombstone_count=memory_state.tombstone_count,
        memory_state_digest=memory_state.digest,
        digest=_state_digest(marker, inventory.digest, ledger, memory_state),
    )


def _read_memory_release_state(connection: sqlite3.Connection) -> RestoredMemoryReleaseState:
    try:
        return read_restored_memory_release_state(connection)
    except RestoreMemoryConflict as exc:
        raise RestoreReleaseConflict(str(exc)) from exc
    except RestoreMemoryRefused as exc:
        raise RestoreReleaseRefused(str(exc)) from exc


def _read_release_state(connection: sqlite3.Connection) -> RestoreReleaseState:
    """Read the marker, inventory, ledger and memory state over one connection."""
    try:
        marker = read_quarantine_marker(connection)
    except SQLiteQuarantineMarkerError as exc:
        raise RestoreReleaseRefused("restore quarantine marker is not valid") from exc
    if marker is None:
        raise RestoreReleaseRefused("database is not a quarantined restored snapshot")
    inventory = read_restore_snapshot_inventory(connection, marker=marker)
    return _build_state(
        marker,
        inventory,
        _read_ledger(connection),
        _read_memory_release_state(connection),
    )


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


def inspect_restore_release_state(
    database: str | os.PathLike[str],
) -> RestoreReleaseState:
    """Read the exact durable release state of a quarantined file, read-only.

    The host computes its verdict over this state and passes ``digest`` to
    :func:`release_restored_database`. Inspection creates and modifies nothing.
    A file without a valid marker, without the effect journal, or with an
    unrecognized reconciliation table shape is refused.
    """
    path = _validate_path(database)
    connection = _open_reader(path)
    try:
        return _read_release_state(connection)
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _require_merge_rows(
    inventory: RestoreSnapshotInventory,
    ledger: _Ledger,
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
) -> dict[UUID, _MergeRow]:
    """Require one exact merge row per snapshot run, owned by the principal."""
    by_run: dict[UUID, _MergeRow] = {}
    for merge in ledger.merges:
        scope = merge.scope
        if scope.owner_id != principal.owner_id or scope.tenant_id != principal.tenant_id:
            raise RestoreReleaseRefused(
                "a merged restore scope is outside the authenticated owner/tenant"
            )
        if merge.scope.run_id in by_run:
            raise RestoreReleaseRefused("restore ledger holds duplicate merge rows for one run")
        if (
            merge.provenance_sha256 != marker.provenance_sha256
            or merge.marker_digest != marker.marker_digest
            or merge.source_schema_version != marker.source_schema_version
        ):
            raise RestoreReleaseConflict(
                "a merged restore scope does not belong to this quarantine marker"
            )
        by_run[merge.scope.run_id] = merge
    for run in inventory.runs:
        scope = run.scope
        if scope.owner_id != principal.owner_id or scope.tenant_id != principal.tenant_id:
            raise RestoreReleaseRefused(
                "a restored effect scope is outside the authenticated owner/tenant"
            )
        if scope.run_id not in by_run:
            raise RestoreReleaseRefused(
                "a restored run has no durable reconciliation; quarantine is preserved"
            )
    return by_run


def _scope_rows(
    ledger: _Ledger, scope: RecoveryEffectScope
) -> tuple[list[_DispositionRow], list[_InvalidationRow], list[_TombstoneRow]]:
    dispositions = [row for row in ledger.dispositions if row.scope == scope]
    invalidations = [row for row in ledger.invalidations if row.scope == scope]
    tombstones = [row for row in ledger.tombstones if row.scope == scope]
    return dispositions, invalidations, tombstones


def _require_run_ledger(
    connection: sqlite3.Connection,
    *,
    run: RestoreRunInventory,
    ledger: _Ledger,
    later_only: bool,
) -> None:
    """Prove one scope's durable rows are final, exact and replay-fenced."""
    scope = run.scope
    dispositions, invalidations, _ = _scope_rows(ledger, scope)
    expected_effects = (
        {effect_id for effect_id in run.effect_ids}
        if not later_only
        else {row.effect_id for row in invalidations}
    )
    if later_only:
        if not invalidations:
            raise RestoreReleaseRefused(
                "a retained post-backup run has no durable claim invalidation"
            )
        row = connection.execute(
            "SELECT 1 FROM runs WHERE run_id = ?", (str(scope.run_id),)
        ).fetchone()
        if row is not None:
            raise RestoreReleaseConflict(
                "a later-only restore scope now exists in the restored snapshot"
            )
    else:
        row = connection.execute(
            "SELECT 1 FROM runs AS r JOIN sessions AS s ON s.session_id = r.session_id"
            " WHERE r.run_id = ? AND s.owner_id = ? AND s.tenant_id = ?",
            (str(scope.run_id), str(scope.owner_id), str(scope.tenant_id)),
        ).fetchone()
        if row is None:
            raise RestoreReleaseRefused(
                "a restored run is no longer present in its authenticated scope"
            )
    disposition_effects = {row.effect_id for row in dispositions}
    if not disposition_effects <= expected_effects:
        raise RestoreReleaseRefused("restore ledger holds a disposition for an unknown effect")
    invalidation_effects = {row.effect_id for row in invalidations}
    if not invalidation_effects <= expected_effects:
        raise RestoreReleaseRefused("restore ledger holds an invalidation for an unknown effect")
    for row in dispositions:
        if row.disposition not in _FINAL_DISPOSITIONS:
            raise RestoreReleaseRefused(
                "a restored effect still awaits reconciliation; quarantine is preserved"
            )
        if row.unresolved_attempts != 0:
            raise RestoreReleaseRefused(
                "a restored effect still has unresolved attempts; quarantine is preserved"
            )
    for row in invalidations:
        if not row.resolved:
            raise RestoreReleaseRefused(
                "a restored claim invalidation is not final; quarantine is preserved"
            )
    if disposition_effects != invalidation_effects:
        if disposition_effects - invalidation_effects:
            raise RestoreReleaseRefused("restore ledger holds a disposition for an unknown effect")
        raise RestoreReleaseRefused(
            "restore ledger holds an effect with an invalidated claim but no final disposition"
        )
    by_effect: dict[UUID, list[str]] = {}
    for row in invalidations:
        if row.classification not in _FINAL_DISPOSITIONS:
            raise RestoreReleaseRefused(
                "a restored claim invalidation has an ambiguous classification"
            )
        by_effect.setdefault(row.effect_id, []).append(row.classification)
    by_disposition = {row.effect_id: row for row in dispositions}
    for effect_id, classes in by_effect.items():
        expected = _conservative_disposition(classes)
        if by_disposition[effect_id].disposition != expected:
            raise RestoreReleaseConflict(
                "a restored effect disposition does not match its invalidated claims"
            )
    if not later_only:
        persisted = {(row.effect_id, row.attempt_sequence): row for row in invalidations}
        for attempt in run.unresolved:
            row = persisted.get((attempt.effect_id, attempt.attempt_sequence))
            if row is None:
                raise RestoreReleaseRefused(
                    "a restored unresolved claim was never durably invalidated"
                )
            if (
                row.invocation_id != attempt.invocation_id
                or row.claim_digest != attempt.claim_digest
            ):
                raise RestoreReleaseConflict(
                    "a restored claim invalidation does not match the snapshot attempt"
                )


def _require_artifact_deletions(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    ledger: _Ledger,
) -> None:
    """Re-prove every applied artifact deletion against the live metadata row."""
    for row in ledger.artifact_deletions:
        if row.owner_id != principal.owner_id or row.tenant_id != principal.tenant_id:
            raise RestoreReleaseRefused(
                "a retained artifact deletion is outside the authenticated owner/tenant"
            )
        if row.marker_digest != marker.marker_digest:
            raise RestoreReleaseConflict(
                "a retained artifact deletion belongs to another quarantine marker"
            )
        if row.resulting_version != row.expected_version + 1:
            raise RestoreReleaseConflict("a retained artifact deletion version is inconsistent")
        if not _table_present(connection, "artifact_metadata"):
            raise RestoreReleaseRefused(
                "the restored artifact metadata is missing; quarantine is preserved"
            )
        try:
            record = load_artifact_metadata_record(
                connection,
                owner_id=row.owner_id,
                tenant_id=row.tenant_id,
                artifact_id=row.artifact_id,
            )
        except ArtifactMetadataNotFound:
            raise RestoreReleaseRefused(
                "a retained artifact deletion names an artifact that is absent"
            ) from None
        except ArtifactMetadataIntegrityError:
            raise RestoreReleaseRefused(
                "restored artifact metadata no longer matches its immutable evidence"
            ) from None
        except ArtifactMetadataError:
            raise RestoreReleaseRefused("restored artifact metadata is not readable") from None
        if (
            record.state is not ArtifactMetadataState.TOMBSTONED
            or record.version != row.resulting_version
            or record.digest != row.digest
            or record.content_ref != row.content_ref
            or record.evidence_digest != row.evidence_digest
        ):
            raise RestoreReleaseConflict(
                "a restored artifact no longer matches its durable deletion"
            )
        tombstone = connection.execute(
            "SELECT tombstoned_at, tombstone_reason FROM artifact_metadata"
            " WHERE owner_id = ? AND tenant_id = ? AND artifact_id = ?",
            (str(row.owner_id), str(row.tenant_id), str(row.artifact_id)),
        ).fetchone()
        if (
            tombstone is None
            or str(tombstone[0]) != row.tombstoned_at
            or str(tombstone[1]) != row.reason
        ):
            raise RestoreReleaseConflict(
                "a restored artifact tombstone does not match its durable deletion"
            )


def _require_release_authority(
    authority: RestoreReleaseAuthority | None,
    *,
    state: RestoreReleaseState,
    now: datetime,
) -> RestoreReleaseAttestation:
    """Require a host verdict over the exact state, run set and revocation set."""
    if authority is None:
        raise RestoreReleaseRefused("restore release requires a host-owned release authority")
    try:
        attestation = authority.attest(state=state)
    except Exception as exc:
        raise RestoreReleaseRefused(
            "host release authority could not attest the release state"
        ) from exc
    if attestation is None:
        raise RestoreReleaseRefused("host release authority did not authorize the release")
    if (
        attestation.marker_digest != state.marker.marker_digest
        or attestation.provenance_sha256 != state.marker.provenance_sha256
        or attestation.inventory_digest != state.inventory.digest
        or attestation.state_digest != state.digest
        or attestation.run_ids != state.run_ids
        or attestation.artifact_ids != state.artifact_ids
        or attestation.enforced_tombstone_digests != state.tombstone_digests
    ):
        raise RestoreReleaseRefused(
            "host release authority attested a different state, run set, artifact set"
            " or revocation set"
        )
    valid_until = _require_utc(attestation.valid_until, "authority validity")
    if now >= valid_until:
        raise RestoreReleaseRefused("host release authority verdict has expired")
    return attestation


def _require_no_prior_release(connection: sqlite3.Connection) -> None:
    if not _table_present(connection, _RELEASE_TABLE):
        return
    info = connection.execute(f"PRAGMA table_info({_RELEASE_TABLE})").fetchall()
    names = tuple(str(row[1]).lower() for row in info)
    if names != _RELEASE_COLUMNS:
        raise RestoreReleaseConflict("the existing restore release record is not recognized")
    row = connection.execute(f"SELECT COUNT(*) FROM {_RELEASE_TABLE}").fetchone()
    if row is not None and int(str(row[0])) != 0:
        raise RestoreReleaseConflict("this restored store already carries a release record")


def _expire_restored_leases(
    connection: sqlite3.Connection, *, principal: Principal, now: datetime
) -> None:
    """Keep fence generations monotone while retiring every restored worker lease."""
    if not _table_present(connection, "effect_journal_lease"):
        return
    rows = connection.execute(
        "SELECT owner_id, tenant_id, run_id, expires_at FROM effect_journal_lease"
    )
    for owner, tenant, run, expiry in rows.fetchall():
        if owner != str(principal.owner_id) or tenant != str(principal.tenant_id):
            raise RestoreReleaseRefused("a restored worker lease is outside the authorized scope")
        try:
            expires_at = _require_utc(datetime.fromisoformat(str(expiry)), "worker lease expiry")
        except ValueError as exc:
            raise RestoreReleaseRefused("a restored worker lease expiry is invalid") from exc
        if expires_at > now:
            connection.execute(
                "UPDATE effect_journal_lease SET expires_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
                (_utc_text(now), owner, tenant, run),
            )


def _prevalidate_memory_evidence(
    memory_evidence: RetainedMemoryEvidence | None,
    *,
    principal: Principal,
    marker: RestoreQuarantineMarker,
) -> str | None:
    """Validate supplied memory evidence locally before opening the writer."""
    if memory_evidence is None:
        return None
    try:
        bundle_digest = canonical_retained_memory_evidence_digest(memory_evidence)
    except RestoreMemoryConflict as exc:
        raise RestoreReleaseConflict(str(exc)) from exc
    except RestoreMemoryRefused as exc:
        raise RestoreReleaseRefused(str(exc)) from exc
    scope = memory_evidence.scope
    if scope.owner_id != principal.owner_id or scope.tenant_id != principal.tenant_id:
        raise RestoreReleaseRefused(
            "retained memory evidence is outside the authenticated owner/tenant"
        )
    if memory_evidence.provenance_sha256.lower() != marker.provenance_sha256:
        raise RestoreReleaseRefused(
            "retained memory evidence provenance does not match the quarantine marker"
        )
    return bundle_digest


def _verify_memory_proof(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    scope: MemoryRestoreScope,
    evidence: RetainedMemoryEvidence,
    now: datetime,
) -> RestoredMemoryDeletionProof:
    try:
        proof = verify_restored_memory_deletion_proof(
            connection,
            marker=marker,
            scope=scope,
            evidence=evidence,
            now=now,
        )
    except RestoreMemoryConflict as exc:
        raise RestoreReleaseConflict(str(exc)) from exc
    except RestoreMemoryRefused as exc:
        raise RestoreReleaseRefused(str(exc)) from exc
    return proof


def release_restored_database(
    database: str | os.PathLike[str],
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    state_digest: str,
    clock: RestoreEvidenceClock,
    authority: RestoreReleaseAuthority | None = None,
    memory_evidence: RetainedMemoryEvidence | None = None,
    memory_authority: RestoreMemoryAuthority | None = None,
) -> RestoreReleaseReport:
    """Retire the quarantine marker only on exact, current host authorization.

    Runs one ``BEGIN IMMEDIATE`` transaction. The marker, inventory and every
    durable reconciliation row are re-read under that lock and must match the
    caller's ``state_digest`` exactly; otherwise the release is refused and the
    file is untouched. The host authority, sampled under the same lock, must
    echo the exact state, run set, artifact set and enforceable revocation set.

    A restore carrying retained memory additionally requires the complete
    current ``RetainedMemoryEvidence`` bundle and a fresh host-owned
    ``RestoreMemoryAuthority`` verdict over that exact ledger, marker and
    owner/tenant scope. The trusted ledger must match the durable memory merge,
    restored/applied tombstone ledgers and scope epoch, and every attested
    deletion must still be enforced on the live record, content and keyword
    rows. A genuinely memory-empty restore releases through the original path.
    On success one release audit row is inserted and the marker table is
    dropped in the same commit. Any refusal or failure rolls back, leaving the
    marker readable and every claim invalidation and memory audit row in place.
    """
    path = _validate_path(database)
    digest = _require_digest(state_digest, "state digest")
    if memory_evidence is None and memory_authority is not None:
        raise RestoreReleaseRefused("retained-memory release authority requires matching evidence")
    memory_bundle_digest = _prevalidate_memory_evidence(
        memory_evidence, principal=principal, marker=marker
    )

    connection = _open_writer(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            now = _sample_clock(clock)
            try:
                durable_marker = read_quarantine_marker(connection)
            except SQLiteQuarantineMarkerError as exc:
                raise RestoreReleaseRefused("restore quarantine marker is not valid") from exc
            if durable_marker is None:
                raise RestoreReleaseRefused("database is not a quarantined restored snapshot")
            if durable_marker != marker:
                raise RestoreReleaseRefused(
                    "supplied quarantine marker does not match the durable marker"
                )
            durable_inventory = read_restore_snapshot_inventory(connection, marker=durable_marker)
            ledger = _read_ledger(connection)
            memory_state = _read_memory_release_state(connection)
            state = _build_state(durable_marker, durable_inventory, ledger, memory_state)
            if state.digest != digest:
                raise RestoreReleaseRefused(
                    "the restored release state changed after it was inspected"
                )
            _require_no_prior_release(connection)
            by_run = _require_merge_rows(
                durable_inventory, ledger, marker=durable_marker, principal=principal
            )
            snapshot_ids = {run.scope.run_id for run in durable_inventory.runs}
            for run in durable_inventory.runs:
                _require_run_ledger(connection, run=run, ledger=ledger, later_only=False)
            later_scopes = sorted(
                (merge.scope for merge in ledger.merges if merge.scope.run_id not in snapshot_ids),
                key=lambda scope: str(scope.run_id),
            )
            for scope in later_scopes:
                later_run = RestoreRunInventory(scope=scope, effect_ids=(), unresolved=())
                _require_run_ledger(connection, run=later_run, ledger=ledger, later_only=True)
            for run_id in (
                {row.scope.run_id for row in ledger.dispositions}
                | {row.scope.run_id for row in ledger.invalidations}
                | {row.scope.run_id for row in ledger.tombstones}
            ):
                if run_id not in by_run:
                    raise RestoreReleaseRefused(
                        "restore ledger holds rows for a scope with no merge record"
                    )
            _require_artifact_deletions(
                connection, marker=durable_marker, principal=principal, ledger=ledger
            )
            expected_memory_scope = MemoryRestoreScope(
                owner_id=principal.owner_id, tenant_id=principal.tenant_id
            )
            memory_proof: RestoredMemoryDeletionProof | None = None
            if memory_state.present:
                if memory_state.scope != expected_memory_scope:
                    raise RestoreReleaseRefused(
                        "restored retained memory is outside the authenticated owner/tenant"
                    )
                if memory_evidence is None or memory_bundle_digest is None:
                    raise RestoreReleaseRefused(
                        "restored retained memory requires current deletion evidence"
                    )
                if memory_authority is None:
                    raise RestoreReleaseRefused(
                        "restored retained memory requires a host-owned memory authority"
                    )
                if memory_evidence.scope != expected_memory_scope:
                    raise RestoreReleaseRefused(
                        "restored retained memory is outside the authenticated owner/tenant"
                    )
                if memory_evidence.provenance_sha256.lower() != durable_marker.provenance_sha256:
                    raise RestoreReleaseRefused(
                        "retained memory evidence provenance does not match the quarantine marker"
                    )
                memory_proof = _verify_memory_proof(
                    connection,
                    marker=durable_marker,
                    scope=expected_memory_scope,
                    evidence=memory_evidence,
                    now=now,
                )
                if (
                    memory_proof.evidence_digest != memory_bundle_digest
                    or memory_bundle_digest != memory_state.evidence_digest
                ):
                    raise RestoreReleaseConflict(
                        "retained memory evidence does not match the durable release state"
                    )
            else:
                if memory_evidence is not None or memory_authority is not None:
                    raise RestoreReleaseRefused(
                        "restored snapshot has no retained-memory state to prove"
                    )
            attestation = _require_release_authority(authority, state=state, now=now)
            if memory_state.present:
                if memory_evidence is None or memory_authority is None:
                    raise RestoreReleaseRefused(
                        "restored retained memory requires a host-owned memory authority"
                    )
                try:
                    attested_memory_digest = require_restored_memory_attestation(
                        memory_authority,
                        evidence=memory_evidence,
                        marker=durable_marker,
                    )
                except RestoreMemoryConflict as exc:
                    raise RestoreReleaseConflict(str(exc)) from exc
                except RestoreMemoryRefused as exc:
                    raise RestoreReleaseRefused(str(exc)) from exc
                if attested_memory_digest != memory_bundle_digest:
                    raise RestoreReleaseConflict(
                        "retained memory evidence changed during release attestation"
                    )
            rechecked_now = _sample_clock(clock)
            if rechecked_now < now:
                raise RestoreReleaseRefused("trusted release clock regressed during attestation")
            if rechecked_now >= _require_utc(attestation.valid_until, "authority validity"):
                raise RestoreReleaseRefused(
                    "host release authority verdict has expired during attestation"
                )
            if memory_state.present:
                if memory_evidence is None or memory_proof is None:
                    raise RestoreReleaseRefused(
                        "restored retained memory requires current deletion evidence"
                    )
                revertified = _verify_memory_proof(
                    connection,
                    marker=durable_marker,
                    scope=expected_memory_scope,
                    evidence=memory_evidence,
                    now=rechecked_now,
                )
                if revertified != memory_proof:
                    raise RestoreReleaseConflict(
                        "retained memory deletion proof changed during attestation"
                    )
            _expire_restored_leases(connection, principal=principal, now=rechecked_now)
            connection.execute(_RELEASE_CREATE)
            connection.execute(
                "INSERT INTO yantra_restore_release"
                " (owner_id, tenant_id, marker_digest, provenance_sha256,"
                "  source_schema_version, inventory_digest, state_digest, run_count,"
                "  effect_count, artifact_deletion_count, tombstone_count,"
                "  enforced_tombstone_count, released_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(principal.owner_id),
                    str(principal.tenant_id),
                    durable_marker.marker_digest,
                    durable_marker.provenance_sha256,
                    durable_marker.source_schema_version,
                    durable_inventory.digest,
                    state.digest,
                    len(state.run_ids),
                    len(state.effect_ids),
                    len(state.artifact_ids),
                    len(state.tombstone_digests),
                    len(attestation.enforced_tombstone_digests),
                    _utc_text(rechecked_now),
                ),
            )
            connection.execute(f"DROP TABLE {QUARANTINE_TABLE}")
            if _table_present(connection, QUARANTINE_TABLE):
                raise RestoreReleaseConflict("the quarantine marker could not be retired")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        else:
            connection.execute("COMMIT")
            return RestoreReleaseReport(
                marker_digest=marker.marker_digest,
                provenance_sha256=marker.provenance_sha256,
                inventory_digest=durable_inventory.digest,
                state_digest=state.digest,
                run_count=len(state.run_ids),
                effect_count=len(state.effect_ids),
                artifact_deletion_count=len(state.artifact_ids),
                tombstone_count=len(state.tombstone_digests),
                enforced_tombstone_count=len(attestation.enforced_tombstone_digests),
                released_at=rechecked_now,
            )
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


__all__ = [
    "RestoreReleaseAttestation",
    "RestoreReleaseAuthority",
    "RestoreReleaseConflict",
    "RestoreReleaseError",
    "RestoreReleaseRefused",
    "RestoreReleaseReport",
    "RestoreReleaseState",
    "inspect_restore_release_state",
    "release_restored_database",
]
