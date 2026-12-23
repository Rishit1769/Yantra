"""Private retained-memory reconciliation for a quarantined SQLite restore (§14.5).

A verified SQLite restore is a quarantined point-in-time copy: its
``memory_tombstone`` ledger and ``memory_epoch`` row are as old as the backup.
A record invalidated after the backup can therefore reappear as active with its
keyword and content rows intact, and a scope can be back at a since-incremented
epoch. This module is the host-only seam that re-applies one complete, bounded,
independently attested current memory ledger to one exact owner/tenant scope
before memory may ever be served. It never removes the quarantine marker and it
is not a read, capability or release surface.

What one reconciliation does
----------------------------
* requires a host-owned attestation over the exact canonical evidence bundle,
  the durable quarantine marker and the exact owner/tenant scope before any row
  is written; an absent authority, a negative verdict, an exception or a verdict
  for another bundle, marker or scope is refused;
* samples the host clock after the write lock is held, validates the durable
  quarantine marker and evidence freshness before consulting the attestation
  authority, then samples the clock again after attestation and refuses a
  regressed clock or expiry crossed during attestation before any mutation;
  evidence generated after the clock, already expired, or carrying a tombstone
  newer than its own generation time is refused;
* re-reads the quarantine marker on the same write connection and requires it to
  equal the caller's exact marker, and requires the frozen migration-5 memory
  tables to exist;
* validates every evidence field locally: bounded tombstone count, unique
  memory ids, timezone-aware UTC instants, the same deletion-label and
  evidence-digest bounds the durable invalidator writes, and no
  ``source_epoch`` beyond the scope's current epoch;
* requires the evidence to be a complete superset of the restored
  ``memory_tombstone`` ledger for the scope with exact field agreement, and
  refuses an epoch regression (a restored epoch higher than the attested
  current epoch);
* atomically inserts any missing tombstones, marks each revived active record
  ``tombstoned`` with the host tombstone's time and reason, clears its embedding
  references and removes its restored keyword and content rows, and advances
  ``memory_epoch`` monotonically to the attested current epoch;
* establishes an explicit ``memory_epoch`` row when a scope had records but no
  epoch row, including an attested empty ledger at epoch zero, so replay is
  exact;
* records durable replay evidence in ``yantra_restore_memory_merge`` and
  ``yantra_restore_memory_tombstone``. An identical replay writes nothing
  (``changed=False``) only after the stored and applied ledgers match the
  attested ledger exactly and every attested deletion is proven still enforced
  on the live record, embeddings, content and keyword rows in the same
  transaction; drift refuses and preserves quarantine. Newer evidence may add
  tombstones but can never withdraw or contradict one already merged, and
  restored tombstones that were already stronger are preserved untouched.

What it deliberately does not do
--------------------------------
* It does not remove the quarantine marker, release the store, enable
  ``keyword_search`` or wire a read capability.
* It does not infer tombstones from content, artifacts or receipts and does not
  derive trust from a caller-provided string. Completeness of the current
  ledger is attested by the host authority over the exact bundle digest.
* It changes only the authenticated owner/tenant scope named by the evidence;
  another scope's records, tombstones and epoch are never touched.
* It accepts no "safe to serve" boolean and no caller-supplied clock. A refusal,
  exception or failure anywhere rolls the whole transaction back, leaving the
  restored copy exactly as quarantined.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol, cast
from uuid import UUID

from yantra import hostfs
from yantra.core.identity import Principal
from yantra.storage.sqlite_restore_quarantine import (
    RestoreQuarantineMarker,
    SQLiteQuarantineMarkerError,
    read_quarantine_marker,
)
from yantra.storage.sqlite_restore_retained_evidence import (
    RestoreEvidenceClock,
    RestoreEvidenceError,
)

#: Hard bound on one scope's complete current tombstone ledger (and on the
#: restored ledger that evidence must supersede).
MAX_RESTORE_MEMORY_TOMBSTONES: Final = 4096

_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}\Z")
_EVIDENCE_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{32,128}\Z")
_REASON_PATTERN: Final = re.compile(r"[a-z][a-z0-9_.:-]{0,63}\Z")
_MAX_INT64: Final = 2**63 - 1
_BUSY_TIMEOUT_MS: Final = 2000

_MEMORY_TABLES: Final[tuple[str, ...]] = (
    "memory_record",
    "memory_content",
    "memory_keyword",
    "memory_tombstone",
    "memory_epoch",
)

_MERGE_TABLE: Final = "yantra_restore_memory_merge"
_APPLIED_TABLE: Final = "yantra_restore_memory_tombstone"

_MERGE_CREATE: Final = (
    "CREATE TABLE IF NOT EXISTS yantra_restore_memory_merge ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " provenance_sha256 TEXT NOT NULL,"
    " source_schema_version INTEGER NOT NULL CHECK (source_schema_version >= 1),"
    " marker_digest TEXT NOT NULL,"
    " evidence_digest TEXT NOT NULL,"
    " tombstone_count INTEGER NOT NULL CHECK (tombstone_count >= 0),"
    " epoch_before INTEGER NOT NULL CHECK (epoch_before >= 0),"
    " epoch_after INTEGER NOT NULL CHECK (epoch_after >= 0),"
    " merged_at TEXT NOT NULL,"
    " updated_at TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id)"
    ")"
)
_APPLIED_CREATE: Final = (
    "CREATE TABLE IF NOT EXISTS yantra_restore_memory_tombstone ("
    " owner_id TEXT NOT NULL,"
    " tenant_id TEXT NOT NULL,"
    " memory_id TEXT NOT NULL,"
    " tombstoned_at TEXT NOT NULL,"
    " reason TEXT NOT NULL,"
    " evidence_digest TEXT NOT NULL,"
    " source_epoch INTEGER NOT NULL CHECK (source_epoch >= 0),"
    " applied_at TEXT NOT NULL,"
    " merge_evidence_digest TEXT NOT NULL,"
    " PRIMARY KEY (owner_id, tenant_id, memory_id)"
    ")"
)

_EXPECTED_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    _MERGE_TABLE: (
        "owner_id",
        "tenant_id",
        "provenance_sha256",
        "source_schema_version",
        "marker_digest",
        "evidence_digest",
        "tombstone_count",
        "epoch_before",
        "epoch_after",
        "merged_at",
        "updated_at",
    ),
    _APPLIED_TABLE: (
        "owner_id",
        "tenant_id",
        "memory_id",
        "tombstoned_at",
        "reason",
        "evidence_digest",
        "source_epoch",
        "applied_at",
        "merge_evidence_digest",
    ),
}

_PRIMARY_COLUMNS: Final[dict[str, tuple[str, ...]]] = {
    "memory_record": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "kind",
        "content_ref",
        "content_version",
        "content_size",
        "content_media_type",
        "content_lineage_id",
        "source_refs",
        "created_at",
        "updated_at",
        "expiry",
        "sensitivity",
        "confidence",
        "retention_consent",
        "retention_policy_ref",
        "retention_policy_version",
        "record_digest",
        "embedding_ref",
        "embedding_model",
        "provenance_owner_id",
        "provenance_account_id",
        "provenance_source_kind",
        "provenance_source_ref",
        "provenance_source_version",
        "provenance_classification",
        "provider_policy_version",
        "purposes",
        "destinations",
        "provenance_expires_at",
        "provenance_content_digest",
        "deletion_dependency_ids",
        "state",
        "tombstoned_at",
        "tombstone_reason",
    ),
    "memory_content": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "content_text",
        "content_bytes",
        "content_sha256",
    ),
    "memory_keyword": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "token",
    ),
    "memory_tombstone": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "tombstoned_at",
        "reason",
        "evidence_digest",
        "source_epoch",
    ),
    "memory_epoch": (
        "owner_id",
        "tenant_id",
        "epoch",
        "updated_at",
    ),
}


class RestoreMemoryError(RestoreEvidenceError):
    """Base class for retained-memory restore reconciliation failures."""

    code = "sqlite_restore_memory_error"


class RestoreMemoryRefused(RestoreMemoryError):
    """The evidence or scope does not permit reconciliation; nothing was written."""

    code = "sqlite_restore_memory_refused"


class RestoreMemoryConflict(RestoreMemoryError):
    """The evidence contradicts or regresses already durable memory state."""

    code = "sqlite_restore_memory_conflict"


@dataclass(frozen=True, slots=True)
class MemoryRestoreScope:
    """The exact owner/tenant scope one memory reconciliation addresses."""

    owner_id: UUID
    tenant_id: UUID


@dataclass(frozen=True, slots=True)
class RetainedMemoryTombstone:
    """One exact retained record tombstone the host still considers current."""

    memory_id: UUID
    tombstoned_at: datetime
    reason: str
    evidence_digest: str
    source_epoch: int


@dataclass(frozen=True, slots=True)
class RetainedMemoryEvidence:
    """Complete current retained-memory evidence for one exact scope."""

    provenance_sha256: str
    scope: MemoryRestoreScope
    current_epoch: int
    tombstones: tuple[RetainedMemoryTombstone, ...]
    generated_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class RestoreMemoryAttestation:
    """A host verdict over one exact canonical memory evidence bundle."""

    bundle_digest: str
    marker_digest: str
    provenance_sha256: str
    owner_id: UUID
    tenant_id: UUID


class RestoreMemoryAuthority(Protocol):
    """Host-owned verifier of the exact memory evidence bundle and scope.

    ``attest`` must be local and bounded: it is called after the writer lock is
    held. An absent authority, a ``None`` verdict, an exception or a verdict for
    another bundle, marker or scope is a refusal; a caller cannot manufacture
    trust by constructing the attestation type or a digest-shaped string.
    """

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        scope: MemoryRestoreScope,
    ) -> RestoreMemoryAttestation | None:
        """Return the host attestation, or ``None`` when this host cannot vouch."""
        ...


@dataclass(frozen=True, slots=True)
class RestoreMemoryReport:
    """What one reconciliation transaction durably recorded for a scope.

    ``applied_count`` is the number of tombstones newly added by this call,
    ``tombstone_count`` the complete attested ledger size and ``marked_records``
    the active records moved to ``tombstoned`` in this call. An empty change is
    a verified exact replay, not a release: the quarantine marker remains.
    """

    marker_digest: str
    provenance_sha256: str
    evidence_digest: str
    tombstone_count: int
    applied_count: int
    marked_records: int
    removed_content_rows: int
    removed_keyword_rows: int
    epoch_before: int
    epoch_after: int
    first_merge: bool
    changed: bool


@dataclass(frozen=True, slots=True)
class RestoredMemoryReleaseState:
    """Bounded retained-memory state of a quarantined restore for release.

    ``present`` is true when any primary memory table or durable memory
    reconciliation ledger holds a row. Detection never assumes an empty backup
    merely because ``yantra_restore_memory_merge`` is absent. ``digest`` covers
    the exact scope, occupied tables and durable ledger rows so a change after
    inspection invalidates the release state digest.
    """

    scope: MemoryRestoreScope | None
    present: bool
    merge_present: bool
    evidence_digest: str | None
    tombstone_count: int
    epoch_after: int | None
    digest: str


@dataclass(frozen=True, slots=True)
class RestoredMemoryDeletionProof:
    """What a read-only release proof verified for one memory scope."""

    scope: MemoryRestoreScope
    evidence_digest: str
    tombstone_count: int
    epoch: int


@dataclass(frozen=True, slots=True)
class _StoredTombstone:
    memory_id: UUID
    tombstoned_at: datetime
    reason: str
    evidence_digest: str
    source_epoch: int
    applied_at: str | None = None
    merge_evidence_digest: str | None = None


@dataclass(frozen=True, slots=True)
class _MergeRow:
    provenance_sha256: str
    source_schema_version: int
    marker_digest: str
    evidence_digest: str
    tombstone_count: int
    epoch_before: int
    epoch_after: int


def _require_digest(value: str, label: str) -> str:
    lowered = value.lower()
    if _DIGEST_PATTERN.fullmatch(lowered) is None:
        raise RestoreMemoryRefused(f"memory restore {label} is not a SHA-256 hex digest")
    return lowered


def _require_evidence_digest(value: object, label: str) -> str:
    if not isinstance(value, str) or _EVIDENCE_DIGEST_PATTERN.fullmatch(value) is None:
        raise RestoreMemoryRefused(f"memory restore {label} is not a bounded hex digest")
    return value


def _require_reason(value: object) -> str:
    if not isinstance(value, str) or _REASON_PATTERN.fullmatch(value) is None:
        raise RestoreMemoryRefused("memory restore tombstone reason is not a bounded label")
    return value


def _require_utc(value: object, label: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise RestoreMemoryRefused(f"memory restore {label} must be a timezone-aware UTC instant")
    return value.astimezone(UTC)


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _require_bounded_int(value: object, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RestoreMemoryRefused(f"memory restore {label} is not an integer")
    if value < minimum or value > _MAX_INT64:
        raise RestoreMemoryRefused(f"memory restore {label} is out of bounds")
    return value


def _require_scope(principal: Principal, scope: MemoryRestoreScope) -> None:
    if principal.owner_id != scope.owner_id or principal.tenant_id != scope.tenant_id:
        raise RestoreMemoryRefused(
            "authenticated principal does not own the retained memory evidence scope"
        )


def _validate_path(path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        raise RestoreMemoryRefused("memory restore requires a local database file path")
    resolved = Path(raw)
    if not resolved.exists():
        raise RestoreMemoryRefused("memory restore target does not exist")
    if os.path.islink(resolved):
        raise RestoreMemoryRefused("memory restore target is a symlink")
    if not resolved.is_file():
        raise RestoreMemoryRefused("memory restore target is not a regular file")
    parent = resolved.parent if str(resolved.parent) else Path(".")
    if parent.is_symlink():
        raise RestoreMemoryRefused("memory restore directory is a symlink")
    if not parent.is_dir():
        raise RestoreMemoryRefused("memory restore directory does not exist")
    if hostfs.stat(parent).st_mode & 0o022:
        raise RestoreMemoryRefused("memory restore directory is group- or world-writable")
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
    if names != _EXPECTED_COLUMNS[name]:
        raise RestoreMemoryConflict(
            "an existing restore memory ledger table has an unrecognized structure"
        )


def _sample_clock(clock: RestoreEvidenceClock) -> datetime:
    try:
        sample = cast(object, clock.sample())
    except Exception:
        raise RestoreMemoryRefused("trusted memory restore clock could not be sampled") from None
    if (
        not isinstance(sample, datetime)
        or sample.tzinfo is None
        or sample.utcoffset() != timedelta(0)
    ):
        raise RestoreMemoryRefused("trusted memory restore clock is not a UTC instant")
    return sample.astimezone(UTC)


def _validate_evidence_structure(evidence: RetainedMemoryEvidence) -> None:
    if not isinstance(cast(object, evidence), RetainedMemoryEvidence):
        raise RestoreMemoryRefused("memory restore evidence is not a typed evidence bundle")
    scope = evidence.scope
    if not isinstance(cast(object, scope), MemoryRestoreScope):
        raise RestoreMemoryRefused("memory restore evidence scope is not a typed scope")
    if not isinstance(cast(object, scope.owner_id), UUID):
        raise RestoreMemoryRefused("memory restore evidence owner is not a UUID")
    if not isinstance(cast(object, scope.tenant_id), UUID):
        raise RestoreMemoryRefused("memory restore evidence tenant is not a UUID")
    _require_digest(evidence.provenance_sha256, "provenance")
    _require_bounded_int(evidence.current_epoch, "current epoch")
    _require_utc(evidence.generated_at, "generation time")
    _require_utc(evidence.expires_at, "evidence expiry")
    tombstones = evidence.tombstones
    if not isinstance(cast(object, tombstones), tuple):
        raise RestoreMemoryRefused("memory restore evidence tombstones must be a tuple")
    if len(tombstones) > MAX_RESTORE_MEMORY_TOMBSTONES:
        raise RestoreMemoryRefused("memory restore evidence exceeds the tombstone bound")
    seen: set[UUID] = set()
    for item in tombstones:
        if not isinstance(cast(object, item), RetainedMemoryTombstone):
            raise RestoreMemoryRefused("memory restore tombstone is not typed evidence")
        if not isinstance(cast(object, item.memory_id), UUID):
            raise RestoreMemoryRefused("memory restore tombstone id is not a UUID")
        if item.memory_id in seen:
            raise RestoreMemoryRefused("memory restore evidence holds duplicate tombstones")
        seen.add(item.memory_id)
        _require_utc(item.tombstoned_at, "tombstone time")
        _require_reason(item.reason)
        _require_evidence_digest(item.evidence_digest, "tombstone evidence digest")
        _require_bounded_int(item.source_epoch, "tombstone source epoch", minimum=1)


def _validate_evidence_time(evidence: RetainedMemoryEvidence, *, now: datetime) -> None:
    generated_at = _require_utc(evidence.generated_at, "generation time")
    expires_at = _require_utc(evidence.expires_at, "evidence expiry")
    if generated_at > now:
        raise RestoreMemoryRefused("memory restore evidence was generated after the trusted clock")
    if now >= expires_at:
        raise RestoreMemoryRefused("memory restore evidence has expired")
    if generated_at > expires_at:
        raise RestoreMemoryRefused("memory restore evidence expires before it was generated")
    for item in evidence.tombstones:
        if item.source_epoch > evidence.current_epoch:
            raise RestoreMemoryRefused(
                "memory restore tombstone source epoch exceeds the current scope epoch"
            )
        if _require_utc(item.tombstoned_at, "tombstone time") > generated_at:
            raise RestoreMemoryRefused(
                "memory restore tombstone was recorded after the evidence generation time"
            )


def canonical_retained_memory_evidence_digest(evidence: RetainedMemoryEvidence) -> str:
    """Return the canonical SHA-256 digest of one exact memory evidence bundle.

    The digest covers the scope, provenance, current epoch, validity window and
    every tombstone field. A host authority attests this exact value for the
    bundle it retained; changing any field yields a digest the host never
    attested.
    """
    _validate_evidence_structure(evidence)
    scope = evidence.scope
    parts: list[str] = [
        "yantra-restore-memory-evidence",
        str(scope.owner_id),
        str(scope.tenant_id),
        _require_digest(evidence.provenance_sha256, "provenance"),
        str(evidence.current_epoch),
        _utc_text(_require_utc(evidence.generated_at, "generation time")),
        _utc_text(_require_utc(evidence.expires_at, "evidence expiry")),
    ]
    for item in sorted(evidence.tombstones, key=lambda value: str(value.memory_id)):
        parts.extend(
            (
                "tombstone",
                str(item.memory_id),
                _utc_text(_require_utc(item.tombstoned_at, "tombstone time")),
                _require_reason(item.reason),
                _require_evidence_digest(item.evidence_digest, "tombstone evidence digest"),
                str(item.source_epoch),
            )
        )
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def _require_authority(
    authority: RestoreMemoryAuthority | None,
    *,
    bundle_digest: str,
    marker: RestoreQuarantineMarker,
    scope: MemoryRestoreScope,
) -> None:
    if authority is None:
        raise RestoreMemoryRefused(
            "retained memory evidence requires a host-owned attestation authority"
        )
    try:
        attestation = cast(
            object,
            authority.attest(bundle_digest=bundle_digest, marker=marker, scope=scope),
        )
    except Exception:
        raise RestoreMemoryRefused(
            "host memory evidence authority could not attest the retained bundle"
        ) from None
    if attestation is None:
        raise RestoreMemoryRefused(
            "host memory evidence authority did not attest the retained bundle"
        )
    if not isinstance(attestation, RestoreMemoryAttestation):
        raise RestoreMemoryRefused(
            "host memory evidence authority returned a malformed attestation"
        )
    try:
        attested_bundle = cast(object, attestation.bundle_digest)
        attested_marker = cast(object, attestation.marker_digest)
        attested_provenance = cast(object, attestation.provenance_sha256)
        attested_owner = cast(object, attestation.owner_id)
        attested_tenant = cast(object, attestation.tenant_id)
        if not (
            isinstance(attested_bundle, str)
            and isinstance(attested_marker, str)
            and isinstance(attested_provenance, str)
            and isinstance(attested_owner, UUID)
            and isinstance(attested_tenant, UUID)
        ):
            raise RestoreMemoryRefused(
                "host memory evidence authority returned a malformed attestation"
            )
        matches = (
            attested_bundle == bundle_digest
            and attested_marker == marker.marker_digest
            and attested_provenance == marker.provenance_sha256
            and attested_owner == scope.owner_id
            and attested_tenant == scope.tenant_id
        )
    except RestoreMemoryRefused:
        raise
    except Exception:
        raise RestoreMemoryRefused(
            "host memory evidence authority returned a malformed attestation"
        ) from None
    if not matches:
        raise RestoreMemoryRefused(
            "host memory evidence authority attested a different bundle, marker or scope"
        )


def _table_int(value: object, label: str, *, minimum: int = 0) -> int:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError) as exc:
        raise RestoreMemoryRefused(f"persisted memory restore {label} is not readable") from exc
    if isinstance(value, bool) or parsed < minimum or parsed > _MAX_INT64:
        raise RestoreMemoryRefused(f"persisted memory restore {label} is out of bounds")
    return parsed


def _read_restored_tombstones(
    connection: sqlite3.Connection, scope: MemoryRestoreScope
) -> dict[UUID, _StoredTombstone]:
    """Read the restored scope tombstone ledger with an over-bound sentinel."""
    rows = connection.execute(
        "SELECT memory_id, tombstoned_at, reason, evidence_digest, source_epoch"
        " FROM memory_tombstone"
        " WHERE owner_id = ? AND tenant_id = ?"
        " ORDER BY memory_id"
        " LIMIT ?",
        (str(scope.owner_id), str(scope.tenant_id), MAX_RESTORE_MEMORY_TOMBSTONES + 1),
    ).fetchall()
    if len(rows) > MAX_RESTORE_MEMORY_TOMBSTONES:
        raise RestoreMemoryRefused(
            "restored memory tombstone ledger exceeds the reconciliation bound"
        )
    result: dict[UUID, _StoredTombstone] = {}
    for memory_text_raw, tombstoned_text, reason, digest, source_epoch in rows:
        memory_text = str(memory_text_raw)
        try:
            memory_id = UUID(memory_text)
        except (TypeError, ValueError) as exc:
            raise RestoreMemoryRefused("restored memory tombstone id is not readable") from exc
        if memory_text != str(memory_id):
            raise RestoreMemoryRefused("restored memory tombstone id is not in canonical UUID form")
        if memory_id in result:
            raise RestoreMemoryRefused(
                "restored memory tombstone ledger holds duplicate normalized identifiers"
            )
        try:
            tombstoned_at = datetime.fromisoformat(str(tombstoned_text))
        except (TypeError, ValueError) as exc:
            raise RestoreMemoryRefused("restored memory tombstone time is not readable") from exc
        if tombstoned_at.tzinfo is None or tombstoned_at.utcoffset() is None:
            raise RestoreMemoryRefused("restored memory tombstone time is not timezone-aware")
        result[memory_id] = _StoredTombstone(
            memory_id=memory_id,
            tombstoned_at=tombstoned_at.astimezone(UTC),
            reason=str(reason),
            evidence_digest=str(digest),
            source_epoch=_table_int(source_epoch, "tombstone source epoch", minimum=0),
        )
    return result


def _read_epoch(connection: sqlite3.Connection, scope: MemoryRestoreScope) -> tuple[bool, int]:
    row = connection.execute(
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(scope.owner_id), str(scope.tenant_id)),
    ).fetchone()
    if row is None:
        return (False, 0)
    return (True, _table_int(row[0], "scope epoch", minimum=0))


def _require_scope_present(connection: sqlite3.Connection, scope: MemoryRestoreScope) -> None:
    row = connection.execute(
        "SELECT 1 FROM memory_record WHERE owner_id = ? AND tenant_id = ? LIMIT 1",
        (str(scope.owner_id), str(scope.tenant_id)),
    ).fetchone()
    if row is not None:
        return
    row = connection.execute(
        "SELECT 1 FROM memory_epoch WHERE owner_id = ? AND tenant_id = ? LIMIT 1",
        (str(scope.owner_id), str(scope.tenant_id)),
    ).fetchone()
    if row is None:
        raise RestoreMemoryRefused("retained memory scope is not present in the restored snapshot")


def _read_merge_row(connection: sqlite3.Connection, scope: MemoryRestoreScope) -> _MergeRow | None:
    if not _table_present(connection, _MERGE_TABLE):
        return None
    _require_table_shape(connection, _MERGE_TABLE)
    row = connection.execute(
        "SELECT provenance_sha256, source_schema_version, marker_digest,"
        " evidence_digest, tombstone_count, epoch_before, epoch_after"
        " FROM yantra_restore_memory_merge"
        " WHERE owner_id = ? AND tenant_id = ?",
        (str(scope.owner_id), str(scope.tenant_id)),
    ).fetchone()
    if row is None:
        return None
    return _MergeRow(
        provenance_sha256=str(row[0]),
        source_schema_version=_table_int(row[1], "merge schema version", minimum=1),
        marker_digest=str(row[2]),
        evidence_digest=str(row[3]),
        tombstone_count=_table_int(row[4], "merge tombstone count", minimum=0),
        epoch_before=_table_int(row[5], "merge previous epoch", minimum=0),
        epoch_after=_table_int(row[6], "merge resulting epoch", minimum=0),
    )


def _read_applied_tombstones(
    connection: sqlite3.Connection, scope: MemoryRestoreScope
) -> dict[UUID, _StoredTombstone]:
    if not _table_present(connection, _APPLIED_TABLE):
        return {}
    _require_table_shape(connection, _APPLIED_TABLE)
    rows = connection.execute(
        "SELECT memory_id, tombstoned_at, reason, evidence_digest, source_epoch,"
        " applied_at, merge_evidence_digest"
        " FROM yantra_restore_memory_tombstone"
        " WHERE owner_id = ? AND tenant_id = ?"
        " ORDER BY memory_id"
        " LIMIT ?",
        (str(scope.owner_id), str(scope.tenant_id), MAX_RESTORE_MEMORY_TOMBSTONES + 1),
    ).fetchall()
    if len(rows) > MAX_RESTORE_MEMORY_TOMBSTONES:
        raise RestoreMemoryConflict("restore memory ledger exceeds the bounded working set")
    result: dict[UUID, _StoredTombstone] = {}
    for (
        memory_text_raw,
        tombstoned_text,
        reason,
        digest,
        source_epoch,
        applied_at,
        merge_evidence_digest,
    ) in rows:
        memory_text = str(memory_text_raw)
        try:
            memory_id = UUID(memory_text)
            tombstoned_at = datetime.fromisoformat(str(tombstoned_text))
        except (TypeError, ValueError) as exc:
            raise RestoreMemoryConflict(
                "persisted restore memory tombstone rows are not readable"
            ) from exc
        if memory_text != str(memory_id):
            raise RestoreMemoryConflict(
                "persisted restore memory tombstone id is not in canonical UUID form"
            )
        if memory_id in result:
            raise RestoreMemoryConflict(
                "persisted restore memory tombstone ledger holds duplicate normalized identifiers"
            )
        if tombstoned_at.tzinfo is None or tombstoned_at.utcoffset() is None:
            raise RestoreMemoryConflict(
                "persisted restore memory tombstone time is not timezone-aware"
            )
        result[memory_id] = _StoredTombstone(
            memory_id=memory_id,
            tombstoned_at=tombstoned_at.astimezone(UTC),
            reason=str(reason),
            evidence_digest=str(digest),
            source_epoch=_table_int(source_epoch, "applied tombstone source epoch", minimum=0),
            applied_at=str(applied_at),
            merge_evidence_digest=str(merge_evidence_digest),
        )
    return result


def _matches(stored: _StoredTombstone, incoming: RetainedMemoryTombstone) -> bool:
    return (
        stored.memory_id == incoming.memory_id
        and stored.tombstoned_at == incoming.tombstoned_at.astimezone(UTC)
        and stored.reason == incoming.reason
        and stored.evidence_digest == incoming.evidence_digest
        and stored.source_epoch == incoming.source_epoch
    )


def _require_complete_superset(
    *,
    restored: dict[UUID, _StoredTombstone],
    incoming: dict[UUID, RetainedMemoryTombstone],
    applied: dict[UUID, _StoredTombstone],
) -> None:
    """Require incoming evidence to cover every restored row exactly.

    Restored tombstones are permanent evidence: a bundle that omits one is
    incomplete or stale, and one that changes any field is contradictory. Every
    row previously applied by a merge must still be present and exact in the
    restored ledger, so tampering cannot silently withdraw a merged tombstone.
    """
    for memory_id, stored in restored.items():
        item = incoming.get(memory_id)
        if item is None:
            raise RestoreMemoryRefused(
                "retained memory evidence is incomplete for the restored tombstone ledger"
            )
        if not _matches(stored, item):
            raise RestoreMemoryConflict(
                "retained memory evidence contradicts a restored memory tombstone"
            )
    for memory_id, previous in applied.items():
        item = incoming.get(memory_id)
        if item is None or not _matches(previous, item):
            raise RestoreMemoryConflict(
                "retained memory evidence cannot withdraw or change a merged tombstone"
            )
        current = restored.get(memory_id)
        if current is None or not _matches(current, item):
            raise RestoreMemoryConflict(
                "a previously merged memory tombstone is absent from the restored ledger"
            )


def require_restored_memory_exact_replay(
    connection: sqlite3.Connection,
    scope: MemoryRestoreScope,
    *,
    restored: dict[UUID, _StoredTombstone],
    applied: dict[UUID, _StoredTombstone],
    incoming: dict[UUID, RetainedMemoryTombstone],
) -> None:
    """Read-only proof that both ledgers and every deletion are exact.

    Both durable ledgers must equal the attested ledger exactly: neither a
    missing stored tombstone, a missing applied row, nor an extra unmerged row
    can be accepted as an exact replay. For each attested deletion the live
    record, if present, must still be tombstoned with no embedding reference and
    no restored content or keyword row may survive, all read on the supplied
    connection inside the caller's transaction. Any drift refuses and leaves
    the file quarantined.
    """
    if set(restored) != set(incoming) or len(restored) != len(incoming):
        raise RestoreMemoryConflict(
            "the restored memory tombstone ledger no longer matches the recorded merge evidence"
        )
    if set(applied) != set(incoming) or len(applied) != len(incoming):
        raise RestoreMemoryConflict(
            "the applied restore memory tombstone ledger no longer matches"
            " the recorded merge evidence"
        )
    owner = str(scope.owner_id)
    tenant = str(scope.tenant_id)
    for memory_id, item in sorted(incoming.items(), key=lambda pair: str(pair[0])):
        stored = restored.get(memory_id)
        if stored is None or not _matches(stored, item):
            raise RestoreMemoryConflict(
                "the restored memory tombstone ledger no longer matches the recorded merge evidence"
            )
        prior = applied.get(memory_id)
        if prior is None or not _matches(prior, item):
            raise RestoreMemoryConflict(
                "the applied restore memory tombstone ledger no longer matches"
                " the recorded merge evidence"
            )
        identity = str(memory_id)
        record_row = connection.execute(
            "SELECT state, embedding_ref, embedding_model FROM memory_record"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (owner, tenant, identity),
        ).fetchone()
        if record_row is not None:
            state, embedding_ref, embedding_model = record_row
            if (
                str(state) != "tombstoned"
                or embedding_ref is not None
                or embedding_model is not None
            ):
                raise RestoreMemoryConflict(
                    "an attested memory deletion is no longer enforced on the restored record"
                )
        content_row = connection.execute(
            "SELECT 1 FROM memory_content"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ? LIMIT 1",
            (owner, tenant, identity),
        ).fetchone()
        if content_row is not None:
            raise RestoreMemoryConflict(
                "revoked restored memory content is still present after the recorded merge"
            )
        keyword_row = connection.execute(
            "SELECT 1 FROM memory_keyword"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ? LIMIT 1",
            (owner, tenant, identity),
        ).fetchone()
        if keyword_row is not None:
            raise RestoreMemoryConflict(
                "revoked restored memory keyword rows are still present after the recorded merge"
            )


def _require_primary_shape(connection: sqlite3.Connection, name: str) -> None:
    if not _table_present(connection, name):
        return
    info = connection.execute(f"PRAGMA table_info({name})").fetchall()
    names = tuple(str(row[1]).lower() for row in info)
    if names != _PRIMARY_COLUMNS[name]:
        raise RestoreMemoryConflict(
            "an existing retained-memory table has an unrecognized structure"
        )


def _require_release_memory_schema(connection: sqlite3.Connection) -> None:
    if any(not _table_present(connection, name) for name in _MEMORY_TABLES):
        raise RestoreMemoryRefused(
            "restored snapshot has no retained-memory schema to prove; quarantine is preserved"
        )
    for name in _MEMORY_TABLES:
        _require_primary_shape(connection, name)
    for name in _EXPECTED_COLUMNS:
        _require_table_shape(connection, name)


def _memory_state_digest(
    scope: MemoryRestoreScope | None,
    *,
    occupied: frozenset[str],
    merge: _MergeRow | None,
    restored: dict[UUID, _StoredTombstone],
    applied: dict[UUID, _StoredTombstone],
    has_epoch: bool,
    epoch: int,
) -> str:
    parts: list[str] = ["yantra-restore-memory-release-state"]
    if scope is None:
        parts.append("absent")
    else:
        parts.extend(("scope", str(scope.owner_id), str(scope.tenant_id)))
        parts.extend(("occupied", *sorted(occupied)))
        if merge is None:
            parts.extend(("merge", "absent"))
        else:
            parts.extend(
                (
                    "merge",
                    merge.provenance_sha256,
                    str(merge.source_schema_version),
                    merge.marker_digest,
                    merge.evidence_digest,
                    str(merge.tombstone_count),
                    str(merge.epoch_before),
                    str(merge.epoch_after),
                )
            )
        for item in sorted(restored.values(), key=lambda value: str(value.memory_id)):
            parts.extend(
                (
                    "restored",
                    str(item.memory_id),
                    _utc_text(item.tombstoned_at),
                    item.reason,
                    item.evidence_digest,
                    str(item.source_epoch),
                )
            )
        for item in sorted(applied.values(), key=lambda value: str(value.memory_id)):
            parts.extend(
                (
                    "applied",
                    str(item.memory_id),
                    _utc_text(item.tombstoned_at),
                    item.reason,
                    item.evidence_digest,
                    str(item.source_epoch),
                    item.applied_at or "",
                    item.merge_evidence_digest or "",
                )
            )
        parts.extend(("epoch", "1" if has_epoch else "0", str(epoch)))
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def read_restored_memory_release_state(
    connection: sqlite3.Connection,
) -> RestoredMemoryReleaseState:
    """Read the bounded retained-memory state of a quarantined restore.

    The first and last owner/tenant keys of each primary and reconciliation
    table are read in index order, so a restore
    that carries memory without any merge table is still detected. At most one
    owner/tenant scope is supported: a snapshot carrying memories for more than
    one scope, or a malformed scope identifier, refuses instead of widening
    release authority. A genuinely memory-empty snapshot (including one whose
    migration-5 tables are absent) yields ``present = False``.
    """
    for name in (*_MEMORY_TABLES, _MERGE_TABLE, _APPLIED_TABLE):
        if not _table_present(connection, name):
            continue
        if name in _PRIMARY_COLUMNS:
            _require_primary_shape(connection, name)
        else:
            _require_table_shape(connection, name)

    occupied_by_scope: dict[MemoryRestoreScope, set[str]] = {}
    try:
        for table in (*_MEMORY_TABLES, _MERGE_TABLE, _APPLIED_TABLE):
            if not _table_present(connection, table):
                continue
            first = connection.execute(
                f"SELECT owner_id, tenant_id FROM {table} "  # noqa: S608
                "ORDER BY owner_id, tenant_id LIMIT 1"
            ).fetchone()
            if first is None:
                continue
            last = connection.execute(
                f"SELECT owner_id, tenant_id FROM {table} "  # noqa: S608
                "ORDER BY owner_id DESC, tenant_id DESC LIMIT 1"
            ).fetchone()
            if last is None:
                raise RestoreMemoryConflict("the restored retained-memory scope changed")
            for owner_raw, tenant_raw in (first, last):
                owner_text = str(owner_raw)
                tenant_text = str(tenant_raw)
                try:
                    owner_uuid = UUID(owner_text)
                    tenant_uuid = UUID(tenant_text)
                except (TypeError, ValueError) as exc:
                    raise RestoreMemoryRefused(
                        "restored retained-memory scope identifier is not readable"
                    ) from exc
                if owner_text != str(owner_uuid) or tenant_text != str(tenant_uuid):
                    raise RestoreMemoryRefused(
                        "restored retained-memory scope identifier is not canonical"
                    )
                scope = MemoryRestoreScope(owner_id=owner_uuid, tenant_id=tenant_uuid)
                occupied_by_scope.setdefault(scope, set()).add(table)
                if len(occupied_by_scope) > 1:
                    raise RestoreMemoryRefused(
                        "restored retained memory spans more than one owner/tenant scope"
                    )
    except sqlite3.Error:
        raise RestoreMemoryRefused("restored retained-memory state is not readable") from None

    if not occupied_by_scope:
        digest = _memory_state_digest(
            None,
            occupied=frozenset(),
            merge=None,
            restored={},
            applied={},
            has_epoch=False,
            epoch=0,
        )
        return RestoredMemoryReleaseState(
            scope=None,
            present=False,
            merge_present=False,
            evidence_digest=None,
            tombstone_count=0,
            epoch_after=None,
            digest=digest,
        )

    scope, occupied = next(iter(occupied_by_scope.items()))
    _require_release_memory_schema(connection)
    try:
        merge = _read_merge_row(connection, scope)
        restored = _read_restored_tombstones(connection, scope)
        applied = _read_applied_tombstones(connection, scope)
        has_epoch, epoch = _read_epoch(connection, scope)
    except sqlite3.Error:
        raise RestoreMemoryRefused("restored retained-memory ledger is not readable") from None
    digest = _memory_state_digest(
        scope,
        occupied=frozenset(occupied),
        merge=merge,
        restored=restored,
        applied=applied,
        has_epoch=has_epoch,
        epoch=epoch,
    )
    return RestoredMemoryReleaseState(
        scope=scope,
        present=True,
        merge_present=merge is not None,
        evidence_digest=None if merge is None else merge.evidence_digest,
        tombstone_count=len(restored) if merge is None else merge.tombstone_count,
        epoch_after=merge.epoch_after if merge is not None else (epoch if has_epoch else None),
        digest=digest,
    )


def require_restored_memory_attestation(
    authority: RestoreMemoryAuthority | None,
    *,
    evidence: RetainedMemoryEvidence,
    marker: RestoreQuarantineMarker,
) -> str:
    """Require a fresh exact host attestation of one memory evidence bundle."""
    _validate_evidence_structure(evidence)
    scope = evidence.scope
    bundle_digest = canonical_retained_memory_evidence_digest(evidence)
    _require_authority(authority, bundle_digest=bundle_digest, marker=marker, scope=scope)
    return bundle_digest


def verify_restored_memory_deletion_proof(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    scope: MemoryRestoreScope,
    evidence: RetainedMemoryEvidence,
    now: datetime,
) -> RestoredMemoryDeletionProof:
    """Read-only proof of the exact trusted ledger against durable restore state.

    Validates the evidence structure and freshness at ``now``, requires the
    frozen memory schema and live scope, and requires the durable merge row,
    restored tombstone ledger, applied ledger and scope epoch to match the
    attested evidence exactly. It then re-proves every attested deletion is
    enforced on the live record, embeddings, content and keyword rows. This
    helper never writes and is shared with the merge replay path.
    """
    _validate_evidence_structure(evidence)
    checked_now = _require_utc(now, "trusted time")
    _validate_evidence_time(evidence, now=checked_now)
    if evidence.scope != scope:
        raise RestoreMemoryRefused(
            "retained memory evidence scope does not match the release scope"
        )
    provenance = _require_digest(evidence.provenance_sha256, "provenance")
    if provenance != marker.provenance_sha256:
        raise RestoreMemoryRefused(
            "retained memory evidence provenance does not match the quarantine marker"
        )
    bundle_digest = canonical_retained_memory_evidence_digest(evidence)
    _require_release_memory_schema(connection)
    _require_scope_present(connection, scope)
    try:
        restored = _read_restored_tombstones(connection, scope)
        applied = _read_applied_tombstones(connection, scope)
        has_epoch, previous_epoch = _read_epoch(connection, scope)
        merge = _read_merge_row(connection, scope)
    except sqlite3.Error:
        raise RestoreMemoryRefused("restored retained-memory ledger is not readable") from None
    incoming = {item.memory_id: item for item in evidence.tombstones}
    _require_complete_superset(restored=restored, incoming=incoming, applied=applied)
    if merge is None:
        raise RestoreMemoryRefused(
            "retained memory has no durable reconciliation merge for this scope"
        )
    if not has_epoch or previous_epoch != evidence.current_epoch:
        raise RestoreMemoryConflict(
            "the restored memory epoch no longer matches the recorded merge evidence"
        )
    if (
        merge.provenance_sha256 != provenance
        or merge.marker_digest != marker.marker_digest
        or merge.source_schema_version != marker.source_schema_version
    ):
        raise RestoreMemoryConflict(
            "the durable memory merge evidence belongs to another provenance or quarantine marker"
        )
    if merge.epoch_before > merge.epoch_after:
        raise RestoreMemoryConflict("the durable memory merge epoch is inconsistent")
    if merge.evidence_digest != bundle_digest:
        raise RestoreMemoryConflict(
            "current retained memory evidence does not match the durable memory merge"
        )
    if merge.tombstone_count != len(incoming) or merge.epoch_after != evidence.current_epoch:
        raise RestoreMemoryConflict(
            "the durable memory merge does not match the attested ledger or epoch"
        )
    require_restored_memory_exact_replay(
        connection,
        scope,
        restored=restored,
        applied=applied,
        incoming=incoming,
    )
    return RestoredMemoryDeletionProof(
        scope=scope,
        evidence_digest=bundle_digest,
        tombstone_count=len(incoming),
        epoch=evidence.current_epoch,
    )


def _require_pre_authority_state(
    connection: sqlite3.Connection,
    *,
    marker: RestoreQuarantineMarker,
    evidence: RetainedMemoryEvidence,
    now: datetime,
) -> None:
    """Validate the durable marker, schema and freshness before attestation."""
    try:
        durable_marker = read_quarantine_marker(connection)
    except SQLiteQuarantineMarkerError as exc:
        raise RestoreMemoryRefused("restore quarantine marker is not valid") from exc
    if durable_marker is None:
        raise RestoreMemoryRefused("database is not a quarantined restored snapshot")
    if durable_marker != marker:
        raise RestoreMemoryRefused("supplied quarantine marker does not match the durable marker")
    if any(not _table_present(connection, name) for name in _MEMORY_TABLES):
        raise RestoreMemoryRefused(
            "restored snapshot has no retained-memory schema to reconcile; quarantine is preserved"
        )
    _validate_evidence_time(evidence, now=now)
    _require_scope_present(connection, evidence.scope)


def merge_restored_memory_evidence(
    database: str | os.PathLike[str],
    *,
    marker: RestoreQuarantineMarker,
    principal: Principal,
    evidence: RetainedMemoryEvidence,
    clock: RestoreEvidenceClock,
    authority: RestoreMemoryAuthority | None = None,
) -> RestoreMemoryReport:
    """Reconcile one owner/tenant retained-memory scope after a SQLite restore.

    Runs exactly one ``BEGIN IMMEDIATE`` transaction on the quarantined copy.
    The host clock and attestation authority are sampled only after the write
    lock is held, and every validation happens before the first write, so any
    refusal or failure rolls the whole transaction back, leaving the file
    quarantined and unchanged. The quarantine marker is never removed here.
    """
    _validate_evidence_structure(evidence)
    path = _validate_path(database)
    scope = evidence.scope
    _require_scope(principal, scope)
    provenance = _require_digest(evidence.provenance_sha256, "provenance")
    if provenance != marker.provenance_sha256:
        raise RestoreMemoryRefused(
            "retained memory evidence provenance does not match the quarantine marker"
        )
    bundle_digest = canonical_retained_memory_evidence_digest(evidence)

    connection = _open_writer(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            now = _sample_clock(clock)
            _require_pre_authority_state(
                connection,
                marker=marker,
                evidence=evidence,
                now=now,
            )
            _require_authority(
                authority,
                bundle_digest=bundle_digest,
                marker=marker,
                scope=scope,
            )
            rechecked_now = _sample_clock(clock)
            if rechecked_now < now:
                raise RestoreMemoryRefused(
                    "trusted memory restore clock regressed during attestation"
                )
            _validate_evidence_time(evidence, now=rechecked_now)
            report = _reconcile_in_transaction(
                connection,
                marker=marker,
                principal=principal,
                evidence=evidence,
                provenance=provenance,
                bundle_digest=bundle_digest,
                now=rechecked_now,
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
    marker: RestoreQuarantineMarker,
    principal: Principal,
    evidence: RetainedMemoryEvidence,
    provenance: str,
    bundle_digest: str,
    now: datetime,
) -> RestoreMemoryReport:
    scope = evidence.scope
    _require_scope(principal, scope)
    try:
        durable_marker = read_quarantine_marker(connection)
    except SQLiteQuarantineMarkerError as exc:
        raise RestoreMemoryRefused("restore quarantine marker is not valid") from exc
    if durable_marker is None:
        raise RestoreMemoryRefused("database is not a quarantined restored snapshot")
    if durable_marker != marker:
        raise RestoreMemoryRefused("supplied quarantine marker does not match the durable marker")
    if any(not _table_present(connection, name) for name in _MEMORY_TABLES):
        raise RestoreMemoryRefused(
            "restored snapshot has no retained-memory schema to reconcile; quarantine is preserved"
        )
    _validate_evidence_time(evidence, now=now)
    _require_scope_present(connection, scope)

    restored = _read_restored_tombstones(connection, scope)
    incoming = {item.memory_id: item for item in evidence.tombstones}
    applied = _read_applied_tombstones(connection, scope)
    _require_complete_superset(restored=restored, incoming=incoming, applied=applied)

    has_epoch, previous_epoch = _read_epoch(connection, scope)
    if previous_epoch > evidence.current_epoch:
        raise RestoreMemoryConflict("retained memory evidence regresses the restored scope epoch")
    existing_merge = _read_merge_row(connection, scope)
    if existing_merge is not None:
        if (
            existing_merge.provenance_sha256 != provenance
            or existing_merge.marker_digest != marker.marker_digest
            or existing_merge.source_schema_version != marker.source_schema_version
        ):
            raise RestoreMemoryConflict(
                "a different retained memory provenance was already merged for this scope"
            )
        if existing_merge.epoch_after > evidence.current_epoch:
            raise RestoreMemoryConflict(
                "retained memory evidence regresses a previously merged scope epoch"
            )
        if existing_merge.evidence_digest == bundle_digest:
            if (
                not has_epoch
                or previous_epoch != evidence.current_epoch
                or existing_merge.tombstone_count != len(incoming)
                or existing_merge.epoch_after != evidence.current_epoch
            ):
                raise RestoreMemoryConflict(
                    "the restored memory state no longer matches the recorded merge evidence"
                )
            require_restored_memory_exact_replay(
                connection,
                scope,
                restored=restored,
                applied=applied,
                incoming=incoming,
            )
            return RestoreMemoryReport(
                marker_digest=marker.marker_digest,
                provenance_sha256=provenance,
                evidence_digest=bundle_digest,
                tombstone_count=len(restored),
                applied_count=0,
                marked_records=0,
                removed_content_rows=0,
                removed_keyword_rows=0,
                epoch_before=previous_epoch,
                epoch_after=previous_epoch,
                first_merge=False,
                changed=False,
            )
    for statement in (_MERGE_CREATE, _APPLIED_CREATE):
        connection.execute(statement)
    for name in _EXPECTED_COLUMNS:
        _require_table_shape(connection, name)

    now_text = _utc_text(now)
    marked_records = 0
    removed_content = 0
    removed_keyword = 0
    new_tombstones = 0
    for item in sorted(evidence.tombstones, key=lambda value: str(value.memory_id)):
        owner = str(scope.owner_id)
        tenant = str(scope.tenant_id)
        identity = str(item.memory_id)
        tombstoned_at = _utc_text(item.tombstoned_at)
        keyword_cursor = connection.execute(
            "DELETE FROM memory_keyword WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (owner, tenant, identity),
        )
        removed_keyword += max(keyword_cursor.rowcount, 0)
        content_cursor = connection.execute(
            "DELETE FROM memory_content WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (owner, tenant, identity),
        )
        removed_content += max(content_cursor.rowcount, 0)
        updated = connection.execute(
            "UPDATE memory_record SET state = 'tombstoned', tombstoned_at = ?,"
            " tombstone_reason = ?, embedding_ref = NULL, embedding_model = NULL"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ? AND state = 'active'",
            (tombstoned_at, item.reason, owner, tenant, identity),
        )
        marked_records += max(updated.rowcount, 0)
        # Preserve a stronger existing tombstone skeleton: an already
        # tombstoned record keeps its original time and reason, but any stray
        # restored embedding references are still cleared.
        connection.execute(
            "UPDATE memory_record SET embedding_ref = NULL, embedding_model = NULL"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?"
            "   AND state = 'tombstoned'"
            "   AND (embedding_ref IS NOT NULL OR embedding_model IS NOT NULL)",
            (owner, tenant, identity),
        )
        previous_row = restored.get(item.memory_id)
        if previous_row is None:
            connection.execute(
                "INSERT INTO memory_tombstone"
                " (owner_id, tenant_id, memory_id, tombstoned_at, reason,"
                "  evidence_digest, source_epoch)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    owner,
                    tenant,
                    identity,
                    tombstoned_at,
                    item.reason,
                    item.evidence_digest,
                    item.source_epoch,
                ),
            )
            new_tombstones += 1
        if item.memory_id not in applied:
            connection.execute(
                "INSERT INTO yantra_restore_memory_tombstone"
                " (owner_id, tenant_id, memory_id, tombstoned_at, reason,"
                "  evidence_digest, source_epoch, applied_at, merge_evidence_digest)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    owner,
                    tenant,
                    identity,
                    tombstoned_at,
                    item.reason,
                    item.evidence_digest,
                    item.source_epoch,
                    now_text,
                    bundle_digest,
                ),
            )

    epoch_before = previous_epoch
    if has_epoch:
        if evidence.current_epoch > previous_epoch:
            connection.execute(
                "UPDATE memory_epoch SET epoch = ?, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ?",
                (
                    evidence.current_epoch,
                    now_text,
                    str(scope.owner_id),
                    str(scope.tenant_id),
                ),
            )
    else:
        # Establish the explicit baseline row even at epoch zero so a later
        # exact replay sees the same durable state it recorded.
        connection.execute(
            "INSERT INTO memory_epoch (owner_id, tenant_id, epoch, updated_at) VALUES (?, ?, ?, ?)",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                evidence.current_epoch,
                now_text,
            ),
        )

    if existing_merge is None:
        connection.execute(
            "INSERT INTO yantra_restore_memory_merge"
            " (owner_id, tenant_id, provenance_sha256, source_schema_version,"
            "  marker_digest, evidence_digest, tombstone_count, epoch_before,"
            "  epoch_after, merged_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(scope.owner_id),
                str(scope.tenant_id),
                provenance,
                marker.source_schema_version,
                marker.marker_digest,
                bundle_digest,
                len(incoming),
                previous_epoch,
                evidence.current_epoch,
                now_text,
                now_text,
            ),
        )
    else:
        connection.execute(
            "UPDATE yantra_restore_memory_merge SET evidence_digest = ?,"
            " tombstone_count = ?, epoch_after = ?, updated_at = ?"
            " WHERE owner_id = ? AND tenant_id = ?",
            (
                bundle_digest,
                len(incoming),
                evidence.current_epoch,
                now_text,
                str(scope.owner_id),
                str(scope.tenant_id),
            ),
        )

    return RestoreMemoryReport(
        marker_digest=marker.marker_digest,
        provenance_sha256=provenance,
        evidence_digest=bundle_digest,
        tombstone_count=len(incoming),
        applied_count=new_tombstones,
        marked_records=marked_records,
        removed_content_rows=removed_content,
        removed_keyword_rows=removed_keyword,
        epoch_before=epoch_before,
        epoch_after=evidence.current_epoch,
        first_merge=existing_merge is None,
        changed=True,
    )


__all__ = [
    "MAX_RESTORE_MEMORY_TOMBSTONES",
    "MemoryRestoreScope",
    "RestoredMemoryDeletionProof",
    "RestoredMemoryReleaseState",
    "RestoreMemoryAttestation",
    "RestoreMemoryAuthority",
    "RestoreMemoryConflict",
    "RestoreMemoryError",
    "RestoreMemoryRefused",
    "RestoreMemoryReport",
    "RetainedMemoryEvidence",
    "RetainedMemoryTombstone",
    "canonical_retained_memory_evidence_digest",
    "merge_restored_memory_evidence",
    "read_restored_memory_release_state",
    "require_restored_memory_attestation",
    "require_restored_memory_exact_replay",
    "verify_restored_memory_deletion_proof",
]
