"""Verified SQLite backup and restore primitives (dream_build.md §12.7, §12.8).

Scope
-----
This module implements the backup/restore half of the approved SQLite
durability requirements:

* a consistent snapshot produced with the standard SQLite backup API, so
  committed WAL content is included without copying a live ``-wal`` sidecar;
* full validation of a snapshot before it is published or made available:
  ``integrity_check``, ``foreign_key_check``, the migration ledger, the
  per-run event sequence and the identity fields recorded in every session,
  message and event row;
* restore onto a fresh, private path through a hidden same-directory staging
  file, with atomic publication only after validation succeeds. A failure
  never exposes a partial destination and never overwrites an existing file;
* a report that explicitly states a restored snapshot still requires effect
  reconciliation.

Trust boundary
--------------
* Paths are host-supplied local file paths. In-memory targets, URI filenames,
  directories, non-regular files and symlinked destinations are refused.
* Destination files are created with owner-only permissions (``0600``) and a
  POSIX destination directory that is world-writable is refused.
* Publication uses a hard link, which fails instead of replacing an existing
  destination; filesystems without hard-link support fail closed rather than
  silently rewriting the target.
* Snapshots are validated while offline in a read-only connection. The
  adapter's live source is read through the backup API only; this module never
  copies ``db-wal``/``db-shm`` files and never opens a source for writing.
* Error messages contain no SQL text, payloads, credentials or absolute host
  paths.

What this module deliberately does not claim
--------------------------------------------
* The adapter calls :func:`backup_database` once, as the mandatory verified
  snapshot before it upgrades an older migration ledger. Backup scheduling,
  rotation, retention, quarantine directories and restore-rehearsal wiring in
  the runtime lifecycle are separate units.
* It does not reconcile external effects, merge post-backup evidence or
  deletion tombstones, or invalidate old leases. A verified restore is still a
  quarantined snapshot that must be reconciled before resumption (§12.8).
* It does not back up artifact bytes or manifests; only the database file.
* Ordinary SQLite files are not encrypted. OS ACLs and disk encryption remain
  host responsibilities.
* Windows has no verification in this repository. Hard-link publication,
  directory fsync and read-only WAL access are capability-dependent and fail
  closed; no Windows parity is claimed.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat as stat_module
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from yantra import hostfs
from yantra.core.events import deserialize_event
from yantra.core.messages import Message
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    BUSY_TIMEOUT_MS,
    SQLiteInitializationError,
    SQLiteStorageError,
    _validated_database_path,  # pyright: ignore[reportPrivateUsage]
    _verify_ledger,  # pyright: ignore[reportPrivateUsage]
    _verify_v6_memory_schema,  # pyright: ignore[reportPrivateUsage]
    _verify_v7_schedule_schema,  # pyright: ignore[reportPrivateUsage]
)
from yantra.storage.sqlite_restore_quarantine import (
    RestoreQuarantineMarker,
    SQLiteQuarantineMarkerError,
    install_quarantine_marker,
    read_quarantine_marker,
)

_STAGING_PREFIX: Final = ".yantra-sqlite-backup-"
_HASH_CHUNK_BYTES: Final = 1024 * 1024
_BACKUP_TIMEOUT_SECONDS: Final = 30

# Tables each migration-ledger version owns. A snapshot may be one version
# behind the running adapter (for example the pre-migration backup required by
# §12.7); it is then upgraded in place when the adapter next opens it.
_V1_TABLES: Final = frozenset({"yantra_schema_migration", "sessions", "runs", "messages", "events"})
_V2_TABLES: Final = _V1_TABLES | {"run_state", "checkpoints", "transition_receipts"}
# Migration 3 binds the frozen effect-journal tables. The set is written out
# here rather than imported from the adapter so a backup keeps validating the
# exact table set each version owned.
_V3_EFFECT_TABLES: Final = frozenset(
    {
        "effect_journal_effect",
        "effect_journal_lease",
        "effect_journal_approval",
        "effect_journal_retry_authority",
        "effect_journal_attempt",
        "effect_journal_outbound_intent",
        "effect_journal_event",
        "effect_journal_settlement",
        "effect_journal_observation",
        "effect_journal_predispatch_evidence",
        "effect_journal_batch_continuation",
    }
)
_V3_TABLES: Final = _V2_TABLES | _V3_EFFECT_TABLES
_V4_TABLES: Final = _V3_TABLES | {"artifact_metadata", "artifact_leases"}
# Migration 5 binds the durable retained-memory tables. As above, the set is
# written out here instead of imported so a backup keeps validating the exact
# table set each version owned.
_V5_TABLES: Final = _V4_TABLES | {
    "memory_record",
    "memory_content",
    "memory_keyword",
    "memory_tombstone",
    "memory_epoch",
}
# Migration 6 adds only a covering keyword index and no new tables, so its
# table set is deliberately the exact v5 set.
_V6_TABLES: Final = _V5_TABLES
# Migration 7 binds the durable schedule definition and occurrence tables.
_V7_TABLES: Final = _V6_TABLES | {"schedule_definition", "schedule_occurrence"}
_TABLES_BY_VERSION: Final[Mapping[int, frozenset[str]]] = {
    1: _V1_TABLES,
    2: _V2_TABLES,
    3: _V3_TABLES,
    4: _V4_TABLES,
    5: _V5_TABLES,
    6: _V6_TABLES,
    7: _V7_TABLES,
}


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SQLiteBackupError(SQLiteStorageError):
    """Base class for backup and restore failures."""

    code = "sqlite_backup_error"


class SQLiteBackupSourceError(SQLiteBackupError):
    """The source database or snapshot is missing, unreadable or unstable."""

    code = "sqlite_backup_source_error"


class SQLiteBackupDestinationError(SQLiteBackupError):
    """The destination exists or cannot be published safely."""

    code = "sqlite_backup_destination_error"


class SQLiteBackupVerificationError(SQLiteBackupError):
    """A snapshot failed integrity, schema, ordering or identity validation."""

    code = "sqlite_backup_verification_error"


# ---------------------------------------------------------------------------
# Public value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SQLiteSnapshotReport:
    """Validated contents of one SQLite snapshot file."""

    path: Path
    schema_version: int
    integrity_check: tuple[str, ...]
    foreign_key_violations: int
    session_count: int
    run_count: int
    message_count: int
    event_count: int
    size_bytes: int
    sha256: str
    quarantine: RestoreQuarantineMarker | None = None

    @property
    def ok(self) -> bool:
        """Whether SQLite reported a healthy database and no orphan rows."""
        return self.integrity_check == ("ok",) and self.foreign_key_violations == 0

    @property
    def quarantined(self) -> bool:
        """Whether this snapshot carries a durable restore-quarantine marker."""
        return self.quarantine is not None


@dataclass(frozen=True, slots=True)
class SQLiteBackupReport:
    """Result of producing and verifying a snapshot."""

    source: Path
    destination: Path
    snapshot: SQLiteSnapshotReport
    created_at: datetime


@dataclass(frozen=True, slots=True)
class SQLiteRestoreReport:
    """Result of restoring and verifying a snapshot.

    The destination is a quarantined copy: validation proves the database file
    is internally consistent, not that external effects and post-backup
    evidence have been reconciled.
    """

    backup: Path
    destination: Path
    snapshot: SQLiteSnapshotReport
    restored_at: datetime

    @property
    def requires_effect_reconciliation(self) -> bool:
        """Always true: a restored snapshot is never treated as reconciled."""
        return True


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------


def _resolved_existing_file(path: Path) -> Path:
    """Validate an existing regular database/snapshot file and resolve links."""
    try:
        validated = Path(_validated_database_path(path))
    except SQLiteInitializationError as exc:
        raise SQLiteBackupSourceError("backup source must be a local database file") from exc
    if not validated.exists():
        raise SQLiteBackupSourceError("backup source does not exist")
    if os.path.islink(validated):
        validated = validated.resolve(strict=True)
    info = validated.stat()
    if not stat_module.S_ISREG(info.st_mode):
        raise SQLiteBackupSourceError("backup source must be a regular file")
    return validated


def _fresh_destination(path: Path) -> Path:
    """Validate a destination that must not yet exist."""
    _require_fresh_family(path)
    try:
        validated = Path(_validated_database_path(path))
    except SQLiteInitializationError as exc:
        raise SQLiteBackupDestinationError("backup destination is not a local file path") from exc
    parent = validated.parent
    if os.path.islink(parent):
        raise SQLiteBackupDestinationError("backup destination directory is a symlink")
    parent_info = hostfs.stat(parent)
    if not stat_module.S_ISDIR(parent_info.st_mode):
        raise SQLiteBackupDestinationError("backup destination directory is not a directory")
    if stat_module.S_IMODE(parent_info.st_mode) & 0o022:
        raise SQLiteBackupDestinationError(
            "backup destination directory is group- or world-writable"
        )
    return validated


def _create_staging_file(destination: Path) -> Path:
    """Create a private, uniquely named staging file beside the destination."""
    descriptor, name = tempfile.mkstemp(prefix=_STAGING_PREFIX, dir=destination.parent)
    os.close(descriptor)
    hostfs.make_private(name, directory=False)
    return Path(name)


def _sidecar_paths(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))


def _require_fresh_family(path: Path) -> None:
    if os.path.lexists(path):
        raise SQLiteBackupDestinationError("backup destination already exists")
    if any(os.path.lexists(sidecar) for sidecar in _sidecar_paths(path)):
        raise SQLiteBackupDestinationError("backup destination has existing SQLite sidecars")


def _discard(path: Path) -> None:
    """Remove a staging file and any sidecars this module may have created."""
    for candidate in (path, *_sidecar_paths(path)):
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue


def _fsync_file(path: Path) -> None:
    descriptor = hostfs.open(os.fspath(path), os.O_RDONLY)
    try:
        hostfs.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_directory(directory: Path) -> None:
    """Persist the directory entry; unsupported hosts fail closed."""
    try:
        descriptor = hostfs.open(os.fspath(directory), os.O_RDONLY | hostfs.O_DIRECTORY)
    except OSError as exc:
        raise SQLiteBackupError("backup directory cannot be opened for sync") from exc
    try:
        hostfs.fsync(descriptor)
    except OSError as exc:
        raise SQLiteBackupError("backup directory cannot be synced") from exc
    finally:
        os.close(descriptor)


def _publish(staging: Path, destination: Path) -> None:
    """Atomically expose a validated staging file without replacing anything."""
    _require_fresh_family(destination)
    try:
        hostfs.link(staging, destination)
    except FileExistsError as exc:
        raise SQLiteBackupDestinationError("backup destination already exists") from exc
    except OSError as exc:
        raise SQLiteBackupDestinationError(
            "filesystem does not support atomic publication without replacement"
        ) from exc
    try:
        staging.unlink()
    except FileNotFoundError:
        pass
    try:
        _fsync_directory(destination.parent)
    except SQLiteBackupError:
        # The entry is not durable: withdraw it rather than report a published
        # destination the caller cannot rely on after a crash.
        try:
            destination.unlink()
        except FileNotFoundError:
            pass
        raise


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Snapshot inspection
# ---------------------------------------------------------------------------


def _connect_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(
        f"{path.as_uri()}?mode=ro",
        uri=True,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )


def _close_quietly(connection: sqlite3.Connection | None) -> None:
    if connection is None:
        return
    try:
        connection.close()
    except sqlite3.Error:
        pass


def _table_names(connection: sqlite3.Connection) -> frozenset[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return frozenset(str(row[0]) for row in rows)


def _scalar(connection: sqlite3.Connection, statement: str) -> int:
    row = connection.execute(statement).fetchone()
    if row is None:
        return 0
    return int(row[0])


def _validate_ledger(connection: sqlite3.Connection) -> int:
    """Return the snapshot's ledger version after verifying its tables."""
    try:
        versions = _verify_ledger(connection)
    except (SQLiteInitializationError, sqlite3.DatabaseError) as exc:
        raise SQLiteBackupVerificationError("snapshot migration ledger is not valid") from exc
    version = versions[-1]
    expected_tables = _TABLES_BY_VERSION.get(version)
    if expected_tables is None:
        raise SQLiteBackupVerificationError("snapshot schema version is not supported")
    tables = _table_names(connection)
    if expected_tables - tables:
        raise SQLiteBackupVerificationError("snapshot schema is missing required tables")
    later_tables: set[str] = set()
    for later_version, later_set in _TABLES_BY_VERSION.items():
        if later_version > version:
            # Only the tables a later version adds matter: a v2 snapshot must
            # not already carry v3's effect tables, but it is expected to carry
            # v2's own transition tables.
            later_tables |= later_set - expected_tables
    if tables & later_tables:
        raise SQLiteBackupVerificationError("snapshot ledger does not match its schema")
    if version >= 6:
        try:
            _verify_v6_memory_schema(connection)
        except SQLiteInitializationError as exc:
            raise SQLiteBackupVerificationError(
                "snapshot memory schema or keyword index is invalid"
            ) from exc
    if version >= 7:
        try:
            _verify_v7_schedule_schema(connection)
        except SQLiteInitializationError as exc:
            raise SQLiteBackupVerificationError(
                "snapshot schedule schema or earliest-due index is invalid"
            ) from exc
    return version


def _validate_event_order(connection: sqlite3.Connection) -> None:
    message_groups = connection.execute(
        "SELECT session_id FROM messages "
        "GROUP BY session_id HAVING MIN(ordinal) != 1 OR MAX(ordinal) != COUNT(*)"
    ).fetchall()
    if message_groups:
        raise SQLiteBackupVerificationError("snapshot message order is not contiguous")
    event_groups = connection.execute(
        "SELECT run_id FROM events "
        "GROUP BY run_id HAVING MIN(sequence) != 1 OR MAX(sequence) != COUNT(*)"
    ).fetchall()
    if event_groups:
        raise SQLiteBackupVerificationError("snapshot event sequence is not contiguous")
    regressions = _scalar(
        connection,
        "SELECT COUNT(*) FROM ("
        "SELECT ordinal, LAG(ordinal) OVER (PARTITION BY run_id ORDER BY sequence) AS previous "
        "FROM events"
        ") WHERE previous IS NOT NULL AND ordinal <= previous",
    )
    if regressions:
        raise SQLiteBackupVerificationError("snapshot event order is not monotonic")


def _validate_identity(connection: sqlite3.Connection) -> None:
    """Decode every stored payload and require it to match its identity columns."""
    for row in connection.execute(
        "SELECT session_id, created_at, payload_json FROM sessions"
    ).fetchall():
        stored_id = str(row[0])
        try:
            session = SessionRecord.model_validate_json(str(row[2]))
            created_at = datetime.fromisoformat(str(row[1]))
        except ValueError as exc:
            raise SQLiteBackupVerificationError("snapshot session payload is invalid") from exc
        if str(session.session_id) != stored_id or session.created_at != created_at:
            raise SQLiteBackupVerificationError("snapshot session identity is inconsistent")
    for row in connection.execute("SELECT message_id, payload_json FROM messages").fetchall():
        try:
            message = Message.from_json(str(row[1]))
        except ValueError as exc:
            raise SQLiteBackupVerificationError("snapshot message payload is invalid") from exc
        if str(message.message_id) != str(row[0]):
            raise SQLiteBackupVerificationError("snapshot message identity is inconsistent")
    for row in connection.execute(
        "SELECT event_id, session_id, run_id, sequence, payload_json FROM events"
    ).fetchall():
        try:
            event = deserialize_event(str(row[4]))
        except ValueError as exc:
            raise SQLiteBackupVerificationError("snapshot event payload is invalid") from exc
        recorded = (str(event.event_id), str(event.session_id), str(event.run_id), event.sequence)
        if recorded != (str(row[0]), str(row[1]), str(row[2]), int(row[3])):
            raise SQLiteBackupVerificationError("snapshot event identity is inconsistent")


def _validate_snapshot(path: Path, expected_schema_version: int | None) -> SQLiteSnapshotReport:
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        integrity = tuple(
            str(row[0]) for row in connection.execute("PRAGMA integrity_check").fetchall()
        )
        if integrity != ("ok",):
            raise SQLiteBackupVerificationError("snapshot failed the SQLite integrity check")
        violations = len(connection.execute("PRAGMA foreign_key_check").fetchall())
        if violations:
            raise SQLiteBackupVerificationError("snapshot has foreign-key violations")
        version = _validate_ledger(connection)
        if expected_schema_version is not None and version != expected_schema_version:
            raise SQLiteBackupVerificationError("snapshot schema version does not match")
        _validate_event_order(connection)
        _validate_identity(connection)
        try:
            quarantine = read_quarantine_marker(connection)
        except SQLiteQuarantineMarkerError as exc:
            raise SQLiteBackupVerificationError(
                "snapshot restore quarantine marker is not valid"
            ) from exc
        counts = (
            _scalar(connection, "SELECT COUNT(*) FROM sessions"),
            _scalar(connection, "SELECT COUNT(*) FROM runs"),
            _scalar(connection, "SELECT COUNT(*) FROM messages"),
            _scalar(connection, "SELECT COUNT(*) FROM events"),
        )
    except sqlite3.DatabaseError as exc:
        raise SQLiteBackupVerificationError("snapshot is not a readable SQLite database") from exc
    finally:
        _close_quietly(connection)
    return SQLiteSnapshotReport(
        path=path,
        schema_version=version,
        integrity_check=integrity,
        foreign_key_violations=violations,
        session_count=counts[0],
        run_count=counts[1],
        message_count=counts[2],
        event_count=counts[3],
        size_bytes=path.stat().st_size,
        sha256=_sha256(path),
        quarantine=quarantine,
    )


def verify_snapshot(
    path: str | os.PathLike[str],
    *,
    expected_schema_version: int | None = None,
) -> SQLiteSnapshotReport:
    """Validate a snapshot file offline and return its verified contents.

    Raises ``SQLiteBackupVerificationError`` when SQLite reports corruption or
    foreign-key violations, when the migration ledger is missing, unknown or
    inconsistent with the tables present, when per-run event sequences or
    per-session message ordinals are not contiguous and monotonic, or when a
    stored payload does not match its identity columns. A snapshot taken one
    ledger version behind the running adapter is accepted; a snapshot newer
    than this adapter is not.
    """
    snapshot_path = _resolved_existing_file(Path(path))
    return _validate_snapshot(snapshot_path, expected_schema_version)


# ---------------------------------------------------------------------------
# Backup and restore
# ---------------------------------------------------------------------------


def _copy_database(source: sqlite3.Connection, destination: sqlite3.Connection) -> None:
    """Copy every committed page, including committed WAL content."""
    deadline = time.monotonic() + _BACKUP_TIMEOUT_SECONDS

    def check_deadline(status: int, _remaining: int, _total: int) -> None:
        if status != sqlite3.SQLITE_DONE and time.monotonic() >= deadline:
            raise SQLiteBackupError("SQLite backup exceeded the copy deadline")

    source.backup(destination, pages=128, progress=check_deadline, sleep=0.05)


def _make_self_contained(destination: sqlite3.Connection) -> None:
    """Downgrade the copied header to a rollback journal and checkpoint it.

    A snapshot must be one self-contained file: leaving the copied header in
    WAL mode would make the artifact depend on sidecar files during later
    validation or restore.
    """
    try:
        row = destination.execute("PRAGMA journal_mode = DELETE").fetchone()
    except sqlite3.DatabaseError as exc:
        raise SQLiteBackupVerificationError("snapshot could not be made self-contained") from exc
    if row is None or str(row[0]).lower() != "delete":
        raise SQLiteBackupVerificationError("snapshot could not be made self-contained")


def _file_identity(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino


def _copy_into_staging(source: Path, staging: Path) -> None:
    """Copy a database into a private staging file through the backup API."""
    source_connection: sqlite3.Connection | None = None
    destination_connection: sqlite3.Connection | None = None
    try:
        try:
            source_connection = _connect_read_only(source)
        except sqlite3.Error as exc:
            raise SQLiteBackupSourceError("sqlite could not open the source database") from exc
        try:
            destination_connection = sqlite3.connect(
                os.fspath(staging),
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise SQLiteBackupDestinationError(
                "snapshot staging file could not be created"
            ) from exc
        try:
            _copy_database(source_connection, destination_connection)
            _make_self_contained(destination_connection)
        except sqlite3.Error as exc:
            raise SQLiteBackupError("sqlite backup copy failed") from exc
    finally:
        _close_quietly(destination_connection)
        _close_quietly(source_connection)
    for sidecar in _sidecar_paths(staging):
        if sidecar.exists():
            raise SQLiteBackupVerificationError("snapshot left a journal sidecar behind")


def _install_quarantine(
    staging: Path,
    *,
    provenance_sha256: str,
    source_schema_version: int,
) -> RestoreQuarantineMarker:
    """Write the durable quarantine marker into a validated staging copy.

    The staging file is self-contained and offline. The marker is installed
    after the trusted backup has been validated and compared, and before the
    destination is published, so a published restore is always marked.
    """
    connection: sqlite3.Connection | None = None
    try:
        try:
            connection = sqlite3.connect(
                os.fspath(staging),
                timeout=BUSY_TIMEOUT_MS / 1000,
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise SQLiteBackupVerificationError(
                "quarantine marker could not be written to the staged copy"
            ) from exc
        try:
            marker = install_quarantine_marker(
                connection,
                provenance_sha256=provenance_sha256,
                source_schema_version=source_schema_version,
            )
        except (sqlite3.Error, SQLiteQuarantineMarkerError) as exc:
            raise SQLiteBackupVerificationError(
                "quarantine marker could not be committed to the staged copy"
            ) from exc
    finally:
        _close_quietly(connection)
    for sidecar in _sidecar_paths(staging):
        if sidecar.exists():
            raise SQLiteBackupVerificationError("quarantine marker left a journal sidecar behind")
    return marker


def _produce_snapshot(source: Path, staging: Path) -> None:
    before = _file_identity(source)
    _copy_into_staging(source, staging)
    if _file_identity(source) != before:
        raise SQLiteBackupSourceError("source database changed identity during backup")


def _snapshot_at(snapshot: SQLiteSnapshotReport, path: Path) -> SQLiteSnapshotReport:
    """Re-point a verified snapshot report at its published location."""
    return replace(snapshot, path=path)


def backup_database(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    expected_schema_version: int | None = None,
) -> SQLiteBackupReport:
    """Write a verified, self-contained snapshot of ``source`` to a fresh path.

    The source may be open by the storage adapter: the standard SQLite backup
    API reads a consistent snapshot, so committed WAL frames are included
    without copying ``-wal``/``-shm`` files. The destination must not exist;
    rotation must choose a new name rather than overwrite a backup.

    Blocking: call through ``asyncio.to_thread`` from the event loop.
    """
    source_path = _resolved_existing_file(Path(source))
    destination_path = _fresh_destination(Path(destination))
    staging = _create_staging_file(destination_path)
    published = False
    try:
        _produce_snapshot(source_path, staging)
        _fsync_file(staging)
        snapshot = _validate_snapshot(staging, expected_schema_version)
        _publish(staging, destination_path)
        published = True
    finally:
        if not published:
            _discard(staging)
    return SQLiteBackupReport(
        source=source_path,
        destination=destination_path,
        snapshot=_snapshot_at(snapshot, destination_path),
        created_at=datetime.now(UTC),
    )


def restore_database(
    backup: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    expected_schema_version: int | None = None,
) -> SQLiteRestoreReport:
    """Restore a verified snapshot onto a fresh, private path.

    The backup is validated first, copied through the SQLite backup API into a
    hidden same-directory staging file, validated again, fsynced and only then
    published atomically. Any failure leaves the destination absent and no
    partial file behind. The returned report always states that effect
    reconciliation is still required before the store is used.
    """
    backup_path = _resolved_existing_file(Path(backup))
    destination_path = _fresh_destination(Path(destination))
    if any(os.path.lexists(sidecar) for sidecar in _sidecar_paths(backup_path)):
        raise SQLiteBackupVerificationError("restore requires a self-contained snapshot")
    source_report = _validate_snapshot(backup_path, expected_schema_version)
    staging = _create_staging_file(destination_path)
    published = False
    try:
        _produce_snapshot(backup_path, staging)
        if _sha256(backup_path) != source_report.sha256 or any(
            os.path.lexists(sidecar) for sidecar in _sidecar_paths(backup_path)
        ):
            raise SQLiteBackupVerificationError("snapshot changed during restore")
        _fsync_file(staging)
        snapshot = _validate_snapshot(staging, expected_schema_version)
        if (
            snapshot.schema_version,
            snapshot.session_count,
            snapshot.run_count,
            snapshot.message_count,
            snapshot.event_count,
        ) != (
            source_report.schema_version,
            source_report.session_count,
            source_report.run_count,
            source_report.message_count,
            source_report.event_count,
        ):
            raise SQLiteBackupVerificationError("restored snapshot differs from the backup")
        # The trusted copy is compared; now persist quarantine inside the
        # staged database so the published file refuses ordinary opens until an
        # authorized reconciliation exists.
        # A backup taken from an already quarantined restore keeps its original
        # marker; restoring it again must not replace that evidence.
        if source_report.quarantine is None:
            _install_quarantine(
                staging,
                provenance_sha256=source_report.sha256,
                source_schema_version=source_report.schema_version,
            )
            _fsync_file(staging)
        final = _validate_snapshot(staging, expected_schema_version)
        if final.quarantine is None:
            raise SQLiteBackupVerificationError("restored snapshot was not quarantined")
        if (
            final.session_count,
            final.run_count,
            final.message_count,
            final.event_count,
        ) != (
            source_report.session_count,
            source_report.run_count,
            source_report.message_count,
            source_report.event_count,
        ):
            raise SQLiteBackupVerificationError("restored snapshot differs from the backup")
        _publish(staging, destination_path)
        published = True
    finally:
        if not published:
            _discard(staging)
    return SQLiteRestoreReport(
        backup=backup_path,
        destination=destination_path,
        snapshot=_snapshot_at(final, destination_path),
        restored_at=datetime.now(UTC),
    )


__all__ = [
    "SQLiteBackupDestinationError",
    "SQLiteBackupError",
    "SQLiteBackupReport",
    "SQLiteBackupSourceError",
    "SQLiteBackupVerificationError",
    "SQLiteRestoreReport",
    "SQLiteSnapshotReport",
    "backup_database",
    "restore_database",
    "verify_snapshot",
]
