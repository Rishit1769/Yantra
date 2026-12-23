"""Host-privileged verified artifact snapshot manifest (dream_build.md §12.8).

Scope
-----
The artifact transaction protocol requires a backup to cover both the database
and the immutable artifact content it references, and to verify hashes and
lineage. This module is the manifest half of that requirement:

* a snapshot file is validated offline with the existing
  :func:`yantra.storage.sqlite_backup.verify_snapshot` primitive, so SQLite
  integrity, the migration ledger, foreign keys and the recorded row identities
  are proven before any artifact row is read;
* every committed *active* artifact reference in that snapshot is decoded with
  the artifact metadata module's canonical row decoder, which re-derives the
  immutable evidence digest from the stored columns and the exact normalized
  content reference. A row that is tombstoned is excluded; a row that no longer
  matches its own evidence, a malformed content reference or an inconsistent
  owner/lineage/identity/time/size value fails the whole manifest;
* the manifest binds the snapshot's SHA-256 to one canonical, versioned,
  ordered list of entries. Each entry carries only the identity and hash fields
  needed to verify it: owner, tenant, artifact id, content reference, digest,
  size, version, registration time and the metadata evidence digest;
* referenced content is proven through
  :class:`yantra.storage.artifact_bytes.ArtifactByteReader`, which revalidates
  the trusted store root and re-hashes the exact bytes at the content address.
  Absent, truncated or mismatched bytes are a failure, never a skipped entry;
* byte reads are deduplicated by digest while every distinct owner/tenant
  reference stays a separate entry, so a shared content blob is hashed once
  but never collapses two scopes;
* the scan is bounded: reference count, per-artifact read size and the
  aggregate distinct-content byte budget are all explicit, and a snapshot whose
  active reference count exceeds the bound is refused rather than partially
  read;
* the snapshot is re-hashed and its file identity re-checked after the scan, so
  a snapshot that changed while the manifest was being built fails closed.

The produced manifest is private trusted evidence for a backup/restore path. It
is never disclosed to a model or connector and it deliberately contains no raw
artifact bytes: the bytes are read, hashed and discarded.

Trust boundary
--------------
* This is a host-privileged, store-wide operation. It does not accept a
  ``Principal`` and performs no per-request authorization; it is only for the
  trusted backup/restore owner of the host store. Scope identity is carried in
  every entry so a later restore can bind content back to its owner/tenant.
* The snapshot path is a host-supplied local file. It is resolved and validated
  by the existing backup primitive and opened read-only; no path, SQL text or
  content reference is accepted from a caller, model or request payload.
* The byte reader is host-supplied and already bound to one verified private
  store root. Its failures are collapsed into one bounded "not available"
  outcome; no host path, digest or payload is disclosed in an error message.
* The manifest digest is a canonical JSON SHA-256 over the snapshot hash, the
  snapshot size and schema version, the total content evidence and every
  ordered entry. Recomputing it detects any altered field.

What this module deliberately does not claim
--------------------------------------------
* It does not copy, move, encrypt, purge or restore artifact bytes, and it does
  not produce the database backup itself. Physical backup, purge eligibility
  and restore admission remain separate units.
* It does not take a read lease and does not exclude a concurrent writer. A
  tombstone or purge committed after the snapshot was taken cannot invalidate
  the snapshot's evidence; reconciling post-backup tombstones belongs to the
  restore path. Conversely, a purge that removes bytes between the manifest
  scan and a later restore surfaces as unavailable content.
* It does not prove that the store root is unmodified after the manifest is
  produced; verification requires running this module again against the same
  snapshot and store.
* It is blocking. Call it from a worker thread.
* No Windows or non-POSIX host is verified here. The underlying byte reader and
  backup primitives fail closed where their required host operations are
  unavailable.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, cast
from uuid import UUID

from pydantic import JsonValue

from yantra import hostfs
from yantra.core.errors import StorageError
from yantra.core.serialization import CanonicalJSONError, canonical_json_digest
from yantra.storage.artifact_bytes import (
    MAX_ARTIFACT_BYTES,
    ArtifactByteError,
    ArtifactByteReader,
)
from yantra.storage.artifact_metadata import (
    _SELECT_COLUMNS as _METADATA_COLUMNS,  # pyright: ignore[reportPrivateUsage]
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataError,
    ArtifactMetadataRecord,
    ArtifactMetadataState,
    _decode_row,  # pyright: ignore[reportPrivateUsage]
)
from yantra.storage.sqlite import BUSY_TIMEOUT_MS
from yantra.storage.sqlite_backup import (
    SQLiteBackupError,
    SQLiteSnapshotReport,
    verify_snapshot,
)

MANIFEST_SCHEMA_VERSION: Final = "artifact.backup.manifest/1"

#: Smallest migration ledger that owns the artifact metadata table.
MIN_SNAPSHOT_SCHEMA_VERSION: Final = 4

#: Default bound on the number of active references one manifest may cover.
DEFAULT_MAX_REFERENCES: Final = 1_000

#: Upper bound accepted for ``ArtifactBackupLimits.max_references``.
MAX_REFERENCE_CEILING: Final = 5_000

#: Ceiling for the aggregate distinct-content byte budget (1 TiB).
MAX_AGGREGATE_BYTES_CEILING: Final = 1024 * 1024 * 1024 * 1024

_HASH_CHUNK_BYTES: Final = 1024 * 1024


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactBackupManifestError(StorageError):
    """Base class for artifact snapshot manifest failures; no paths or payloads."""

    code = "artifact_backup_manifest_error"


class ArtifactBackupManifestInvalidRequestError(ArtifactBackupManifestError):
    """The caller supplied the wrong value type or an out-of-bound limit."""

    code = "artifact_backup_manifest_invalid_request"


class ArtifactBackupManifestUnavailableError(ArtifactBackupManifestError):
    """The snapshot or its referenced artifact content cannot be verified.

    This is the "unavailable, not success" outcome: an unreadable snapshot, a
    snapshot without artifact metadata, or referenced bytes that are absent,
    truncated or mismatched all share it.
    """

    code = "artifact_backup_manifest_unavailable"


class ArtifactBackupManifestIntegrityError(ArtifactBackupManifestError):
    """Stored metadata, the snapshot or the manifest no longer matches its evidence."""

    code = "artifact_backup_manifest_integrity"


class ArtifactBackupManifestLimitExceededError(ArtifactBackupManifestError):
    """The scan would exceed an explicit reference, read-size or byte bound."""

    code = "artifact_backup_manifest_limit_exceeded"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactBackupLimits:
    """Explicit bounds for one manifest build or verification.

    ``max_references`` bounds how many committed active references may be
    scanned. ``max_read_bytes`` is the per-artifact read limit handed to the
    byte reader. ``max_aggregate_bytes`` caps the sum of the *distinct* content
    sizes that will be hashed, so deduplicated blobs count once.
    """

    max_references: int = DEFAULT_MAX_REFERENCES
    max_read_bytes: int = MAX_ARTIFACT_BYTES
    max_aggregate_bytes: int = 8 * 1024 * 1024 * 1024

    def __post_init__(self) -> None:
        _require_bound("max_references", self.max_references, MAX_REFERENCE_CEILING)
        _require_bound("max_read_bytes", self.max_read_bytes, MAX_ARTIFACT_BYTES)
        _require_bound("max_aggregate_bytes", self.max_aggregate_bytes, MAX_AGGREGATE_BYTES_CEILING)
        if self.max_read_bytes > self.max_aggregate_bytes:
            raise ArtifactBackupManifestInvalidRequestError(
                "max_read_bytes cannot exceed max_aggregate_bytes"
            )


@dataclass(frozen=True, slots=True)
class ArtifactManifestEntry:
    """One committed active artifact reference included in the manifest.

    The entry carries identity and hash evidence only. It never carries payload
    bytes, a host path or a filesystem locator beyond the portable canonical
    content reference.
    """

    owner_id: UUID
    tenant_id: UUID
    artifact_id: UUID
    content_ref: str
    digest: str
    size_bytes: int
    version: int
    registered_at: datetime
    evidence_digest: str


@dataclass(frozen=True, slots=True)
class ArtifactBackupManifest:
    """Verified snapshot binding plus every committed active reference.

    ``snapshot_sha256`` binds the database file that was scanned.
    ``distinct_content_count`` and ``total_content_bytes`` describe the
    deduplicated content set that was actually re-hashed. ``manifest_digest``
    is the canonical digest over all of these fields.
    """

    snapshot_sha256: str
    snapshot_size_bytes: int
    snapshot_schema_version: int
    entries: tuple[ArtifactManifestEntry, ...]
    distinct_content_count: int
    total_content_bytes: int
    manifest_digest: str


@dataclass(frozen=True, slots=True)
class ArtifactBackupManifestReport:
    """Result of re-verifying a manifest against a snapshot and its content."""

    manifest: ArtifactBackupManifest
    verified_entries: int
    verified_contents: int
    verified_bytes: int


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def create_artifact_backup_manifest(
    snapshot: str | os.PathLike[str],
    *,
    reader: ArtifactByteReader,
    limits: ArtifactBackupLimits | None = None,
) -> ArtifactBackupManifest:
    """Build and verify one manifest for a trusted snapshot.

    The snapshot is validated offline, its active artifact references are
    decoded and bounded, and every distinct referenced content blob is re-hashed
    through ``reader``. Any absent, mismatched or over-budget evidence raises a
    typed error and no partial manifest is returned. Blocking.
    """
    byte_reader = _require_reader(reader)
    effective = _require_limits(limits)
    report = _verified_snapshot(snapshot)
    return _derive_manifest(report, byte_reader, effective)


def verify_artifact_backup_manifest(
    snapshot: str | os.PathLike[str],
    manifest: ArtifactBackupManifest,
    *,
    reader: ArtifactByteReader,
    limits: ArtifactBackupLimits | None = None,
) -> ArtifactBackupManifestReport:
    """Re-derive a manifest from the snapshot and require an exact match.

    The supplied manifest's own digest is checked first, then the snapshot is
    revalidated, every reference is re-decoded and every distinct content blob
    is re-hashed. A changed snapshot, a changed store, a changed entry or a
    changed manifest digest raises ``ArtifactBackupManifestIntegrityError`` (or
    ``...UnavailableError`` for missing content) and returns nothing. Blocking.
    """
    byte_reader = _require_reader(reader)
    effective = _require_limits(limits)
    supplied = _require_manifest(manifest)
    _require_manifest_digest(supplied)
    report = _verified_snapshot(snapshot)
    derived = _derive_manifest(report, byte_reader, effective)
    if derived != supplied:
        raise ArtifactBackupManifestIntegrityError(
            "the artifact backup manifest does not match the snapshot"
        )
    return ArtifactBackupManifestReport(
        manifest=derived,
        verified_entries=len(derived.entries),
        verified_contents=derived.distinct_content_count,
        verified_bytes=derived.total_content_bytes,
    )


# ---------------------------------------------------------------------------
# Derivation.
# ---------------------------------------------------------------------------


def _verified_snapshot(snapshot: object) -> SQLiteSnapshotReport:
    """Validate the snapshot file through the reviewed backup primitive."""
    try:
        report = verify_snapshot(cast("str | os.PathLike[str]", snapshot))
    except SQLiteBackupError:
        raise ArtifactBackupManifestUnavailableError("the snapshot cannot be verified") from None
    if report.schema_version < MIN_SNAPSHOT_SCHEMA_VERSION:
        raise ArtifactBackupManifestUnavailableError(
            "the snapshot does not record artifact metadata"
        )
    return report


def _derive_manifest(
    report: SQLiteSnapshotReport,
    reader: ArtifactByteReader,
    limits: ArtifactBackupLimits,
) -> ArtifactBackupManifest:
    before = _file_identity(report.path)
    rows = _read_active_rows(report.path, limits)
    entries: list[ArtifactManifestEntry] = []
    contents: dict[str, int] = {}
    for row in rows:
        record = _decode_active_row(row)
        entry = ArtifactManifestEntry(
            owner_id=record.owner_id,
            tenant_id=record.tenant_id,
            artifact_id=record.artifact_id,
            content_ref=record.content_ref,
            digest=record.digest,
            size_bytes=record.size_bytes,
            version=record.version,
            registered_at=record.registered_at,
            evidence_digest=record.evidence_digest,
        )
        entries.append(entry)
        previous = contents.get(record.digest)
        if previous is not None and previous != record.size_bytes:
            raise ArtifactBackupManifestIntegrityError(
                "referenced artifact content has inconsistent sizes"
            )
        contents[record.digest] = record.size_bytes

    _require_budget(entries, contents, limits)
    _verify_content(contents, reader, limits)
    _require_unchanged_snapshot(report.path, report.sha256, before)

    total_content_bytes = sum(contents.values())
    manifest = ArtifactBackupManifest(
        snapshot_sha256=report.sha256,
        snapshot_size_bytes=report.size_bytes,
        snapshot_schema_version=report.schema_version,
        entries=tuple(entries),
        distinct_content_count=len(contents),
        total_content_bytes=total_content_bytes,
        manifest_digest="",
    )
    digest = _manifest_digest(manifest)
    return ArtifactBackupManifest(
        snapshot_sha256=manifest.snapshot_sha256,
        snapshot_size_bytes=manifest.snapshot_size_bytes,
        snapshot_schema_version=manifest.snapshot_schema_version,
        entries=manifest.entries,
        distinct_content_count=manifest.distinct_content_count,
        total_content_bytes=manifest.total_content_bytes,
        manifest_digest=digest,
    )


def _read_active_rows(path: Path, limits: ArtifactBackupLimits) -> tuple[tuple[object, ...], ...]:
    """Read committed active reference rows in canonical order, bounded."""
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"{path.as_uri()}?mode=ro",
            uri=True,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.execute("BEGIN")
        cursor = connection.execute(
            f"SELECT {_METADATA_COLUMNS} FROM artifact_metadata"
            " WHERE state = 'active'"
            " ORDER BY owner_id, tenant_id, artifact_id"
            " LIMIT ?",
            (limits.max_references + 1,),
        )
        rows = tuple(tuple(cast("tuple[object, ...]", row)) for row in cursor.fetchall())
        connection.execute("COMMIT")
    except sqlite3.DatabaseError:
        raise ArtifactBackupManifestUnavailableError(
            "the snapshot artifact metadata is not readable"
        ) from None
    finally:
        _close_quietly(connection)
    if len(rows) > limits.max_references:
        raise ArtifactBackupManifestLimitExceededError(
            "the snapshot exceeds the bounded active reference count"
        )
    return rows


def _decode_active_row(row: tuple[object, ...]) -> ArtifactMetadataRecord:
    """Decode one row with the canonical metadata decoder and require active."""
    try:
        record = _decode_row(row)
    except ArtifactMetadataError:
        raise ArtifactBackupManifestIntegrityError(
            "committed artifact metadata does not match its evidence"
        ) from None
    if record.state is not ArtifactMetadataState.ACTIVE:
        raise ArtifactBackupManifestIntegrityError(
            "the snapshot returned a non-active artifact reference"
        )
    return record


def _require_budget(
    entries: list[ArtifactManifestEntry],
    contents: dict[str, int],
    limits: ArtifactBackupLimits,
) -> None:
    for entry in entries:
        if entry.size_bytes > limits.max_read_bytes:
            raise ArtifactBackupManifestLimitExceededError(
                "an artifact exceeds the bounded read limit"
            )
    if sum(contents.values()) > limits.max_aggregate_bytes:
        raise ArtifactBackupManifestLimitExceededError(
            "referenced artifact content exceeds the aggregate byte budget"
        )


def _verify_content(
    contents: dict[str, int], reader: ArtifactByteReader, limits: ArtifactBackupLimits
) -> None:
    """Re-hash every distinct content digest once; discard bytes immediately."""
    for digest in sorted(contents):
        size = contents[digest]
        try:
            data = reader.read_verified(
                digest,
                expected_size=size,
                max_bytes=limits.max_read_bytes,
            )
        except ArtifactByteError:
            raise ArtifactBackupManifestUnavailableError(
                "referenced artifact content is not available"
            ) from None
        if len(data) != size:
            raise ArtifactBackupManifestUnavailableError(
                "referenced artifact content is not available"
            )


def _require_unchanged_snapshot(
    path: Path, expected_sha256: str, before: tuple[int, int, int, int]
) -> None:
    """Fail closed when the snapshot file changed during the scan."""
    if _file_identity(path) != before or _sha256(path) != expected_sha256:
        raise ArtifactBackupManifestIntegrityError(
            "the snapshot changed while the manifest was built"
        )


# ---------------------------------------------------------------------------
# Manifest evidence.
# ---------------------------------------------------------------------------


def _manifest_document(manifest: ArtifactBackupManifest) -> dict[str, JsonValue]:
    return {
        "snapshot": {
            "sha256": manifest.snapshot_sha256,
            "size_bytes": manifest.snapshot_size_bytes,
            "schema_version": manifest.snapshot_schema_version,
        },
        "entries": [
            {
                "owner_id": str(entry.owner_id),
                "tenant_id": str(entry.tenant_id),
                "artifact_id": str(entry.artifact_id),
                "content_ref": entry.content_ref,
                "digest": entry.digest,
                "size_bytes": entry.size_bytes,
                "version": entry.version,
                "registered_at": entry.registered_at.isoformat(),
                "evidence_digest": entry.evidence_digest,
            }
            for entry in manifest.entries
        ],
        "distinct_content_count": manifest.distinct_content_count,
        "total_content_bytes": manifest.total_content_bytes,
    }


def _manifest_digest(manifest: ArtifactBackupManifest) -> str:
    try:
        return canonical_json_digest(
            _manifest_document(manifest),
            schema_version=MANIFEST_SCHEMA_VERSION,
        )
    except CanonicalJSONError:
        raise ArtifactBackupManifestLimitExceededError(
            "the artifact manifest exceeds its canonical size bound"
        ) from None


def _require_manifest_digest(manifest: ArtifactBackupManifest) -> None:
    if _manifest_digest(manifest) != manifest.manifest_digest:
        raise ArtifactBackupManifestIntegrityError(
            "the artifact backup manifest does not match its own digest"
        )


# ---------------------------------------------------------------------------
# Validation helpers.
# ---------------------------------------------------------------------------


def _require_bound(name: str, value: object, ceiling: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= ceiling:
        raise ArtifactBackupManifestInvalidRequestError(
            f"{name} must be a positive integer no greater than {ceiling}"
        )


def _require_reader(value: object) -> ArtifactByteReader:
    if not isinstance(value, ArtifactByteReader):
        raise ArtifactBackupManifestInvalidRequestError("reader must be an open ArtifactByteReader")
    return value


def _require_limits(value: object) -> ArtifactBackupLimits:
    if value is None:
        return ArtifactBackupLimits()
    if not isinstance(value, ArtifactBackupLimits):
        raise ArtifactBackupManifestInvalidRequestError("limits must be ArtifactBackupLimits")
    return value


def _require_manifest(value: object) -> ArtifactBackupManifest:
    if not isinstance(value, ArtifactBackupManifest):
        raise ArtifactBackupManifestInvalidRequestError("manifest must be ArtifactBackupManifest")
    return value


# ---------------------------------------------------------------------------
# Filesystem helpers.
# ---------------------------------------------------------------------------


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    descriptor = hostfs.open(os.fspath(path), os.O_RDONLY)
    try:
        while True:
            chunk = os.read(descriptor, _HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _close_quietly(connection: sqlite3.Connection | None) -> None:
    if connection is None:
        return
    try:
        connection.close()
    except sqlite3.Error:
        pass


__all__ = [
    "ArtifactBackupLimits",
    "ArtifactBackupManifest",
    "ArtifactBackupManifestError",
    "ArtifactBackupManifestIntegrityError",
    "ArtifactBackupManifestInvalidRequestError",
    "ArtifactBackupManifestLimitExceededError",
    "ArtifactBackupManifestReport",
    "ArtifactBackupManifestUnavailableError",
    "ArtifactManifestEntry",
    "DEFAULT_MAX_REFERENCES",
    "MANIFEST_SCHEMA_VERSION",
    "MAX_AGGREGATE_BYTES_CEILING",
    "MAX_REFERENCE_CEILING",
    "MIN_SNAPSHOT_SCHEMA_VERSION",
    "create_artifact_backup_manifest",
    "verify_artifact_backup_manifest",
]
