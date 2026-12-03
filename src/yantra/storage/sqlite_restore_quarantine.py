"""Durable restore-quarantine marker for SQLite snapshots (§12.8, §13.1).

A verified restore is not a reconciled store. This module persists that fact
inside the restored SQLite database itself, so any later open of the same file
can refuse to start writers, run migrations or admit reserve capacity before it
has reconciled external effects and post-backup evidence.

Design
------
* The marker is one row in ``yantra_restore_quarantine``. It records only a
  format version, the SHA-256 digest of the trusted backup the copy was restored
  from, the ledger version of that backup, and an integrity digest over those
  fields. It never records host paths, payloads, credentials or effect data.
* The table is deliberately outside the versioned migration ledger. The locked
  migration bodies and checksums are unchanged and a marked file still verifies
  against its original ledger version.
* Reading is strict: the table must exist with exactly the expected columns and
  one exact row. A missing column, an extra row, an unknown format or a
  digest/field mismatch fails closed rather than being treated as unmarked.
* There is no unquarantine switch here. Authorized merge, invalidation and
  reconciliation are separate units; until then the marker must survive.

Limits
------
* The marker lives in the database file. An actor who can rewrite the file can
  also remove the marker; this marker proves provenance and quarantine state to
  cooperative readers, not tamper-proof authenticity against a hostile writer.
* Inspection opens the file read-only through SQLite's URI mode and creates or
  modifies nothing.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final

QUARANTINE_TABLE: Final = "yantra_restore_quarantine"
_MARKER_FORMAT_VERSION: Final = 1
_MARKER_COLUMNS: Final[tuple[str, ...]] = (
    "marker_id",
    "format_version",
    "provenance_sha256",
    "source_schema_version",
    "marker_digest",
)
_MARKER_TYPES: Final[tuple[str, ...]] = ("INTEGER", "INTEGER", "TEXT", "INTEGER", "TEXT")
_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}\Z")
_MARKER_DOMAIN: Final = b"yantra-restore-quarantine"
_BUSY_TIMEOUT_MS: Final = 2000

_CREATE_TABLE_SQL: Final = (
    "CREATE TABLE yantra_restore_quarantine ("
    "marker_id INTEGER NOT NULL PRIMARY KEY CHECK (marker_id = 1), "
    "format_version INTEGER NOT NULL, "
    "provenance_sha256 TEXT NOT NULL, "
    "source_schema_version INTEGER NOT NULL CHECK (source_schema_version >= 1), "
    "marker_digest TEXT NOT NULL"
    ")"
)


class SQLiteQuarantineMarkerError(Exception):
    """A quarantine marker is present but does not have its expected structure."""

    code = "sqlite_quarantine_marker_error"


@dataclass(frozen=True, slots=True)
class RestoreQuarantineMarker:
    """Durable proof that a restored database is still quarantined."""

    format_version: int
    provenance_sha256: str
    source_schema_version: int
    marker_digest: str


def _marker_digest(format_version: int, provenance_sha256: str, source_schema_version: int) -> str:
    material = (
        _MARKER_DOMAIN
        + b"\x00"
        + str(format_version).encode("ascii")
        + b"\x00"
        + provenance_sha256.encode("ascii")
        + b"\x00"
        + str(source_schema_version).encode("ascii")
    )
    return hashlib.sha256(material).hexdigest()


def _require_provenance(provenance_sha256: str) -> None:
    if _DIGEST_PATTERN.fullmatch(provenance_sha256) is None:
        raise SQLiteQuarantineMarkerError("quarantine provenance digest is not a SHA-256 hex")


def _table_present(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (QUARANTINE_TABLE,),
    ).fetchone()
    return row is not None


def _validate_structure(connection: sqlite3.Connection) -> None:
    info = connection.execute(f"PRAGMA table_info({QUARANTINE_TABLE})").fetchall()
    names = tuple(str(row[1]).lower() for row in info)
    types = tuple(str(row[2]).upper() for row in info)
    if names != _MARKER_COLUMNS or types != _MARKER_TYPES:
        raise SQLiteQuarantineMarkerError("quarantine marker table structure is not recognized")


def read_quarantine_marker(
    connection: sqlite3.Connection,
) -> RestoreQuarantineMarker | None:
    """Return the validated marker, or ``None`` when the table is absent.

    A present table is validated in full and any deviation raises
    :class:`SQLiteQuarantineMarkerError`; it is never silently treated as an
    unmarked database.
    """
    if not _table_present(connection):
        return None
    _validate_structure(connection)
    rows = connection.execute(
        "SELECT marker_id, format_version, provenance_sha256, source_schema_version, marker_digest "
        f"FROM {QUARANTINE_TABLE}"
    ).fetchall()
    if len(rows) != 1:
        raise SQLiteQuarantineMarkerError("quarantine marker must contain exactly one row")
    marker_id, format_version, provenance_sha256, source_schema_version, marker_digest = rows[0]
    if int(marker_id) != 1:
        raise SQLiteQuarantineMarkerError("quarantine marker identity is not recognized")
    if int(format_version) != _MARKER_FORMAT_VERSION:
        raise SQLiteQuarantineMarkerError("quarantine marker format version is not supported")
    provenance = str(provenance_sha256)
    _require_provenance(provenance)
    schema_version = int(source_schema_version)
    if schema_version < 1:
        raise SQLiteQuarantineMarkerError("quarantine marker source schema version is invalid")
    expected = _marker_digest(_MARKER_FORMAT_VERSION, provenance, schema_version)
    if str(marker_digest) != expected:
        raise SQLiteQuarantineMarkerError("quarantine marker integrity digest does not match")
    return RestoreQuarantineMarker(
        format_version=_MARKER_FORMAT_VERSION,
        provenance_sha256=provenance,
        source_schema_version=schema_version,
        marker_digest=expected,
    )


def install_quarantine_marker(
    connection: sqlite3.Connection,
    *,
    provenance_sha256: str,
    source_schema_version: int,
) -> RestoreQuarantineMarker:
    """Install the durable marker inside an otherwise fresh restored copy.

    The caller owns the destination connection. This function refuses to
    overwrite an existing marker table so a restore cannot silently replace one
    quarantine state with another.
    """
    provenance = provenance_sha256.lower()
    _require_provenance(provenance)
    if source_schema_version < 1:
        raise SQLiteQuarantineMarkerError("quarantine source schema version is invalid")
    if _table_present(connection):
        raise SQLiteQuarantineMarkerError("quarantine marker table already exists")
    digest = _marker_digest(_MARKER_FORMAT_VERSION, provenance, source_schema_version)
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(_CREATE_TABLE_SQL)
        connection.execute(
            "INSERT INTO yantra_restore_quarantine "
            "(marker_id, format_version, provenance_sha256, source_schema_version, marker_digest) "
            "VALUES (1, ?, ?, ?, ?)",
            (_MARKER_FORMAT_VERSION, provenance, source_schema_version, digest),
        )
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    else:
        connection.execute("COMMIT")
    return RestoreQuarantineMarker(
        format_version=_MARKER_FORMAT_VERSION,
        provenance_sha256=provenance,
        source_schema_version=source_schema_version,
        marker_digest=digest,
    )


def _read_marker_at(uri: str) -> RestoreQuarantineMarker | None:
    connection = sqlite3.connect(
        uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
    )
    try:
        return read_quarantine_marker(connection)
    finally:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def inspect_quarantine_path(path: str) -> RestoreQuarantineMarker | None:
    """Read a marker from a file without writing, or ``None`` when absent.

    A file that is not a SQLite database returns ``None`` so the ordinary
    startup path keeps ownership of that failure. If a read-only open cannot
    proceed (for example a pending journal), the main database file is read as
    immutable, where a marker installed before publication is always present.
    A marker that is malformed, or a file that cannot be inspected either way,
    raises :class:`SQLiteQuarantineMarkerError`; neither is treated as unmarked.
    """
    # ``as_uri`` percent-encodes characters such as ``#``, ``?`` and ``%``.
    uri = Path(path).absolute().as_uri()
    try:
        try:
            return _read_marker_at(f"{uri}?mode=ro")
        except sqlite3.OperationalError:
            return _read_marker_at(f"{uri}?mode=ro&immutable=1")
    except sqlite3.OperationalError as exc:
        raise SQLiteQuarantineMarkerError("quarantine state could not be inspected") from exc
    except sqlite3.DatabaseError:
        return None


__all__ = [
    "QUARANTINE_TABLE",
    "RestoreQuarantineMarker",
    "SQLiteQuarantineMarkerError",
    "install_quarantine_marker",
    "inspect_quarantine_path",
    "read_quarantine_marker",
]
