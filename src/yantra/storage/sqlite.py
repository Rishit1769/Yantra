"""Durable async SQLite storage with a single bounded writer and short reads.

Scope
-----
This module implements the F08 SQLite persistence foundation from the approved
specification (dream_build.md §12.1, §12.2, §12.4, §12.7.1, §12.8 and §13.1)
for sessions, messages, execution events and atomic run-state transitions:

* one dedicated writer thread that owns the only write connection;
* two bounded FIFO writer lanes: ``writer_capacity`` ordinary commands plus a
  reserved ``DEFAULT_CRITICAL_WRITER_CAPACITY`` settlement lane served fairly,
  so ordinary work cannot consume settlement capacity and settlement bursts
  cannot starve ordinary work;
* bounded in-flight write commands with backpressure applied to the caller
  instead of an unbounded queue;
* a small bounded pool of read-only connections with short read transactions;
* foreign-key enforcement, WAL (or an explicit tested rollback-journal
  fallback), ``synchronous=FULL`` and a busy timeout verified on every
  connection;
* a versioned, checksummed migration ledger revalidated on every open; new
  versions are additive and never rewrite an applied version's statements;
* a verified pre-migration snapshot: an existing database whose ledger is older
  than this adapter is snapshotted through the SQLite backup API and fully
  validated while the exclusive migration writer holds its lock, so no upgrade
  can run without a readable copy of the committed pre-migration state;
* owner/tenant scoping where a foreign record is indistinguishable from an
  absent one;
* bounded write-ahead-log maintenance on the writer itself: the page
  autocheckpoint interval is set and verified on the connection that commits, a
  non-blocking PASSIVE checkpoint runs at the configured size threshold, and
  ordinary writes are rejected with a typed :class:`SQLiteWalPressureError`
  while the log stays pinned above the soft limit, so a slow reader cannot grow
  the log without bound while critical settlement keeps committing;
* ``transition`` on the shared
  :class:`~yantra.storage.transitions.PersistenceTransitionPort`: one writer
  transaction compares the expected run-state version, appends the next
  ordered event, stores the optional safe checkpoint and an exact replay
  receipt, so two requests from the same version can never both commit;
* optional emergency disk admission: when the host supplies a verified
  same-volume reserve (:class:`SQLiteReserveConfig`), the single writer charges
  bounded predicted growth against free space before each write, rejects
  ordinary writes under pressure, and admits a bounded critical settlement only
  after measuring that it fits — releasing the reserve at most once when that
  is the only way to commit, then refusing ordinary writes until the reserve has
  been recreated and verified;
* optional artifact publication, metadata and read leases through
  :mod:`yantra.storage.sqlite_artifacts`: migration 4 binds the frozen
  ``artifact_metadata`` and ``artifact_leases`` tables, and the bound
  :class:`~yantra.storage.sqlite_artifacts.SQLiteArtifactStore` stages and
  flushes bytes before one ordinary writer command commits the scoped metadata
  row;
* durable retained-memory schema through
  :mod:`yantra.storage.sqlite_memory_schema`: migration 5 binds the frozen
  ``memory_record``, ``memory_content``, bounded ``memory_keyword`` index,
  ``memory_tombstone`` evidence and ``memory_epoch`` tables, and additive
  migration 6 adds the covering ``(owner_id, tenant_id, token, memory_id)``
  keyword term-lookup index. This slice is schema only; no memory serving,
  ranking, tombstone enforcement or restore release is wired here.

Two versions are tracked separately: :data:`SCHEMA_VERSION` is the on-disk
migration-ledger version reported by :attr:`SQLiteGuarantees.schema_version`,
while ``PersistenceCapabilities.schema_version`` reports the shared
persistence protocol version this adapter speaks.

What this module deliberately does not claim
--------------------------------------------
* The local host selects this adapter by default. Engine state persistence is
  composed separately.
* It implements the durable effect-journal transactions only through
  :mod:`yantra.storage.sqlite_effects` (typed A/B/C, pre-dispatch proof and
  trusted approval/lease provisioning). External-effect dispatch, provider
  reconciliation, detailed crash recovery, retry-authority provisioning, FTS5
  search, retention and artifact storage stay outside this module. The reserved
  writer lane is reached only by the private ``_run_settlement`` seam and the
  journal's settlement/pre-dispatch operations. The optional emergency reserve
  gates admission and settlement by measured space, and without a configured,
  verified reserve the journal cannot declare or admit new consequential work.
* Artifact bytes are staged by :mod:`yantra.storage.artifact_bytes`; that store
  is opened only when the host binds an ``artifact_root`` and a trusted
  ``artifact_clock`` at ``open``. Without them the ordinary data surface still
  works and every artifact publication or lease/tombstone transition fails
  closed. Orphan sweeping, physical purge, retention and artifact backup
  manifests stay outside this module.
* It cannot encrypt the database file; OS ACLs and disk encryption remain host
  responsibilities.
* It takes one verified snapshot before an upgrade but does not schedule or
  rotate backups or wire restore; those remain separate units.
* Cross-platform behavior is capability-checked per connection. Windows has no
  verification in this repository yet, so no Windows durability claim is made
  beyond the checks the code actually performs.

All SQLite calls run on dedicated threads. The asyncio loop only schedules
commands and resolves futures, so no blocking database call runs on it.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import queue
import secrets
import sqlite3
import threading
from collections import deque
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, StorageConflictError, StorageError
from yantra.core.events import ExecutionEvent, deserialize_event, serialize_event
from yantra.core.identity import Principal
from yantra.core.messages import Message
from yantra.core.states import RunState
from yantra.storage.artifact_bytes import ArtifactByteStager
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DiskPressure,
    DiskReserve,
    DiskReserveError,
    DiskReservePolicy,
    ReserveState,
    SpaceProbe,
)
from yantra.storage.effect_sql import (
    RecoveryEffectScope,
    RecoveryJournalSnapshot,
    read_effect_recovery_evidence,
)
from yantra.storage.sqlite_artifacts import (
    MIGRATION_4_STATEMENTS,
    ArtifactClockSource,
    SQLiteArtifactStore,
)
from yantra.storage.sqlite_effect_schema import MIGRATION_3_STATEMENTS
from yantra.storage.sqlite_effects import EffectAuthoritySource, SQLiteEffectJournal
from yantra.storage.sqlite_memory import (
    MemoryClockSource,
    MemoryHydrationAuthoritySource,
    MemoryInvalidationAuthoritySource,
    MemoryPayloadAuthority,
    MemoryQueryAuthoritySource,
    MemoryWriteAuthoritySource,
    SQLiteMemoryCandidateReader,
    SQLiteMemoryHydrator,
    SQLiteMemoryStore,
)
from yantra.storage.sqlite_memory_schema import (
    MEMORY_KEYWORD_TERM_LOOKUP_COLUMNS,
    MEMORY_KEYWORD_TERM_LOOKUP_INDEX,
    MEMORY_TABLE_COLUMNS,
    MEMORY_TABLES,
    MIGRATION_5_STATEMENTS,
    MIGRATION_6_STATEMENTS,
)
from yantra.storage.sqlite_memory_serving import SQLiteMemoryServing
from yantra.storage.sqlite_schedule import SQLiteScheduleStore
from yantra.storage.sqlite_schedule_schema import (
    MIGRATION_7_STATEMENTS,
    SCHEDULE_DEFINITION_NEXT_DUE_COLUMNS,
    SCHEDULE_DEFINITION_NEXT_DUE_INDEX,
    SCHEDULE_TABLE_COLUMNS,
    SCHEDULE_TABLES,
)
from yantra.storage.transitions import (
    SUPPORTED_BACKEND_SCHEMA_VERSION,
    PersistenceCapabilities,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
    resolve_idempotent_replay,
)

if TYPE_CHECKING:
    from yantra.storage.sqlite_history import HistoryWindow

# Version of the additive migration ledger stored in the database file. It is
# independent of the shared persistence protocol version reported by
# PersistenceCapabilities.schema_version.
SCHEMA_VERSION: Final = 7
DEFAULT_WRITER_CAPACITY: Final = 128
# Reserved settlement capacity (dream_build.md §12.8, "prototype 128 ordinary,
# 32 settlement slots"). Only the internal settlement seam may use this lane;
# no public write path can mark itself critical.
DEFAULT_CRITICAL_WRITER_CAPACITY: Final = 32
# When a critical command is waiting, at most this many ordinary commands run
# before the next critical command, so neither bounded lane can starve the
# other. Queue priority is not disk capacity and reserves no space.
ORDINARY_BURST_BEFORE_CRITICAL: Final = 16
DEFAULT_READER_POOL_SIZE: Final = 4
MAX_READER_POOL_SIZE: Final = 4
BUSY_TIMEOUT_MS: Final = 2000
_WAL_AUTOCHECKPOINT_PAGES: Final = 1000
# §12.8 candidate: run a bounded passive checkpoint once the write-ahead log
# carries this much outstanding work, and pause ordinary write admission while
# the log stays pinned above the soft limit. Frames already copied into the
# database do not count towards either threshold, so a previously checkpointed
# but still preallocated WAL never blocks progress.
DEFAULT_WAL_CHECKPOINT_BYTES: Final = 16 * 1024 * 1024
DEFAULT_WAL_SOFT_LIMIT_BYTES: Final = 64 * 1024 * 1024
# Bounded predicted database/WAL growth charged against free space for one
# command when the host selects an emergency reserve. These are conservative
# per-lane bounds, not measurements of the SQL text; a caller may supply a
# specific demand for one command through the trusted settlement seam. They
# must stay within :attr:`DiskReservePolicy.max_demand_bytes`.
DEFAULT_RESERVE_ORDINARY_DEMAND_BYTES: Final = 4 * 1024 * 1024
DEFAULT_RESERVE_CRITICAL_DEMAND_BYTES: Final = 16 * 1024 * 1024
_LOCK_PROBE_TIMEOUT_MS: Final = 250
_STARTUP_TIMEOUT_SECONDS: Final = 30.0
_SHUTDOWN_TIMEOUT_SECONDS: Final = 5.0

# ---------------------------------------------------------------------------
# Errors: typed, bounded and free of payloads, SQL text or host paths.
# ---------------------------------------------------------------------------


class SQLiteStorageError(StorageError):
    """Base class for SQLite adapter failures."""

    code = "sqlite_storage_error"


class SQLiteInitializationError(SQLiteStorageError):
    """The database location or schema cannot provide required guarantees."""

    code = "sqlite_initialization_error"


class SQLiteQuarantinedError(SQLiteInitializationError):
    """The database is a restored snapshot that is still under quarantine."""

    code = "sqlite_quarantined"


class SQLiteIntegrityError(SQLiteStorageError):
    """Stored content or schema metadata failed validation."""

    code = "sqlite_integrity_error"


class SQLiteBusyError(SQLiteStorageError):
    """The database stayed locked beyond the bounded busy timeout."""

    code = "sqlite_busy"


class SQLiteFullError(SQLiteStorageError):
    """SQLite reported that the database or disk is full."""

    code = "sqlite_full"


class SQLiteCorruptError(SQLiteStorageError):
    """SQLite reported a malformed, unreadable or corrupt database."""

    code = "sqlite_corrupt"


class SQLiteClosedError(SQLiteStorageError):
    """The storage engine was closed before the operation could run."""

    code = "sqlite_closed"


class SQLiteWalPressureError(SQLiteStorageError):
    """The write-ahead log is pinned above the soft limit.

    Ordinary writes are paused until a passive checkpoint can copy the
    outstanding frames into the database. Critical settlement keeps running, so
    a durable receipt is never lost to a slow reader.
    """

    code = "sqlite_wal_pressure"


class SQLiteDiskReserveError(SQLiteStorageError):
    """The emergency reserve does not admit this write at measured capacity.

    Ordinary writes are refused while free space minus reserved demand is below
    the safety margin plus reserve. A bounded critical settlement is refused
    when even a one-time reserve release cannot be measured to make it fit.
    ``reason`` carries the typed admission reason for host diagnostics.
    """

    code = "sqlite_disk_reserve"

    def __init__(self, message: str, *, reason: str = "unknown") -> None:
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------------------
# Schema and migration ledger
# ---------------------------------------------------------------------------

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS yantra_schema_migration (
        version INTEGER NOT NULL PRIMARY KEY,
        checksum TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        session_id TEXT NOT NULL PRIMARY KEY,
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT NOT NULL PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL,
        message_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (session_id, ordinal)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        ordinal INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        sequence INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        UNIQUE (run_id, sequence)
    )
    """,
    "CREATE INDEX IF NOT EXISTS sessions_scope ON sessions(owner_id, tenant_id, session_id)",
    "CREATE INDEX IF NOT EXISTS runs_session ON runs(session_id)",
    "CREATE INDEX IF NOT EXISTS messages_session_order ON messages(session_id, ordinal)",
    "CREATE INDEX IF NOT EXISTS events_session_order ON events(session_id, ordinal)",
    (
        "CREATE INDEX IF NOT EXISTS events_session_run_sequence "
        "ON events(session_id, run_id, sequence)"
    ),
)

# Migration 2 is additive: it adds transition state, checkpoints and replay
# receipts without rewriting the migration-1 statements or their checksum.
_MIGRATION_2_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS run_state (
        run_id TEXT NOT NULL PRIMARY KEY,
        session_id TEXT NOT NULL,
        state TEXT NOT NULL,
        state_version INTEGER NOT NULL,
        FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
        FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoints (
        checkpoint_id TEXT NOT NULL PRIMARY KEY,
        run_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        state_version INTEGER NOT NULL,
        event_cursor INTEGER NOT NULL,
        digest TEXT NOT NULL,
        state_ref TEXT,
        payload_json TEXT NOT NULL,
        UNIQUE (run_id, state_version),
        FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
        FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transition_receipts (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        result_json TEXT NOT NULL,
        committed_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, tenant_id, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS run_state_session ON run_state(session_id, run_id)",
    "CREATE INDEX IF NOT EXISTS checkpoints_run ON checkpoints(run_id, state_version)",
)


def _statements_checksum(statements: tuple[str, ...]) -> str:
    """Return the checksum recorded for one immutable migration body."""
    return hashlib.sha256(
        "\n".join(statement.strip() for statement in statements).encode("utf-8")
    ).hexdigest()


_SCHEMA_CHECKSUM: Final = _statements_checksum(_SCHEMA_STATEMENTS)
_MIGRATION_2_CHECKSUM: Final = _statements_checksum(_MIGRATION_2_STATEMENTS)
# The effect-journal tables are frozen in ``sqlite_effect_schema`` rather than
# imported from the live effect-journal setup tuple: migration 3 records this
# checksum forever, so a later effect-journal change must never rewrite it.
_MIGRATION_3_CHECKSUM: Final = _statements_checksum(MIGRATION_3_STATEMENTS)
# Migration 4 adds the artifact metadata and read-lease tables. Its statements
# are frozen in ``sqlite_artifacts`` for the same reason: the recorded checksum
# must describe exactly what an existing database already applied.
_MIGRATION_4_CHECKSUM: Final = _statements_checksum(MIGRATION_4_STATEMENTS)
# Migration 5 adds the durable retained-memory metadata, bounded keyword index,
# tombstone ledger and deletion epoch. The statements live in a frozen schema
# module for the same reason as migrations 3 and 4: the recorded checksum must
# describe exactly what an existing database already applied.
_MIGRATION_5_CHECKSUM: Final = _statements_checksum(MIGRATION_5_STATEMENTS)
# Migration 6 adds only the covering retained-memory keyword term-lookup index.
# Its statements are frozen alongside migration 5 for the same checksum reason.
_MIGRATION_6_CHECKSUM: Final = _statements_checksum(MIGRATION_6_STATEMENTS)
# Migration 7 adds the durable schedule definition and occurrence tables plus
# the earliest-due index. Its statements are frozen in ``sqlite_schedule_schema``
# for the same checksum reason as migrations 3-6.
_MIGRATION_7_CHECKSUM: Final = _statements_checksum(MIGRATION_7_STATEMENTS)

# version -> (statements, checksum). Applied versions are never rewritten.
_MIGRATIONS: Final[Mapping[int, tuple[tuple[str, ...], str]]] = {
    1: (_SCHEMA_STATEMENTS, _SCHEMA_CHECKSUM),
    2: (_MIGRATION_2_STATEMENTS, _MIGRATION_2_CHECKSUM),
    3: (MIGRATION_3_STATEMENTS, _MIGRATION_3_CHECKSUM),
    4: (MIGRATION_4_STATEMENTS, _MIGRATION_4_CHECKSUM),
    5: (MIGRATION_5_STATEMENTS, _MIGRATION_5_CHECKSUM),
    6: (MIGRATION_6_STATEMENTS, _MIGRATION_6_CHECKSUM),
    7: (MIGRATION_7_STATEMENTS, _MIGRATION_7_CHECKSUM),
}
_MIGRATION_CHECKSUMS: Final[Mapping[int, str]] = {
    version: checksum for version, (_statements, checksum) in _MIGRATIONS.items()
}

_EFFECT_TABLES: Final[frozenset[str]] = frozenset(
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

_ARTIFACT_TABLES: Final[frozenset[str]] = frozenset({"artifact_metadata", "artifact_leases"})

_REQUIRED_TABLES: Final[frozenset[str]] = (
    frozenset(
        {
            "yantra_schema_migration",
            "sessions",
            "runs",
            "messages",
            "events",
            "run_state",
            "checkpoints",
            "transition_receipts",
        }
    )
    | _EFFECT_TABLES
    | _ARTIFACT_TABLES
    | MEMORY_TABLES
    | SCHEDULE_TABLES
)


# ---------------------------------------------------------------------------
# Public value types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SQLiteGuarantees:
    """Effective settings verified on the live database connections."""

    sqlite_version: str
    journal_mode: str
    synchronous: int
    foreign_keys: bool
    busy_timeout_ms: int
    wal_autocheckpoint_pages: int
    wal_checkpoint_bytes: int
    wal_soft_limit_bytes: int
    writer_capacity: int
    critical_writer_capacity: int
    reader_pool_size: int
    schema_version: int
    lock_probe_verified: bool
    emergency_reserve: bool
    emergency_reserve_bytes: int


@dataclass(frozen=True, slots=True)
class SQLiteReserveConfig:
    """Host-provisioned emergency disk reserve for free-space admission.

    ``directory`` must be an absolute directory the operator trusts. The
    adapter opens the reserve itself with the database's parent directory as
    ``expected_volume_of``, so a reserve on another device fails the open. Both
    demand bounds are conservative predicted database/WAL growth charged for
    one command and must fit :attr:`DiskReservePolicy.max_demand_bytes`.
    """

    directory: Path
    policy: DiskReservePolicy | None = None
    probe: SpaceProbe | None = None
    ordinary_demand_bytes: int = DEFAULT_RESERVE_ORDINARY_DEMAND_BYTES
    critical_demand_bytes: int = DEFAULT_RESERVE_CRITICAL_DEMAND_BYTES

    def __post_init__(self) -> None:
        if not self.directory.is_absolute():
            raise ValueError("the emergency reserve directory must be absolute")
        if self.ordinary_demand_bytes < 1 or self.critical_demand_bytes < 1:
            raise ValueError("predicted reserve demand must be positive")


@dataclass(frozen=True, slots=True)
class SQLiteReserveDiagnostics:
    """Writer-owned, cached view of emergency-reserve admission.

    ``verified`` is true only while the reserve is ``ready`` and its allocation
    evidence still covers the requested bytes. ``free_bytes`` and ``pressure``
    are the last writer-measured values; the snapshot never probes the host
    itself, so a host can poll it without costing a filesystem call.
    """

    configured: bool
    verified: bool
    state: str
    reserve_bytes: int
    ordinary_demand_bytes: int
    critical_demand_bytes: int
    free_bytes: int | None
    pressure: str
    release_count: int
    critical_releases: int
    ordinary_rejections: int
    critical_rejections: int
    last_reason: str | None

    @classmethod
    def unconfigured(cls) -> SQLiteReserveDiagnostics:
        """Return the snapshot for a store that did not select a reserve."""
        return cls(
            configured=False,
            verified=False,
            state="unconfigured",
            reserve_bytes=0,
            ordinary_demand_bytes=0,
            critical_demand_bytes=0,
            free_bytes=None,
            pressure=DiskPressure.UNKNOWN.value,
            release_count=0,
            critical_releases=0,
            ordinary_rejections=0,
            critical_rejections=0,
            last_reason=None,
        )


@dataclass(frozen=True, slots=True)
class SQLiteWalDiagnostics:
    """Writer-owned view of write-ahead log pressure and checkpointing.

    ``log_frames`` and ``checkpointed_frames`` come from the writer connection's
    last PASSIVE checkpoint (``-1`` when the journal mode is not WAL).
    ``outstanding_frames`` is the work that is committed but not yet copied into
    the database, so a large but fully checkpointed WAL reports no pressure.
    """

    journal_mode: str
    autocheckpoint_pages: int
    page_size: int
    checkpoint_bytes: int
    soft_limit_bytes: int
    log_frames: int
    checkpointed_frames: int
    outstanding_frames: int
    outstanding_bytes: int
    wal_bytes: int
    checkpoint_busy: bool
    pressured: bool
    checkpoint_count: int
    ordinary_rejections: int


@dataclass(frozen=True, slots=True)
class SQLiteIntegrityReport:
    """Result of a bounded integrity and foreign-key check."""

    quick_check: tuple[str, ...]
    foreign_key_violations: int

    @property
    def ok(self) -> bool:
        """Whether SQLite reported a healthy database and no orphan rows."""
        return self.quick_check == ("ok",) and self.foreign_key_violations == 0


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


def _translate_exception(exc: BaseException) -> BaseException:
    """Map sqlite3 failures to typed, payload-free storage errors."""
    if isinstance(exc, StorageError):
        return exc
    if isinstance(exc, sqlite3.IntegrityError):
        return StorageConflictError("storage constraint conflict")
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            return SQLiteBusyError("sqlite database is busy")
        if "full" in message:
            return SQLiteFullError("sqlite database or disk is full")
        if "not a database" in message or "malformed" in message:
            return SQLiteCorruptError("sqlite database is not readable")
        return SQLiteStorageError("sqlite storage operation failed")
    if isinstance(exc, sqlite3.DatabaseError):
        return SQLiteCorruptError("sqlite database is not readable")
    return exc


def _open_connection(path: str) -> sqlite3.Connection:
    return sqlite3.connect(
        path,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )


def _pragma_int(connection: sqlite3.Connection, statement: str) -> int:
    row = connection.execute(statement).fetchone()
    if row is None:
        raise SQLiteInitializationError("sqlite did not report a required pragma value")
    return int(row[0])


def _configure_connection(connection: sqlite3.Connection, *, synchronous_full: bool) -> None:
    """Apply and verify per-connection durability and isolation pragmas."""
    connection.execute("PRAGMA foreign_keys = ON")
    if _pragma_int(connection, "PRAGMA foreign_keys") != 1:
        raise SQLiteInitializationError("foreign-key enforcement is unavailable")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if _pragma_int(connection, "PRAGMA busy_timeout") != BUSY_TIMEOUT_MS:
        raise SQLiteInitializationError("sqlite busy timeout could not be set")
    if synchronous_full:
        connection.execute("PRAGMA synchronous = FULL")
        if _pragma_int(connection, "PRAGMA synchronous") != 2:
            raise SQLiteInitializationError("durable synchronous mode is unavailable")


def _configure_reader_connection(connection: sqlite3.Connection, journal_mode: str) -> None:
    _configure_connection(connection, synchronous_full=False)
    connection.execute("PRAGMA query_only = ON")
    if _pragma_int(connection, "PRAGMA query_only") != 1:
        raise SQLiteInitializationError("sqlite read-only mode could not be enforced")
    _verify_journal_mode(connection, journal_mode)


def _configure_writer_connection(connection: sqlite3.Connection, journal_mode: str) -> None:
    _configure_connection(connection, synchronous_full=True)
    _verify_journal_mode(connection, journal_mode)
    # The checkpoint interval must be verified on the connection that actually
    # commits; the short-lived setup connection proves nothing about it.
    connection.execute(f"PRAGMA wal_autocheckpoint = {_WAL_AUTOCHECKPOINT_PAGES}")
    if _pragma_int(connection, "PRAGMA wal_autocheckpoint") != _WAL_AUTOCHECKPOINT_PAGES:
        raise SQLiteInitializationError("WAL autocheckpoint could not be configured")


def _verify_journal_mode(connection: sqlite3.Connection, expected: str) -> None:
    row = connection.execute("PRAGMA journal_mode").fetchone()
    actual = str(row[0]).lower() if row is not None else ""
    if actual != expected:
        raise SQLiteInitializationError("sqlite journal mode changed unexpectedly")


def _activate_journal_mode(connection: sqlite3.Connection, allow_rollback: bool) -> str:
    """Use WAL when the host supports it, or an explicit tested fallback."""
    try:
        row = connection.execute("PRAGMA journal_mode = WAL").fetchone()
        mode = str(row[0]).lower() if row is not None else ""
    except sqlite3.Error as exc:
        raise _translate_exception(exc) from exc
    if mode == "wal":
        return mode
    if not allow_rollback:
        raise SQLiteInitializationError(
            "write-ahead logging is unavailable for this database location"
        )
    try:
        connection.execute("PRAGMA journal_mode = DELETE")
        row = connection.execute("PRAGMA journal_mode").fetchone()
    except sqlite3.Error as exc:
        raise _translate_exception(exc) from exc
    mode = str(row[0]).lower() if row is not None else ""
    if mode != "delete":
        raise SQLiteInitializationError("a rollback journal could not be enabled")
    return mode


def _verify_locking(path: str) -> bool:
    """Verify that SQLite's filesystem locking rejects a second writer."""
    holder = _open_connection(path)
    probe: sqlite3.Connection | None = None
    try:
        probe = _open_connection(path)
        _configure_connection(holder, synchronous_full=False)
        _configure_connection(probe, synchronous_full=False)
        probe.execute(f"PRAGMA busy_timeout = {_LOCK_PROBE_TIMEOUT_MS}")
        holder.execute("BEGIN IMMEDIATE")
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", None)
            return code is not None and (code & 0xFF) in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }
        else:
            _safe_rollback(probe)
            return False
        finally:
            _safe_rollback(holder)
    finally:
        _close_quietly(probe)
        _close_quietly(holder)


def _safe_rollback(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _close_quietly(connection: sqlite3.Connection | None) -> None:
    if connection is None:
        return
    try:
        connection.close()
    except sqlite3.Error:
        pass


def _checkpoint(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


def _wal_file_size(path: str) -> int:
    """Return the physical write-ahead log length, or zero when absent.

    The physical length includes frames SQLite keeps for reuse after a
    checkpoint, so it is only an early trigger; admission decisions use the
    outstanding logical frames reported by the PASSIVE checkpoint.
    """
    try:
        return os.stat(f"{path}-wal").st_size
    except FileNotFoundError:
        return 0


@contextmanager
def _write_transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    """Run a bounded write transaction, rolling back on any failure."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        _safe_rollback(connection)
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            _safe_rollback(connection)
            raise


@contextmanager
def _read_transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    """Run a short read transaction so WAL snapshots stay consistent."""
    connection.execute("BEGIN")
    try:
        yield
    except BaseException:
        _safe_rollback(connection)
        raise
    else:
        connection.execute("COMMIT")


def _user_table_names(connection: sqlite3.Connection) -> frozenset[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return frozenset(str(row[0]) for row in rows)


def _table_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return tuple(str(row[1]) for row in rows)


def _memory_keyword_term_lookup_is_exact(connection: sqlite3.Connection) -> bool:
    """Whether the v6 covering keyword index has its exact shape and ordering."""
    row = connection.execute(
        "SELECT type, tbl_name FROM sqlite_master WHERE name = ?",
        (MEMORY_KEYWORD_TERM_LOOKUP_INDEX,),
    ).fetchone()
    if row is None or str(row[0]) != "index" or str(row[1]) != "memory_keyword":
        return False
    listed = [
        item
        for item in connection.execute("PRAGMA index_list(memory_keyword)").fetchall()
        if str(item[1]) == MEMORY_KEYWORD_TERM_LOOKUP_INDEX
    ]
    if len(listed) != 1:
        return False
    _, _, unique, origin, partial = listed[0]
    if int(unique) != 0 or str(origin) != "c" or int(partial) != 0:
        return False
    xinfo = connection.execute(f"PRAGMA index_xinfo({MEMORY_KEYWORD_TERM_LOOKUP_INDEX})").fetchall()
    key_rows = [item for item in xinfo if int(item[5]) == 1]
    if len(key_rows) != len(MEMORY_KEYWORD_TERM_LOOKUP_COLUMNS):
        return False
    for seqno, (item, expected_name) in enumerate(
        zip(key_rows, MEMORY_KEYWORD_TERM_LOOKUP_COLUMNS, strict=True)
    ):
        _, cid, name, desc, coll, _ = item
        if (
            int(item[0]) != seqno
            or int(cid) < 0
            or name is None
            or str(name) != expected_name
            or int(desc) != 0
            or str(coll).upper() != "BINARY"
        ):
            return False
    return True


def _verify_v6_memory_schema(connection: sqlite3.Connection) -> None:
    """Fail closed unless the v6 retained-memory tables and index are exact."""
    for table, expected_columns in MEMORY_TABLE_COLUMNS.items():
        if _table_columns(connection, table) != expected_columns:
            raise SQLiteInitializationError("database memory schema is invalid")
    if not _memory_keyword_term_lookup_is_exact(connection):
        raise SQLiteInitializationError("database memory keyword index is invalid")


def _schedule_next_due_index_is_exact(connection: sqlite3.Connection) -> bool:
    """Whether the v7 earliest-due index has its exact shape and ordering."""
    row = connection.execute(
        "SELECT type, tbl_name FROM sqlite_master WHERE name = ?",
        (SCHEDULE_DEFINITION_NEXT_DUE_INDEX,),
    ).fetchone()
    if row is None or str(row[0]) != "index" or str(row[1]) != "schedule_definition":
        return False
    listed = [
        item
        for item in connection.execute("PRAGMA index_list(schedule_definition)").fetchall()
        if str(item[1]) == SCHEDULE_DEFINITION_NEXT_DUE_INDEX
    ]
    if len(listed) != 1:
        return False
    _, _, unique, origin, partial = listed[0]
    if int(unique) != 0 or str(origin) != "c" or int(partial) != 0:
        return False
    xinfo = connection.execute(
        f"PRAGMA index_xinfo({SCHEDULE_DEFINITION_NEXT_DUE_INDEX})"
    ).fetchall()
    key_rows = [item for item in xinfo if int(item[5]) == 1]
    if len(key_rows) != len(SCHEDULE_DEFINITION_NEXT_DUE_COLUMNS):
        return False
    for seqno, (item, expected_name) in enumerate(
        zip(key_rows, SCHEDULE_DEFINITION_NEXT_DUE_COLUMNS, strict=True)
    ):
        _, cid, name, desc, coll, _ = item
        if (
            int(item[0]) != seqno
            or int(cid) < 0
            or name is None
            or str(name) != expected_name
            or int(desc) != 0
            or str(coll).upper() != "BINARY"
        ):
            return False
    return True


def _verify_v7_schedule_schema(connection: sqlite3.Connection) -> None:
    """Fail closed unless the v7 schedule tables and earliest-due index are exact."""
    for table, expected_columns in SCHEDULE_TABLE_COLUMNS.items():
        if _table_columns(connection, table) != expected_columns:
            raise SQLiteInitializationError("database schedule schema is invalid")
    if not _schedule_next_due_index_is_exact(connection):
        raise SQLiteInitializationError("database schedule earliest-due index is invalid")


def _verify_ledger(connection: sqlite3.Connection) -> tuple[int, ...]:
    """Validate the applied migration ledger and return its contiguous versions."""
    rows = connection.execute(
        "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
    ).fetchall()
    applied = [(int(row[0]), str(row[1])) for row in rows]
    if not applied:
        raise SQLiteInitializationError("schema migration ledger is empty")
    versions: list[int] = []
    for version, checksum in applied:
        expected = _MIGRATION_CHECKSUMS.get(version)
        if expected is None:
            raise SQLiteInitializationError("database schema version is not supported")
        if expected != checksum:
            raise SQLiteInitializationError("schema migration checksum mismatch")
        versions.append(version)
    # Versions are read in ascending order, so a gap means an unknown or
    # tampered history; the adapter never fabricates a missing migration.
    if versions != list(range(1, len(versions) + 1)):
        raise SQLiteInitializationError("schema migration ledger is incomplete")
    return tuple(versions)


def _apply_pending_migrations(connection: sqlite3.Connection, applied: tuple[int, ...]) -> None:
    """Apply each missing migration body and record it in the ledger."""
    for version in sorted(_MIGRATIONS):
        if version in applied:
            continue
        statements, checksum = _MIGRATIONS[version]
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (?, ?, ?)",
            (version, checksum, datetime.now(UTC).isoformat()),
        )


def _pre_migration_backup_path(database_path: Path, version: int) -> Path:
    """Return a fresh, private, sibling snapshot path for the pending upgrade."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    token = secrets.token_hex(4)
    return database_path.with_name(
        f"{database_path.name}.pre-migration-v{version}-{stamp}-{token}.bak"
    )


def _snapshot_before_migration(database_path: Path, version: int) -> None:
    """Write and verify the pre-migration snapshot before any migration statement.

    The caller already holds the migration write transaction on its own
    connection, so no other connection can commit while the snapshot is taken
    and the snapshot is exactly the committed pre-migration state. The snapshot
    is produced, validated and published by
    :func:`yantra.storage.sqlite_backup.backup_database`, which overwrites
    nothing and fails closed on an unverified or unsafe destination. The import
    is local because that module imports this module's ledger helpers.
    """
    from yantra.storage.sqlite_backup import backup_database

    destination = _pre_migration_backup_path(database_path, version)
    try:
        backup_database(database_path, destination, expected_schema_version=version)
    except OSError as exc:
        raise SQLiteInitializationError("pre-migration backup could not be written") from exc


def _begin_migration_transaction(connection: sqlite3.Connection, journal_mode: str) -> None:
    """Reserve the single migration writer without blocking the snapshot reader.

    WAL keeps the historical ``BEGIN EXCLUSIVE`` because SQLite never blocks WAL
    readers on a writer, so the pre-migration snapshot can still read the last
    committed state. A rollback journal would block that reader, so it uses
    ``BEGIN IMMEDIATE`` instead: every other writer is still denied and the
    snapshot reader is admitted until the copy finishes.
    """
    statement = "BEGIN EXCLUSIVE" if journal_mode == "wal" else "BEGIN IMMEDIATE"
    try:
        connection.execute(statement)
    except sqlite3.Error as exc:
        raise _translate_exception(exc) from exc


def _initialize_schema(
    connection: sqlite3.Connection,
    *,
    database_path: str,
    journal_mode: str,
) -> None:
    """Create the schema, back up before an upgrade or fail closed on unknown data."""
    _begin_migration_transaction(connection, journal_mode)
    try:
        tables = _user_table_names(connection)
        if not tables:
            applied: tuple[int, ...] = ()
        elif "yantra_schema_migration" not in tables:
            raise SQLiteInitializationError("database is not initialized by this adapter")
        else:
            applied = _verify_ledger(connection)
        pending = tuple(version for version in sorted(_MIGRATIONS) if version not in applied)
        if (
            6 in pending
            and connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?",
                (MEMORY_KEYWORD_TERM_LOOKUP_INDEX,),
            ).fetchone()
            is not None
        ):
            # Never adopt, replace or disturb a pre-existing object of the
            # intended migration-6 index name; fail closed before any backup or
            # migration work.
            raise SQLiteInitializationError("database memory keyword index is invalid")
        if applied and pending:
            # An existing schema that still needs an upgrade gets a verified
            # snapshot first. Initial creation and a current ledger do not.
            _snapshot_before_migration(Path(database_path), applied[-1])
        _apply_pending_migrations(connection, applied)
        missing = _REQUIRED_TABLES - _user_table_names(connection)
        if missing:
            raise SQLiteInitializationError("database schema is incomplete")
        _verify_v6_memory_schema(connection)
        _verify_v7_schedule_schema(connection)
    except BaseException:
        _safe_rollback(connection)
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            _safe_rollback(connection)
            raise


def _validated_database_path(path: Path) -> str:
    raw = os.fspath(path)
    if not raw or raw == ":memory:" or raw.startswith("file:"):
        raise SQLiteInitializationError(
            "sqlite storage requires a local database file path, not an in-memory or URI target"
        )
    if path.exists() and not path.is_file():
        raise SQLiteInitializationError("sqlite database path must reference a regular file")
    parent = path.parent if str(path.parent) else Path(".")
    if not parent.is_dir():
        raise SQLiteInitializationError("sqlite database directory does not exist")
    return os.path.abspath(raw)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _encode_session(session: SessionRecord) -> tuple[str, str]:
    return session.created_at.isoformat(), session.model_dump_json()


def _decode_session(payload: str) -> SessionRecord:
    try:
        return SessionRecord.model_validate_json(payload)
    except ValueError as exc:
        raise SQLiteIntegrityError("stored session payload is invalid") from exc


def _decode_message(payload: str) -> Message:
    try:
        return Message.from_json(payload)
    except ValueError as exc:
        raise SQLiteIntegrityError("stored message payload is invalid") from exc


def _decode_event(payload: str) -> ExecutionEvent:
    try:
        return deserialize_event(payload)
    except ValueError as exc:
        raise SQLiteIntegrityError("stored event payload is invalid") from exc


# ---------------------------------------------------------------------------
# Owner-scoped operations (executed on the writer thread)
# ---------------------------------------------------------------------------


def _require_scope(
    connection: sqlite3.Connection,
    session_id: UUID,
    owner_id: UUID,
    tenant_id: UUID,
) -> None:
    row = connection.execute(
        "SELECT 1 FROM sessions WHERE session_id = ? AND owner_id = ? AND tenant_id = ?",
        (str(session_id), str(owner_id), str(tenant_id)),
    ).fetchone()
    if row is None:
        raise RecordNotFoundError(f"session {session_id} was not found")


def _create_session(
    principal: Principal,
    session: SessionRecord,
    connection: sqlite3.Connection,
) -> None:
    created_at, payload = _encode_session(session)
    with _write_transaction(connection):
        existing = connection.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (str(session.session_id),)
        ).fetchone()
        if existing is not None:
            raise StorageConflictError(f"session {session.session_id} already exists")
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(session.session_id),
                str(principal.owner_id),
                str(principal.tenant_id),
                created_at,
                payload,
            ),
        )


def _get_session(
    principal: Principal,
    session_id: UUID,
    connection: sqlite3.Connection,
) -> SessionRecord:
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        row = connection.execute(
            "SELECT payload_json FROM sessions WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
    if row is None:
        raise RecordNotFoundError(f"session {session_id} was not found")
    return _decode_session(str(row[0]))


def _append_message(
    principal: Principal,
    session_id: UUID,
    message: Message,
    connection: sqlite3.Connection,
) -> None:
    payload = message.to_json()
    with _write_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        row = connection.execute(
            "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM messages WHERE session_id = ?",
            (str(session_id),),
        ).fetchone()
        ordinal = int(row[0]) if row is not None else 1
        connection.execute(
            "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
            "VALUES (?, ?, ?, ?)",
            (str(session_id), ordinal, str(message.message_id), payload),
        )


def _list_messages(
    principal: Principal,
    session_id: UUID,
    connection: sqlite3.Connection,
) -> tuple[Message, ...]:
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        rows = connection.execute(
            "SELECT payload_json FROM messages WHERE session_id = ? ORDER BY ordinal",
            (str(session_id),),
        ).fetchall()
    return tuple(_decode_message(str(row[0])) for row in rows)


def _append_event_locked(connection: sqlite3.Connection, event: ExecutionEvent) -> None:
    """Append one ordered event; the caller already holds the write transaction.

    Every validation runs before the first insert, so a rejected append leaves
    no run row, no partial sequence and no inserted event.
    """
    payload = serialize_event(event)
    duplicate = connection.execute(
        "SELECT 1 FROM events WHERE event_id = ?", (str(event.event_id),)
    ).fetchone()
    if duplicate is not None:
        raise StorageConflictError(f"event {event.event_id} already exists")
    run = connection.execute(
        "SELECT session_id FROM runs WHERE run_id = ?", (str(event.run_id),)
    ).fetchone()
    if run is not None and str(run[0]) != str(event.session_id):
        raise StorageConflictError("a run cannot be associated with multiple sessions")
    row = connection.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE run_id = ?",
        (str(event.run_id),),
    ).fetchone()
    expected_sequence = int(row[0]) if row is not None else 1
    if event.sequence != expected_sequence:
        raise StorageConflictError(
            f"run {event.run_id} expected event sequence {expected_sequence}, "
            f"received {event.sequence}"
        )
    if run is None:
        connection.execute(
            "INSERT INTO runs (run_id, session_id) VALUES (?, ?)",
            (str(event.run_id), str(event.session_id)),
        )
    connection.execute(
        "INSERT INTO events (event_id, session_id, run_id, sequence, event_type, payload_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            str(event.event_id),
            str(event.session_id),
            str(event.run_id),
            event.sequence,
            event.event_type,
            payload,
        ),
    )


def _append_event(
    principal: Principal,
    event: ExecutionEvent,
    connection: sqlite3.Connection,
) -> None:
    with _write_transaction(connection):
        _require_scope(connection, event.session_id, principal.owner_id, principal.tenant_id)
        _append_event_locked(connection, event)


# ---------------------------------------------------------------------------
# Atomic transitions (executed on the writer thread)
# ---------------------------------------------------------------------------


def _decode_transition_result(payload: str) -> TransitionResult:
    try:
        return TransitionResult.model_validate_json(payload)
    except ValueError as exc:
        raise SQLiteIntegrityError("stored transition receipt is invalid") from exc


def _decode_checkpoint(payload: str) -> TransitionCheckpoint:
    try:
        return TransitionCheckpoint.model_validate_json(payload)
    except ValueError as exc:
        raise SQLiteIntegrityError("stored checkpoint payload is invalid") from exc


def _load_receipt(
    connection: sqlite3.Connection,
    owner_id: UUID,
    tenant_id: UUID,
    idempotency_key: str,
) -> TransitionResult | None:
    row = connection.execute(
        "SELECT result_json FROM transition_receipts "
        "WHERE owner_id = ? AND tenant_id = ? AND idempotency_key = ?",
        (str(owner_id), str(tenant_id), idempotency_key),
    ).fetchone()
    return None if row is None else _decode_transition_result(str(row[0]))


def _read_run_state(connection: sqlite3.Connection, run_id: UUID) -> tuple[RunState, int]:
    row = connection.execute(
        "SELECT state, state_version FROM run_state WHERE run_id = ?", (str(run_id),)
    ).fetchone()
    if row is None:
        return (RunState.CREATED, 0)
    try:
        state = RunState(str(row[0]))
    except ValueError as exc:
        raise SQLiteIntegrityError("stored run state is not recognized") from exc
    return (state, int(row[1]))


def _read_scoped_run_state(
    principal: Principal,
    session_id: UUID,
    run_id: UUID,
    connection: sqlite3.Connection,
) -> RunState:
    """Return one run's committed state inside the caller's owner/tenant scope.

    A foreign or unknown session is indistinguishable from an absent one, and a
    run bound to another session is refused, so this host read cannot be used to
    probe run state outside the authenticated principal. The read is a single
    short read transaction over the pooled reader connection; a run that has not
    committed a ``run_state`` row reports ``CREATED`` at version zero, exactly
    as the transition path treats it.
    """
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        row = connection.execute(
            "SELECT session_id FROM runs WHERE run_id = ?", (str(run_id),)
        ).fetchone()
        if row is None or str(row[0]) != str(session_id):
            raise RecordNotFoundError(f"run {run_id} was not found")
        state, _ = _read_run_state(connection, run_id)
    return state


def _transition(
    principal: Principal,
    request: TransitionRequest,
    connection: sqlite3.Connection,
) -> TransitionResult:
    """Commit one atomic transition or raise a typed conflict.

    One ``BEGIN IMMEDIATE`` transaction covers the principal/owner check, the
    idempotency receipt lookup, the run/session binding, the compare-and-set on
    ``expected_version`` and ``current_state``, the ordered event append, the
    optional checkpoint and the receipt itself. Any failure rolls the whole
    transaction back, so a losing or invalid request never leaves state, event,
    checkpoint and receipt disagreeing.
    """
    request.require_principal(principal)
    with _write_transaction(connection):
        _require_scope(connection, request.session_id, principal.owner_id, principal.tenant_id)

        stored = _load_receipt(
            connection, request.owner_id, request.tenant_id, request.idempotency_key
        )
        if stored is not None:
            return resolve_idempotent_replay(request, stored)

        run = connection.execute(
            "SELECT session_id FROM runs WHERE run_id = ?", (str(request.run_id),)
        ).fetchone()
        if run is not None and str(run[0]) != str(request.session_id):
            raise StorageConflictError("a run cannot be associated with multiple sessions")

        observed_state, observed_version = _read_run_state(connection, request.run_id)
        if request.expected_version != observed_version or request.current_state != observed_state:
            raise StorageConflictError(
                f"run state conflict: expected version {request.expected_version} in state "
                f"{request.current_state.value}, current version {observed_version} in state "
                f"{observed_state.value}"
            )

        checkpoint = request.checkpoint
        if checkpoint is not None:
            duplicate = connection.execute(
                "SELECT 1 FROM checkpoints "
                "WHERE checkpoint_id = ? OR (run_id = ? AND state_version = ?)",
                (str(checkpoint.checkpoint_id), str(checkpoint.run_id), checkpoint.state_version),
            ).fetchone()
            if duplicate is not None:
                raise StorageConflictError(f"checkpoint {checkpoint.checkpoint_id} already exists")

        # Build the result before mutating so its digest and commit time are
        # exactly what the receipt stores.
        result = TransitionResult.from_request(request, committed_at=datetime.now(UTC))
        _append_event_locked(connection, request.event)
        if checkpoint is not None:
            connection.execute(
                "INSERT INTO checkpoints (checkpoint_id, run_id, session_id, state_version, "
                "event_cursor, digest, state_ref, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(checkpoint.checkpoint_id),
                    str(checkpoint.run_id),
                    str(request.session_id),
                    checkpoint.state_version,
                    checkpoint.event_cursor,
                    checkpoint.digest,
                    checkpoint.state_ref,
                    checkpoint.model_dump_json(),
                ),
            )
        connection.execute(
            "INSERT INTO run_state (run_id, session_id, state, state_version) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "session_id = excluded.session_id, state = excluded.state, "
            "state_version = excluded.state_version",
            (
                str(request.run_id),
                str(request.session_id),
                request.next_state.value,
                request.next_version,
            ),
        )
        connection.execute(
            "INSERT INTO transition_receipts (owner_id, tenant_id, idempotency_key, "
            "request_digest, result_json, committed_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                str(request.owner_id),
                str(request.tenant_id),
                request.idempotency_key,
                result.request_digest,
                result.model_dump_json(),
                result.committed_at.isoformat(),
            ),
        )
    return result


def _get_checkpoint(
    principal: Principal,
    session_id: UUID,
    checkpoint_id: UUID,
    connection: sqlite3.Connection,
) -> TransitionCheckpoint:
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        row = connection.execute(
            "SELECT c.payload_json FROM checkpoints AS c "
            "JOIN runs AS r ON r.run_id = c.run_id "
            "WHERE c.checkpoint_id = ? AND c.session_id = ? AND r.session_id = ?",
            (str(checkpoint_id), str(session_id), str(session_id)),
        ).fetchone()
    if row is None:
        raise RecordNotFoundError(f"checkpoint {checkpoint_id} was not found")
    return _decode_checkpoint(str(row[0]))


def _list_events(
    principal: Principal,
    session_id: UUID,
    run_id: UUID | None,
    after_sequence: int,
    connection: sqlite3.Connection,
) -> tuple[ExecutionEvent, ...]:
    statement = "SELECT payload_json FROM events WHERE session_id = ? AND sequence > ?"
    parameters: list[object] = [str(session_id), after_sequence]
    if run_id is not None:
        statement += " AND run_id = ?"
        parameters.append(str(run_id))
    statement += " ORDER BY ordinal"
    with _read_transaction(connection):
        _require_scope(connection, session_id, principal.owner_id, principal.tenant_id)
        rows = connection.execute(statement, parameters).fetchall()
    return tuple(_decode_event(str(row[0])) for row in rows)


def _check_integrity(connection: sqlite3.Connection) -> SQLiteIntegrityReport:
    quick_check = tuple(str(row[0]) for row in connection.execute("PRAGMA quick_check").fetchall())
    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    return SQLiteIntegrityReport(quick_check=quick_check, foreign_key_violations=len(violations))


# ---------------------------------------------------------------------------
# Bounded thread commands
# ---------------------------------------------------------------------------

_ResultT = TypeVar("_ResultT")


@dataclass(slots=True)
class _Command[CommandT]:
    operation: Callable[[sqlite3.Connection], CommandT]
    future: asyncio.Future[CommandT]
    loop: asyncio.AbstractEventLoop
    release_slot: Callable[[], None]
    critical: bool = False
    demand_bytes: int | None = None
    # A consequence-declaring command may not run unless a host-configured,
    # measured emergency reserve admits it on the writer itself.
    require_reserve: bool = False


@dataclass(slots=True)
class _Shutdown:
    pass


def _complete(
    future: asyncio.Future[Any],
    result: object,
    error: BaseException | None,
    release: Callable[[], None],
) -> None:
    """Resolve a command future and return its bounded capacity slot."""
    try:
        if not future.done():
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)
    finally:
        release()


def _release_only(release: Callable[[], None]) -> None:
    release()


def _schedule(
    loop: asyncio.AbstractEventLoop,
    callback: Callable[..., None],
    *args: object,
) -> None:
    try:
        loop.call_soon_threadsafe(callback, *args)
    except RuntimeError:
        # The loop was closed while a worker was shutting down.
        return


class _ReserveGate:
    """Apply emergency-reserve admission on the single writer thread.

    Space checks are blocking filesystem calls, so every admission runs on the
    writer thread and never on the event loop. The gate keeps a cached
    ``SQLiteReserveDiagnostics`` snapshot so host polling never competes with an
    allocation or blocks the loop.
    """

    def __init__(self, reserve: DiskReserve, config: SQLiteReserveConfig) -> None:
        self._reserve = reserve
        self._ordinary_demand = config.ordinary_demand_bytes
        self._critical_demand = config.critical_demand_bytes
        self._lock = threading.Lock()
        self._free: int | None = None
        self._pressure = DiskPressure.UNKNOWN.value
        self._last_reason: str | None = None
        self._critical_releases = 0
        self._ordinary_rejections = 0
        self._critical_rejections = 0
        self._published = self._snapshot()

    def diagnostics(self) -> SQLiteReserveDiagnostics:
        """Return the last published snapshot without probing or locking."""
        return self._published

    def close(self) -> None:
        """Remove the owned reserve file, tolerating an externally replaced one."""
        try:
            self._reserve.close()
        except DiskReserveError:
            # A reserve whose identity changed is left untouched for the
            # operator; shutdown must not delete an unrelated file or crash.
            pass
        finally:
            with self._lock:
                self._published = self._snapshot()

    @property
    def ordinary_demand_bytes(self) -> int:
        """Configured ordinary DB/WAL growth admitted per ordinary command."""
        return self._ordinary_demand

    def admit_ordinary(self, demand_bytes: int | None = None) -> None:
        """Admit an ordinary write or raise :class:`SQLiteDiskReserveError`.

        A released reserve is recreated and re-verified first; if recreation
        fails the store stays released and the write is refused until real
        allocation and pressure both recover.
        """
        with self._lock:
            try:
                self._recreate_if_released()
                decision = self._reserve.admit(self._demand(demand_bytes, self._ordinary_demand))
                self._free = decision.free_bytes
                self._pressure = decision.pressure.value
                self._last_reason = decision.reason.value
                if not decision.admitted:
                    self._ordinary_rejections += 1
                    raise SQLiteDiskReserveError(
                        "sqlite emergency reserve does not admit this write",
                        reason=decision.reason.value,
                    )
            finally:
                self._published = self._snapshot()

    def admit_critical(self, demand_bytes: int | None = None) -> None:
        """Admit a bounded critical settlement by measured capacity.

        Normal headroom preserves the safety margin. When that headroom is
        unavailable, one reserve release allows only measured settlement
        demand until ordinary admission can restore the reserve.
        """
        with self._lock:
            try:
                policy = self._reserve.policy
                demand = self._demand(demand_bytes, self._critical_demand)
                released = self._reserve.state is ReserveState.RELEASED
                required = demand if released else demand + policy.safety_margin_bytes
                sample = self._reserve.measure()
                if sample is None:
                    self._critical_rejections += 1
                    self._last_reason = "probe_unavailable"
                    raise SQLiteDiskReserveError(
                        "sqlite emergency reserve cannot measure free space",
                        reason="probe_unavailable",
                    )
                self._free = sample.available_bytes
                if sample.available_bytes >= required:
                    self._last_reason = "admitted"
                    return
                if self._reserve.state is ReserveState.READY:
                    try:
                        self._reserve.release_once()
                    except DiskReserveError:
                        self._critical_rejections += 1
                        self._last_reason = "release_failed"
                        raise SQLiteDiskReserveError(
                            "sqlite emergency reserve could not be released",
                            reason="release_failed",
                        ) from None
                    self._critical_releases += 1
                    self._last_reason = "released"
                    # Measure again: never assume the unlink freed exactly the
                    # reserve when another process shares the volume.
                    after = self._reserve.measure()
                    if after is not None and after.available_bytes >= demand:
                        self._free = after.available_bytes
                        return
                self._critical_rejections += 1
                self._last_reason = "insufficient_headroom"
                raise SQLiteDiskReserveError(
                    "sqlite emergency reserve cannot fit this settlement",
                    reason="insufficient_headroom",
                )
            finally:
                self._published = self._snapshot()

    def _recreate_if_released(self) -> None:
        if self._reserve.state is not ReserveState.RELEASED:
            return
        try:
            self._reserve.recreate()
        except DiskReserveError:
            # Stay released; admission below reports ``reserve_released``.
            return

    def _demand(self, requested: int | None, default: int) -> int:
        demand = default if requested is None else requested
        if demand < 1 or demand > self._reserve.policy.max_demand_bytes:
            raise SQLiteDiskReserveError(
                "predicted reserve demand is outside the policy bound",
                reason="demand_out_of_bounds",
            )
        return demand

    def _snapshot(self) -> SQLiteReserveDiagnostics:
        evidence = self._reserve.evidence
        state = self._reserve.state
        verified = (
            state is ReserveState.READY
            and evidence.allocated_bytes >= evidence.requested_bytes
            and evidence.size_bytes >= evidence.requested_bytes
        )
        return SQLiteReserveDiagnostics(
            configured=True,
            verified=verified,
            state=state.value,
            reserve_bytes=self._reserve.policy.reserve_bytes,
            ordinary_demand_bytes=self._ordinary_demand,
            critical_demand_bytes=self._critical_demand,
            free_bytes=self._free,
            pressure=self._pressure,
            release_count=self._reserve.release_count,
            critical_releases=self._critical_releases,
            ordinary_rejections=self._ordinary_rejections,
            critical_rejections=self._critical_rejections,
            last_reason=self._last_reason,
        )


class _WriterThread:
    """The single connection and thread allowed to mutate the database.

    Two bounded FIFO lanes share the writer. Ordinary commands use the
    ``writer_capacity`` lane; only the trusted internal settlement seam may
    enqueue into the reserved ``critical_writer_capacity`` lane. While a
    critical command waits, the scheduler runs at most
    ``ORDINARY_BURST_BEFORE_CRITICAL`` ordinary commands before serving it, so
    a saturated ordinary backlog cannot consume settlement slots and a
    settlement burst cannot starve ordinary work.
    """

    def __init__(
        self,
        path: str,
        loop: asyncio.AbstractEventLoop,
        ordinary_capacity: int,
        critical_capacity: int,
        journal_mode: str,
        checkpoint_bytes: int,
        soft_limit_bytes: int,
        reserve_gate: _ReserveGate | None,
    ) -> None:
        self._path = path
        self._loop = loop
        self._journal_mode = journal_mode
        self._ordinary_capacity = ordinary_capacity
        self._critical_capacity = critical_capacity
        self._checkpoint_bytes = checkpoint_bytes
        self._soft_limit_bytes = soft_limit_bytes
        self._reserve_gate = reserve_gate
        self._condition = threading.Condition()
        self._ordinary: deque[_Command[Any]] = deque()
        self._critical: deque[_Command[Any]] = deque()
        self._ordinary_burst = 0
        self._closing = False
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._connection: sqlite3.Connection | None = None
        self._started = False
        self._wal_lock = threading.Lock()
        self._autocheckpoint_pages = 0
        self._page_size = 0
        self._wal_bytes = 0
        self._log_frames = -1
        self._checkpointed_frames = -1
        self._checkpoint_busy = False
        self._pressured = False
        self._checkpoints = 0
        self._ordinary_rejections = 0
        self._thread = threading.Thread(target=self._run, name="yantra-sqlite-writer", daemon=True)

    @property
    def pending(self) -> int:
        with self._condition:
            return len(self._ordinary) + len(self._critical)

    @property
    def autocheckpoint_pages(self) -> int:
        """Return the checkpoint interval verified on the writer connection."""
        with self._wal_lock:
            return self._autocheckpoint_pages

    def diagnostics(self) -> SQLiteWalDiagnostics:
        """Return the last writer-owned write-ahead log measurements."""
        with self._wal_lock:
            measured = self._log_frames >= 0 and self._checkpointed_frames >= 0
            outstanding_frames = (
                max(self._log_frames - self._checkpointed_frames, 0) if measured else 0
            )
            return SQLiteWalDiagnostics(
                journal_mode=self._journal_mode,
                autocheckpoint_pages=self._autocheckpoint_pages,
                page_size=self._page_size,
                checkpoint_bytes=self._checkpoint_bytes,
                soft_limit_bytes=self._soft_limit_bytes,
                log_frames=self._log_frames,
                checkpointed_frames=self._checkpointed_frames,
                outstanding_frames=outstanding_frames,
                outstanding_bytes=outstanding_frames * self._page_size,
                wal_bytes=self._wal_bytes,
                checkpoint_busy=self._checkpoint_busy,
                pressured=self._pressured,
                checkpoint_count=self._checkpoints,
                ordinary_rejections=self._ordinary_rejections,
            )

    def start(self) -> None:
        self._started = True
        self._thread.start()
        if not self._ready.wait(timeout=_STARTUP_TIMEOUT_SECONDS):
            raise SQLiteInitializationError("sqlite writer did not start")
        if self._startup_error is not None:
            raise _translate_exception(self._startup_error)

    def enqueue(self, command: _Command[Any]) -> None:
        if command.critical:
            lane, capacity = self._critical, self._critical_capacity
        else:
            lane, capacity = self._ordinary, self._ordinary_capacity
        with self._condition:
            if self._closing:
                raise SQLiteClosedError("sqlite writer is closed")
            if len(lane) >= capacity:
                raise SQLiteStorageError("sqlite writer queue is full")
            lane.append(command)
            self._condition.notify()

    def stop(self) -> None:
        """Stop after draining both lanes, or fail pending work with a typed error."""
        if not self._started:
            return
        with self._condition:
            self._closing = True
            self._condition.notify_all()
        self._thread.join(timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        if self._thread.is_alive():
            self._fail_pending()

    def _run(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = _open_connection(self._path)
            _configure_writer_connection(connection, self._journal_mode)
            page_size = _pragma_int(connection, "PRAGMA page_size")
            autocheckpoint = _pragma_int(connection, "PRAGMA wal_autocheckpoint")
            if page_size <= 0 or autocheckpoint != _WAL_AUTOCHECKPOINT_PAGES:
                raise SQLiteInitializationError(
                    "the writer connection did not keep the required checkpoint settings"
                )
            with self._wal_lock:
                self._page_size = page_size
                self._autocheckpoint_pages = autocheckpoint
            self._maintain_wal_quietly(connection)
            self._connection = connection
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
            _close_quietly(connection)
            return
        self._ready.set()
        try:
            while True:
                command = self._next_command()
                if command is None:
                    _checkpoint(connection)
                    return
                self._run_command(connection, command)
        finally:
            self._fail_pending()
            self._connection = None
            _close_quietly(connection)

    def _next_command(self) -> _Command[Any] | None:
        """Wait for work and pick the next lane fairly under bounded backlogs."""
        with self._condition:
            while not self._ordinary and not self._critical and not self._closing:
                self._condition.wait()
            if not self._ordinary and not self._critical:
                return None
            if self._critical and (
                not self._ordinary or self._ordinary_burst >= ORDINARY_BURST_BEFORE_CRITICAL
            ):
                self._ordinary_burst = 0
                return self._critical.popleft()
            self._ordinary_burst = min(self._ordinary_burst + 1, ORDINARY_BURST_BEFORE_CRITICAL)
            return self._ordinary.popleft()

    def _run_command(self, connection: sqlite3.Connection, command: _Command[Any]) -> None:
        if command.future.cancelled():
            _schedule(command.loop, _release_only, command.release_slot)
            return
        if not command.critical and not self._admits_ordinary_write(connection):
            with self._wal_lock:
                self._ordinary_rejections += 1
            _schedule(
                command.loop,
                _complete,
                command.future,
                None,
                SQLiteWalPressureError("sqlite write-ahead log is pinned above the soft limit"),
                command.release_slot,
            )
            return
        if command.future.cancelled():
            _schedule(command.loop, _release_only, command.release_slot)
            return
        if self._reserve_gate is not None:
            try:
                if command.critical:
                    self._reserve_gate.admit_critical(command.demand_bytes)
                else:
                    self._reserve_gate.admit_ordinary(command.demand_bytes)
            except SQLiteDiskReserveError as exc:
                _schedule(command.loop, _complete, command.future, None, exc, command.release_slot)
                return
            if command.future.cancelled():
                _schedule(command.loop, _release_only, command.release_slot)
                return
        elif command.require_reserve:
            # No reserve was configured, so measured durability for a new
            # consequential effect cannot be declared or admitted.
            _schedule(
                command.loop,
                _complete,
                command.future,
                None,
                SQLiteDiskReserveError(
                    "sqlite emergency reserve is not configured for this write",
                    reason="reserve_unconfigured",
                ),
                command.release_slot,
            )
            return
        try:
            result = command.operation(connection)
        except BaseException as exc:
            error = _translate_exception(exc)
            _schedule(command.loop, _complete, command.future, None, error, command.release_slot)
        else:
            _schedule(command.loop, _complete, command.future, result, None, command.release_slot)
        finally:
            self._maintain_wal_quietly(connection)

    def _admits_ordinary_write(self, connection: sqlite3.Connection) -> bool:
        """Retry a checkpoint while pressured, then admit or reject ordinary work."""
        with self._wal_lock:
            if not self._pressured:
                return True
        self._maintain_wal_quietly(connection)
        with self._wal_lock:
            return not self._pressured

    def _maintain_wal_quietly(self, connection: sqlite3.Connection) -> None:
        """Preserve the preceding commit and pause ordinary work on probe failure."""
        try:
            self._maintain_wal(connection)
        except (OSError, sqlite3.Error):
            with self._wal_lock:
                self._pressured = True

    def _maintain_wal(self, connection: sqlite3.Connection) -> None:
        """Checkpoint at the size threshold and refresh pressure admission.

        Only ``wal_checkpoint(PASSIVE)`` is used: it never waits for a lock and
        never truncates frames a reader still needs, so a pinned reader costs a
        checkpoint opportunity rather than its snapshot. Pressure is measured
        from outstanding logical frames (committed but not yet copied into the
        database), not from the physical file length, so a WAL that was
        checkpointed and kept for reuse does not permanently block writes.
        """
        if self._journal_mode != "wal":
            return
        wal_bytes = _wal_file_size(self._path)
        with self._wal_lock:
            pressured = self._pressured
            if wal_bytes == 0 or (wal_bytes < self._checkpoint_bytes and not pressured):
                self._wal_bytes = wal_bytes
                self._pressured = False
                return
        row = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        if row is None:
            with self._wal_lock:
                self._pressured = True
            return
        busy, log_frames, checkpointed = (int(value) for value in row[:3])
        measured = log_frames >= 0 and checkpointed >= 0
        outstanding_bytes = max(log_frames - checkpointed, 0) * self._page_size if measured else 0
        with self._wal_lock:
            self._checkpoints += 1
            self._checkpoint_busy = busy != 0
            self._log_frames = log_frames
            self._checkpointed_frames = checkpointed
            self._wal_bytes = _wal_file_size(self._path)
            self._pressured = not measured or outstanding_bytes >= self._soft_limit_bytes

    def _fail_pending(self) -> None:
        error = SQLiteStorageError("sqlite writer stopped before the operation completed")
        with self._condition:
            self._closing = True
            pending = [*self._ordinary, *self._critical]
            self._ordinary.clear()
            self._critical.clear()
        for command in pending:
            _schedule(command.loop, _complete, command.future, None, error, command.release_slot)


class _ReaderThread:
    """One read-only connection served by its own thread."""

    def __init__(
        self,
        name: str,
        path: str,
        journal_mode: str,
        commands: queue.Queue[_Command[Any] | _Shutdown],
        ready: threading.Event,
        errors: list[BaseException],
        errors_lock: threading.Lock,
    ) -> None:
        self._name = name
        self._path = path
        self._journal_mode = journal_mode
        self._commands = commands
        self._ready = ready
        self._errors = errors
        self._errors_lock = errors_lock
        self._started = False
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def start(self) -> None:
        self._started = True
        self._thread.start()

    def stop(self) -> None:
        if self._started:
            self._thread.join(timeout=_SHUTDOWN_TIMEOUT_SECONDS)

    def _run(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = _open_connection(self._path)
            _configure_reader_connection(connection, self._journal_mode)
        except BaseException as exc:
            with self._errors_lock:
                self._errors.append(exc)
            self._ready.set()
            _close_quietly(connection)
            return
        self._ready.set()
        shutdown = False
        try:
            while True:
                message = self._commands.get()
                if isinstance(message, _Shutdown):
                    shutdown = True
                    return
                self._run_command(connection, message)
        finally:
            if not shutdown:
                self._fail_pending()
            _close_quietly(connection)

    def _run_command(self, connection: sqlite3.Connection, command: _Command[Any]) -> None:
        if command.future.cancelled():
            _schedule(command.loop, _release_only, command.release_slot)
            return
        try:
            result = command.operation(connection)
        except BaseException as exc:
            error = _translate_exception(exc)
            _schedule(command.loop, _complete, command.future, None, error, command.release_slot)
        else:
            _schedule(command.loop, _complete, command.future, result, None, command.release_slot)

    def _fail_pending(self) -> None:
        error = SQLiteStorageError("sqlite reader stopped before the operation completed")
        while True:
            try:
                message = self._commands.get_nowait()
            except queue.Empty:
                return
            if isinstance(message, _Command):
                _schedule(
                    message.loop,
                    _complete,
                    message.future,
                    None,
                    error,
                    message.release_slot,
                )


class _ReaderPool:
    """A fixed number of reader threads sharing one bounded command queue."""

    def __init__(
        self,
        path: str,
        journal_mode: str,
        size: int,
    ) -> None:
        self._size = size
        self._queue: queue.Queue[_Command[Any] | _Shutdown] = queue.Queue(maxsize=size)
        self._ready = [threading.Event() for _ in range(size)]
        self._errors: list[BaseException] = []
        self._errors_lock = threading.Lock()
        self._threads = [
            _ReaderThread(
                name=f"yantra-sqlite-reader-{index + 1}",
                path=path,
                journal_mode=journal_mode,
                commands=self._queue,
                ready=self._ready[index],
                errors=self._errors,
                errors_lock=self._errors_lock,
            )
            for index in range(size)
        ]

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        for thread in self._threads:
            thread.start()
        for event in self._ready:
            if not event.wait(timeout=_STARTUP_TIMEOUT_SECONDS):
                raise SQLiteInitializationError("sqlite reader did not start")
        if self._errors:
            raise _translate_exception(self._errors[0])

    def enqueue(self, command: _Command[Any]) -> None:
        try:
            self._queue.put_nowait(command)
        except queue.Full as exc:
            raise SQLiteStorageError("sqlite reader queue is full") from exc

    def stop(self) -> None:
        for _ in range(self._size):
            try:
                self._queue.put_nowait(_Shutdown())
            except queue.Full:
                break
        for thread in self._threads:
            thread.stop()


# ---------------------------------------------------------------------------
# Engine and public adapters
# ---------------------------------------------------------------------------


class _SQLiteEngine:
    """Threads, connections and semaphores shared by every principal view."""

    def __init__(
        self,
        path: str,
        loop: asyncio.AbstractEventLoop,
        writer_capacity: int,
        reader_pool_size: int,
        journal_mode: str,
        guarantees: SQLiteGuarantees,
        checkpoint_bytes: int,
        soft_limit_bytes: int,
        reserve_gate: _ReserveGate | None,
        effect_authority: EffectAuthoritySource | None = None,
        artifact_stager: ArtifactByteStager | None = None,
        artifact_clock: ArtifactClockSource | None = None,
        memory_clock: MemoryClockSource | None = None,
        memory_authority: MemoryWriteAuthoritySource | None = None,
        memory_payload_authority: MemoryPayloadAuthority | None = None,
        memory_query_authority: MemoryQueryAuthoritySource | None = None,
        memory_deletion_authority: MemoryInvalidationAuthoritySource | None = None,
        memory_hydration_authority: MemoryHydrationAuthoritySource | None = None,
        memory_serving: bool = False,
    ) -> None:
        self.path = Path(path)
        self.guarantees = guarantees
        self.effect_authority = effect_authority
        self.artifact_stager = artifact_stager
        self.artifact_clock = artifact_clock
        self.memory_clock = memory_clock
        self.memory_authority = memory_authority
        self.memory_payload_authority = memory_payload_authority
        self.memory_query_authority = memory_query_authority
        self.memory_deletion_authority = memory_deletion_authority
        self.memory_hydration_authority = memory_hydration_authority
        self.memory_serving = memory_serving
        self._loop = loop
        self._writer_capacity = writer_capacity
        self._critical_capacity = guarantees.critical_writer_capacity
        self._reader_pool_size = reader_pool_size
        self._reserve_gate = reserve_gate
        self._write_slots = asyncio.Semaphore(writer_capacity)
        self._critical_slots = asyncio.Semaphore(self._critical_capacity)
        self._read_slots = asyncio.Semaphore(reader_pool_size)
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed = False
        self._writer = _WriterThread(
            path=path,
            loop=loop,
            ordinary_capacity=writer_capacity,
            critical_capacity=self._critical_capacity,
            journal_mode=journal_mode,
            checkpoint_bytes=checkpoint_bytes,
            soft_limit_bytes=soft_limit_bytes,
            reserve_gate=reserve_gate,
        )
        self._readers = _ReaderPool(
            path=path,
            journal_mode=journal_mode,
            size=reader_pool_size,
        )

    @property
    def closed(self) -> bool:
        return self._closed or self._closing

    @property
    def event_loop(self) -> asyncio.AbstractEventLoop:
        """Return the event loop the reader/writer pools were started on."""
        return self._loop

    @property
    def memory_serving_ready(self) -> bool:
        """Whether the host opted in and bound every seam durable serving needs."""
        return (
            self.memory_serving
            and self.memory_clock is not None
            and self.memory_query_authority is not None
            and self.memory_hydration_authority is not None
        )

    @property
    def pending_writes(self) -> int:
        return self._writer.pending

    @property
    def writer_autocheckpoint_pages(self) -> int:
        """Return the checkpoint interval read back from the writer connection."""
        return self._writer.autocheckpoint_pages

    def wal_diagnostics(self) -> SQLiteWalDiagnostics:
        """Return the writer's last write-ahead log checkpoint measurements."""
        return self._writer.diagnostics()

    def reserve_diagnostics(self) -> SQLiteReserveDiagnostics:
        """Return the cached emergency-reserve admission snapshot."""
        if self._reserve_gate is None:
            return SQLiteReserveDiagnostics.unconfigured()
        return self._reserve_gate.diagnostics()

    @property
    def ordinary_demand_bytes(self) -> int:
        """Configured ordinary DB/WAL growth, or the adapter default.

        Artifact publication adds the payload bound to this value so a
        configured reserve admits the blob and the database/WAL growth it
        causes in one measured command. Without a reserve the value is never
        consulted, but it stays deterministic for the caller.
        """
        if self._reserve_gate is None:
            return DEFAULT_RESERVE_ORDINARY_DEMAND_BYTES
        return self._reserve_gate.ordinary_demand_bytes

    def effect_reserve_ready(self) -> bool:
        """Whether a configured reserve's allocation is currently proven.

        The answer is read from the writer-owned cached snapshot and never
        probes the filesystem, so a capability caller cannot block the loop or
        race a writer admission. It is deliberately false for a released
        reserve: new consequential work may not be declared until the reserve
        has been recreated and verified.
        """
        if self._reserve_gate is None:
            return False
        snapshot = self._reserve_gate.diagnostics()
        return snapshot.configured and snapshot.verified

    def start(self) -> None:
        self._writer.start()
        try:
            self._readers.start()
        except BaseException:
            self._writer.stop()
            raise

    def stop_blocking(self) -> None:
        try:
            self._readers.stop()
            self._writer.stop()
        finally:
            if self._reserve_gate is not None:
                self._reserve_gate.close()
            if self.artifact_stager is not None:
                self.artifact_stager.close()

    async def close(self) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._finish_close())
        await asyncio.shield(self._close_task)

    async def _finish_close(self) -> None:
        await self._drain(self._write_slots, self._writer_capacity)
        await self._drain(self._critical_slots, self._critical_capacity)
        await self._drain(self._read_slots, self._reader_pool_size)
        await asyncio.to_thread(self.stop_blocking)
        self._closed = True

    async def _drain(self, slots: asyncio.Semaphore, capacity: int) -> None:
        for _ in range(capacity):
            await slots.acquire()
        for _ in range(capacity):
            slots.release()

    async def submit_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary command in the bounded FIFO writer lane."""
        return await self._submit_ordinary(
            operation, demand_bytes=demand_bytes, require_reserve=False
        )

    async def submit_effect_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run an effect consequence commit only under a measured reserve.

        This is the ordinary lane plus a hard requirement that the host
        configured the emergency reserve and that the writer measures free
        space for this command. Without a reserve the command is refused with
        ``SQLiteDiskReserveError(reason="reserve_unconfigured")`` and the
        journal transaction never runs.
        """
        return await self._submit_ordinary(
            operation, demand_bytes=demand_bytes, require_reserve=True
        )

    async def _submit_ordinary(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None,
        require_reserve: bool,
    ) -> _ResultT:
        if self.closed:
            raise SQLiteClosedError("sqlite storage is closed")
        await self._write_slots.acquire()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_ResultT] = loop.create_future()
        try:
            if self.closed:
                raise SQLiteClosedError("sqlite storage is closed")
            command: _Command[_ResultT] = _Command(
                operation=operation,
                future=future,
                loop=loop,
                release_slot=self._write_slots.release,
                demand_bytes=demand_bytes,
                require_reserve=require_reserve,
            )
            self._writer.enqueue(cast("_Command[Any]", command))
        except BaseException:
            self._write_slots.release()
            raise
        return await future

    async def submit_critical_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one reserved settlement command; only the internal seam calls this."""
        if self.closed:
            raise SQLiteClosedError("sqlite storage is closed")
        await self._critical_slots.acquire()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_ResultT] = loop.create_future()
        try:
            if self.closed:
                raise SQLiteClosedError("sqlite storage is closed")
            command: _Command[_ResultT] = _Command(
                operation=operation,
                future=future,
                loop=loop,
                release_slot=self._critical_slots.release,
                critical=True,
                demand_bytes=demand_bytes,
            )
            self._writer.enqueue(cast("_Command[Any]", command))
        except BaseException:
            self._critical_slots.release()
            raise
        return await future

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        if self.closed:
            raise SQLiteClosedError("sqlite storage is closed")
        await self._read_slots.acquire()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_ResultT] = loop.create_future()
        try:
            if self.closed:
                raise SQLiteClosedError("sqlite storage is closed")
            command: _Command[_ResultT] = _Command(
                operation=operation,
                future=future,
                loop=loop,
                release_slot=self._read_slots.release,
            )
            self._readers.enqueue(cast("_Command[Any]", command))
        except BaseException:
            self._read_slots.release()
            raise
        return await future


class _PrincipalBoundSQLiteOperations:
    """Owner-scoped session/message/event operations over one SQLite engine."""

    _engine: _SQLiteEngine
    _principal: Principal

    async def create_session(self, session: SessionRecord) -> None:
        """Create a session owned by the bound principal or raise a storage conflict."""
        snapshot = session.model_copy(deep=True)
        await self._engine.submit_write(
            functools.partial(_create_session, self._principal, snapshot)
        )

    async def get_session(self, session_id: UUID) -> SessionRecord:
        """Return a session owned by the bound principal or raise RecordNotFoundError."""
        return await self._engine.submit_read(
            functools.partial(_get_session, self._principal, session_id)
        )

    async def append_message(self, session_id: UUID, message: Message) -> None:
        """Append one immutable message to a session owned by the bound principal."""
        snapshot = message.model_copy(deep=True)
        await self._engine.submit_write(
            functools.partial(_append_message, self._principal, session_id, snapshot)
        )

    async def list_messages(self, session_id: UUID) -> tuple[Message, ...]:
        """Return messages in append order for a session owned by the bound principal."""
        return await self._engine.submit_read(
            functools.partial(_list_messages, self._principal, session_id)
        )

    async def read_session_history_window(
        self,
        session_id: UUID,
        *,
        after_ordinal: int = 0,
        max_messages: int | None = None,
        max_bytes: int | None = None,
    ) -> HistoryWindow:
        """Return one bounded chronological history window for the bound principal.

        The host supplies the session id and optional ordinal cursor and
        message/byte limits; the owner and tenant come only from this bound
        storage view. The read runs through the shared bounded reader pool via
        ``_engine.submit_read`` and re-checks session scope inside the reader's
        single read transaction, so foreign or absent sessions raise
        ``RecordNotFoundError`` exactly like a missing one. A closed storage
        refuses the read before dispatching, and the established
        :meth:`list_messages` behavior is unchanged. Omitted limits use the
        history reader's defaults.
        """
        from yantra.storage import sqlite_history

        bounds: dict[str, int] = {}
        if max_messages is not None:
            bounds["max_messages"] = max_messages
        if max_bytes is not None:
            bounds["max_bytes"] = max_bytes
        return await self._engine.submit_read(
            functools.partial(
                sqlite_history.read_session_history_window,
                principal=self._principal,
                session_id=session_id,
                after_ordinal=after_ordinal,
                **bounds,
            )
        )

    async def append_event(self, event: ExecutionEvent) -> None:
        """Append the next per-run event sequence for a session owned by the principal."""
        snapshot = event.model_copy(deep=True)
        await self._engine.submit_write(functools.partial(_append_event, self._principal, snapshot))

    async def list_events(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        after_sequence: int = 0,
    ) -> tuple[ExecutionEvent, ...]:
        """List session events in append order, optionally filtered by run/cursor."""
        if after_sequence < 0:
            raise ValueError("after_sequence cannot be negative")
        return await self._engine.submit_read(
            functools.partial(_list_events, self._principal, session_id, run_id, after_sequence)
        )

    async def read_run_state(self, *, session_id: UUID, run_id: UUID) -> RunState:
        """Return one run's committed state inside the bound principal scope.

        This is the host lifecycle read used by recovery. It runs on the shared
        bounded reader pool, requires the session to belong to the bound
        owner/tenant, and refuses a run bound to another session. A foreign or
        absent session is reported as not found; no caller argument can widen
        the scope.
        """
        return await self._engine.submit_read(
            functools.partial(_read_scoped_run_state, self._principal, session_id, run_id)
        )

    async def read_recovery_evidence(
        self, *, scope: RecoveryEffectScope
    ) -> RecoveryJournalSnapshot:
        """Return one complete bounded journal snapshot for recovery.

        The read reuses the shared pooled reader connection and
        ``read_effect_recovery_evidence``'s single read transaction, so every
        effect, attempt, intent, settlement, grant and lease row belongs to one
        consistent snapshot. The scope must match the bound principal's owner
        and tenant; an unreadable or contradictory journal raises rather than
        returning partial evidence.
        """
        return await self._engine.submit_read(
            functools.partial(read_effect_recovery_evidence, principal=self._principal, scope=scope)
        )

    async def capabilities(self) -> PersistenceCapabilities:
        """Report durable atomic transitions and whether the effect journal is usable.

        ``schema_version`` is the shared persistence protocol version this
        adapter implements, not the on-disk migration-ledger version reported
        by :attr:`SQLiteGuarantees.schema_version`.

        ``durable_effect_journal`` requires a bound trusted authority and a
        currently verified same-volume emergency reserve. Ordinary data
        transitions retain their own admission rules.
        """
        return PersistenceCapabilities(
            durable=True,
            atomic_transitions=True,
            durable_effect_journal=(
                self._engine.effect_authority is not None and self._engine.effect_reserve_ready()
            ),
            keyword_search=self._engine.memory_serving_ready,
            vector_search=False,
            distributed_leases=False,
            schema_version=SUPPORTED_BACKEND_SCHEMA_VERSION,
        )

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        """Commit one atomic run-state transition for the bound principal.

        The request must bind this view's owner and tenant. A repeated request
        with the same idempotency key and canonical digest returns the original
        committed result; a changed digest raises ``IdempotencyConflictError``.
        """
        snapshot = request.model_copy(deep=True)
        snapshot.require_principal(self._principal)
        return await self._engine.submit_write(
            functools.partial(_transition, self._principal, snapshot)
        )

    async def get_checkpoint(self, session_id: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        """Return a committed checkpoint for a session owned by the principal."""
        return await self._engine.submit_read(
            functools.partial(_get_checkpoint, self._principal, session_id, checkpoint_id)
        )

    @property
    def effect_journal(self) -> SQLiteEffectJournal:
        """Return the principal-bound durable effect journal for this view.

        The journal exposes only typed transaction A/B/C, pre-dispatch proof
        and trusted authority provisioning operations. Grant, lease,
        authorization and redemption commits use the ordinary writer lane;
        settlement and pre-dispatch proof use the reserved settlement lane.
        Authorization and redemption additionally require a host-configured,
        writer-measured emergency reserve. No operation accepts a callback:
        the trusted clock/policy/epoch source is bound once by the host at
        ``open`` and sampled inside each write transaction on the writer.
        """
        return SQLiteEffectJournal(self._engine, self._principal, self._engine.effect_authority)

    @property
    def artifacts(self) -> SQLiteArtifactStore:
        """Return the principal-bound artifact store for this view.

        Publication stages, validates and flushes bytes on a worker thread and
        then commits the owner/tenant-scoped metadata row with one ordinary
        writer command; tombstone, lease acquisition and lease release are
        ordinary writer commands too. Reads use the bounded reader pool. No
        operation accepts a callback, path, key or connection: the artifact
        root and trusted clock are bound once by the host at ``open``.

        When the host did not bind both, the store still exists so callers can
        read already-committed metadata, but every mutating artifact operation
        fails closed with a typed unavailable error.
        """
        return SQLiteArtifactStore(
            self._engine,
            self._principal,
            stager=self._engine.artifact_stager,
            clock=self._engine.artifact_clock,
        )

    @property
    def schedules(self) -> SQLiteScheduleStore:
        """Return the principal-bound durable schedule admission store.

        Definitions, atomic occurrence claims and settlements all run through
        the single writer inside one ``BEGIN IMMEDIATE`` transaction. Callers
        pass aware UTC ``now`` and use ``earliest_due`` or ``next_wake_delay``
        for event-driven host timers; no polling loop lives here.
        """
        return SQLiteScheduleStore(self._engine, self._principal)

    @property
    def memory(self) -> SQLiteMemoryStore:
        """Return the principal-bound durable memory write/deletion surface.

        Only the host binds the trusted clock, live policy/retention authority,
        independent payload authorization and current deletion authority, once
        at ``open``. Each write samples the clock and authority on the writer
        thread after the write lock is held, re-runs admission against the exact
        record, requires the payload authority to approve the exact snippet
        bytes, and commits the metadata, bounded content and keyword index in
        one ordinary writer command. An invalidation likewise samples the clock
        and deletion authority only under the write lock and atomically
        tombstones one exact record, clears its derived references and bumps the
        scope epoch. No read, hydration or retrieval path is exposed here; a
        missing seam makes the affected operation fail closed.
        """
        return SQLiteMemoryStore(
            self._engine,
            self._principal,
            clock=self._engine.memory_clock,
            authority=self._engine.memory_authority,
            payload_authority=self._engine.memory_payload_authority,
            deletion_authority=self._engine.memory_deletion_authority,
        )

    @property
    def memory_candidates(self) -> SQLiteMemoryCandidateReader:
        """Return the private, principal-bound keyword candidate reader.

        This surface selects candidate ids and minimal metadata only. It is not
        a serving or hydration capability, is never advertised in
        ``PersistenceCapabilities``, and every lookup re-runs query admission
        against the host-bound clock, live policy version and scope authority.
        When the host did not bind the clock and query authority every lookup
        fails closed.
        """
        return SQLiteMemoryCandidateReader(
            self._engine,
            self._principal,
            clock=self._engine.memory_clock,
            authority=self._engine.memory_query_authority,
        )

    @property
    def memory_hydrator(self) -> SQLiteMemoryHydrator:
        """Return the private, principal-bound protected memory hydrator.

        This surface returns a bounded snippet for one exact candidate that the
        host approval currently authorizes. It is never advertised in
        ``PersistenceCapabilities``, re-admits the query against the host-bound
        clock and policy before reading, requires an independent approval of
        the exact scope, purpose, destination and lineage before any content
        row is read, verifies the snippet's own SHA-256 and byte length, then
        rechecks the approval, tombstone ledger and live clock. When the host
        did not bind the clock and hydration authority every hydration fails
        closed.
        """
        return SQLiteMemoryHydrator(
            self._engine,
            self._principal,
            clock=self._engine.memory_clock,
            authority=self._engine.memory_hydration_authority,
        )

    @property
    def memory_serving(self) -> SQLiteMemoryServing:
        """Return the opt-in serving adapter over the private memory units.

        The adapter composes the private keyword candidate reader and exact
        hydrator into ``retrieve_memory``. It is enabled only when the host
        passed ``memory_serving=True`` at ``open`` and bound the trusted clock,
        query authority and hydration authority the two units require. Without
        that opt-in every candidate and hydration call serves nothing and
        ``PersistenceCapabilities.keyword_search`` stays false. An unreleased
        restore quarantine is checked at serve time and also serves nothing.
        """
        return SQLiteMemoryServing(
            engine=self._engine,
            principal=self._principal,
            reader=self.memory_candidates,
            hydrator=self.memory_hydrator,
            path=str(self._engine.path),
            loop=self._engine.event_loop,
            configured=self._engine.memory_serving,
        )


async def _wait_after_cancellation[T](task: asyncio.Task[T]) -> None:
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            # The caller inspects the settled task before releasing ownership.
            break


class SQLiteStorage(_PrincipalBoundSQLiteOperations):
    """Durable SQLite adapter bound to the host-supplied principal.

    Only the host constructs this adapter: it supplies the database file
    location and the authenticated principal. Use `bind_principal` to obtain a
    view of the same durable store for another host-authenticated principal;
    resource identifiers never grant access across owner or tenant scope.
    """

    def __init__(self, engine: _SQLiteEngine, principal: Principal) -> None:
        self._engine = engine
        self._principal = principal

    @classmethod
    async def open(
        cls,
        path: str | os.PathLike[str],
        *,
        principal: Principal,
        writer_capacity: int = DEFAULT_WRITER_CAPACITY,
        reader_pool_size: int = DEFAULT_READER_POOL_SIZE,
        allow_rollback_journal: bool = False,
        wal_checkpoint_bytes: int = DEFAULT_WAL_CHECKPOINT_BYTES,
        wal_soft_limit_bytes: int = DEFAULT_WAL_SOFT_LIMIT_BYTES,
        emergency_reserve: SQLiteReserveConfig | None = None,
        effect_authority: EffectAuthoritySource | None = None,
        artifact_root: str | os.PathLike[str] | None = None,
        artifact_clock: ArtifactClockSource | None = None,
        memory_clock: MemoryClockSource | None = None,
        memory_authority: MemoryWriteAuthoritySource | None = None,
        memory_payload_authority: MemoryPayloadAuthority | None = None,
        memory_query_authority: MemoryQueryAuthoritySource | None = None,
        memory_deletion_authority: MemoryInvalidationAuthoritySource | None = None,
        memory_hydration_authority: MemoryHydrationAuthoritySource | None = None,
        memory_serving: bool = False,
    ) -> SQLiteStorage:
        """Open or initialize a durable local database without blocking the loop.

        The caller must provide a local file path whose parent directory
        already exists. WAL is required unless `allow_rollback_journal` is set,
        in which case a verified rollback journal is accepted with a single
        reader connection. `wal_checkpoint_bytes` and `wal_soft_limit_bytes`
        tune when the writer runs a passive checkpoint and when it pauses
        ordinary writes; both count only outstanding frames.

        `emergency_reserve` is optional and off by default, so the existing
        ordinary local database mode stays usable without claiming guaranteed
        effect durability. When supplied, the reserve must allocate and verify
        on the same volume as the database directory or the open fails closed.

        `effect_authority` is the host-owned source of the trusted clock, live
        policy version and authority epoch used by the durable effect journal.
        It is bound once here, never accepted per operation; when omitted the
        ordinary data surface still works but every effect operation fails
        closed with a typed unavailable error.

        `artifact_root` and `artifact_clock` enable artifact publication,
        tombstones and read leases. The root must be an absolute, existing,
        private directory on one volume; it is validated and opened before the
        database is touched, so a bad root never triggers a migration. The
        clock is sampled on the writer thread inside each artifact write. When
        either is omitted the data surface is unchanged and every mutating
        artifact operation fails closed.

        `memory_clock`, `memory_authority` and `memory_payload_authority` enable
        the durable retained-memory write surface. They are the host's trusted
        time source, live policy/retention authorization and independent
        authorization of the exact retained snippet; the clock and policy
        authority are sampled on the writer thread after the write lock is
        held, inside each write. `memory_query_authority` additionally enables
        the private retained-memory *candidate* reader (ids and minimal metadata
        only, never snippets), which samples the same trusted clock and the live
        policy/scope authorization on the reader thread per lookup. When a
        needed seam is omitted its surface fails closed; durable memory retrieval
        stays unavailable regardless.

        `memory_deletion_authority` enables the durable invalidation operation on
        the same `storage.memory` surface. It is the host's current deletion
        authority, sampled on the writer thread only after the write lock is
        held; it approves the exact principal scope, record digest, reason and
        evidence before one tombstone, the removed keyword/content rows, the
        cleared embedding references and one scope-epoch increment commit
        atomically. Omitting it leaves writes and candidate selection unchanged
        and makes every invalidation fail closed.

        `memory_hydration_authority` enables the private protected hydrator
        (one exact selected candidate, at most one bounded snippet). It samples
        the same trusted clock and the live hydration approval on the reader
        thread per hydration; the approval must authorize the exact scope,
        purpose, destination and lineage before any content row is read and
        again after the exact bytes are verified. Omitting it leaves every
        other memory surface unchanged and makes every hydration fail closed.
        Durable memory retrieval is still not advertised as a public capability.

        `memory_serving=True` opts into the durable keyword serving adapter
        (`storage.memory_serving`), which composes the private candidate reader
        and hydrator into `retrieve_memory`. It is enabled only when
        `memory_clock`, `memory_query_authority` and
        `memory_hydration_authority` are also bound; only then does
        `PersistenceCapabilities.keyword_search` become true. An unreleased
        restore quarantine is checked at serve time and serves nothing.
        """
        if writer_capacity < 1:
            raise ValueError("writer_capacity must be at least 1")
        if reader_pool_size < 1:
            raise ValueError("reader_pool_size must be at least 1")
        if wal_checkpoint_bytes < 1:
            raise ValueError("wal_checkpoint_bytes must be at least 1")
        if wal_soft_limit_bytes <= wal_checkpoint_bytes:
            raise ValueError("wal_soft_limit_bytes must exceed wal_checkpoint_bytes")
        effective_readers = min(reader_pool_size, MAX_READER_POOL_SIZE)
        loop = asyncio.get_running_loop()
        artifact_stager: ArtifactByteStager | None = None
        if artifact_root is not None:
            # Validate and create the private store layout off the loop before
            # any database migration runs; a rejected root fails the open.
            artifact_stager = await asyncio.to_thread(ArtifactByteStager.open, artifact_root)
        try:
            startup = asyncio.create_task(
                asyncio.to_thread(
                    _initialize_engine,
                    Path(path),
                    loop,
                    writer_capacity,
                    effective_readers,
                    allow_rollback_journal,
                    wal_checkpoint_bytes,
                    wal_soft_limit_bytes,
                    emergency_reserve,
                    effect_authority,
                    artifact_stager,
                    artifact_clock,
                    memory_clock,
                    memory_authority,
                    memory_payload_authority,
                    memory_query_authority,
                    memory_deletion_authority,
                    memory_hydration_authority,
                    memory_serving,
                )
            )
            try:
                engine = await asyncio.shield(startup)
            except asyncio.CancelledError:
                # The thread may have opened a writer and reader pool. Take
                # ownership of their shutdown even when the opening caller exits.
                await _wait_after_cancellation(startup)
                if not startup.cancelled() and startup.exception() is None:
                    shutdown = asyncio.create_task(startup.result().close())
                    await _wait_after_cancellation(shutdown)
                    shutdown.result()
                raise
        except BaseException:
            if artifact_stager is not None:
                artifact_stager.close()
            raise
        return cls(engine, principal)

    def bind_principal(self, principal: Principal) -> BoundSQLiteStorage:
        """Return a view of this durable store bound to another host principal.

        This is a host-only entry point. Views share the engine's writer and
        reader pool but never access records outside their own owner and tenant.
        """
        return BoundSQLiteStorage(self._engine, principal)

    async def close(self) -> None:
        """Stop the writer, drain pending commands and close every connection."""
        await self._engine.close()

    async def check_integrity(self) -> SQLiteIntegrityReport:
        """Run SQLite's quick check and foreign-key check on the writer."""
        return await self._engine.submit_write(_check_integrity)

    def wal_diagnostics(self) -> SQLiteWalDiagnostics:
        """Return the writer's last write-ahead log checkpoint measurements.

        The snapshot is a cached, writer-owned view: it performs no SQLite call,
        so a host can poll pressure without competing for a reader or a writer
        slot. It reflects the last PASSIVE checkpoint and the current admission
        state.
        """
        return self._engine.wal_diagnostics()

    def emergency_reserve_diagnostics(self) -> SQLiteReserveDiagnostics:
        """Return the cached emergency-reserve admission snapshot.

        The snapshot is writer-owned and never probes the host itself, so a
        host can poll reserve state, release count and refusal counters without
        competing for the writer or blocking the event loop. A store opened
        without a reserve reports ``configured=False``.
        """
        return self._engine.reserve_diagnostics()

    async def _run_settlement(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Trusted host seam for the reserved settlement lane.

        This is deliberately private and is not part of the public persistence
        surface: ordinary session, message, event and transition callers have
        no argument that can mark their work critical, so they cannot consume
        the reserved settlement slots. Later effect-receipt integration uses
        this seam; it does not bypass the single writer, FULL synchronous mode,
        the emergency reserve or the engine's backpressure. ``demand_bytes``
        overrides the configured predicted growth for one settlement.
        """
        return await self._engine.submit_critical_write(operation, demand_bytes=demand_bytes)

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this adapter was bound to."""
        return self._principal

    @property
    def path(self) -> Path:
        """Return the host-supplied database file location."""
        return self._engine.path

    @property
    def guarantees(self) -> SQLiteGuarantees:
        """Return the effective durability settings verified at construction."""
        return self._engine.guarantees

    @property
    def closed(self) -> bool:
        """Whether the engine has started or completed closing."""
        return self._engine.closed

    @property
    def pending_writes(self) -> int:
        """Return the number of write commands waiting for the writer thread."""
        return self._engine.pending_writes

    @property
    def writer_capacity(self) -> int:
        """Return the bounded number of in-flight ordinary write commands."""
        return self._engine.guarantees.writer_capacity

    @property
    def critical_writer_capacity(self) -> int:
        """Return the reserved in-flight settlement write capacity."""
        return self._engine.guarantees.critical_writer_capacity

    @property
    def reader_pool_size(self) -> int:
        """Return the bounded number of read-only connections."""
        return self._engine.guarantees.reader_pool_size


class BoundSQLiteStorage(_PrincipalBoundSQLiteOperations):
    """A SQLite storage view that only accesses one principal's records."""

    def __init__(self, engine: _SQLiteEngine, principal: Principal) -> None:
        self._engine = engine
        self._principal = principal

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this view was bound to."""
        return self._principal


def _open_reserve_gate(
    config: SQLiteReserveConfig,
    database_directory: Path,
) -> _ReserveGate:
    """Allocate and verify the emergency reserve on the database volume."""
    policy = config.policy or DiskReservePolicy()
    for demand in (config.ordinary_demand_bytes, config.critical_demand_bytes):
        if demand > policy.max_demand_bytes:
            raise SQLiteInitializationError(
                "predicted emergency-reserve demand exceeds the reserve policy bound"
            )
    try:
        reserve = DiskReserve.open(
            config.directory,
            policy=policy,
            expected_volume_of=database_directory,
            probe=config.probe,
        )
    except DiskReserveError as exc:
        raise SQLiteInitializationError(
            "the emergency disk reserve could not be verified on the database volume"
        ) from exc
    return _ReserveGate(reserve, config)


def _refuse_quarantined_database(database_path: Path) -> None:
    """Refuse a restored snapshot before any writer, migration or reserve work.

    The durable quarantine marker lives in the database file. Inspecting it
    read-only here means a marked destination never starts a writer, never runs
    a migration and never allocates reserve capacity, including through
    ``LocalHost.open``. A marker that is present but malformed is a hard
    failure rather than an unmarked database.
    """
    if not database_path.exists():
        return
    # Local import keeps the marker module independent of this module's ledger.
    from yantra.storage.sqlite_restore_quarantine import (
        SQLiteQuarantineMarkerError,
        inspect_quarantine_path,
    )

    try:
        marker = inspect_quarantine_path(os.fspath(database_path))
    except SQLiteQuarantineMarkerError as exc:
        raise SQLiteInitializationError("database restore quarantine marker is not valid") from exc
    if marker is not None:
        raise SQLiteQuarantinedError(
            "database is a quarantined restore and must be reconciled before use"
        )


def _initialize_engine(
    path: Path,
    loop: asyncio.AbstractEventLoop,
    writer_capacity: int,
    reader_pool_size: int,
    allow_rollback_journal: bool,
    wal_checkpoint_bytes: int,
    wal_soft_limit_bytes: int,
    reserve_config: SQLiteReserveConfig | None,
    effect_authority: EffectAuthoritySource | None,
    artifact_stager: ArtifactByteStager | None,
    artifact_clock: ArtifactClockSource | None,
    memory_clock: MemoryClockSource | None = None,
    memory_authority: MemoryWriteAuthoritySource | None = None,
    memory_payload_authority: MemoryPayloadAuthority | None = None,
    memory_query_authority: MemoryQueryAuthoritySource | None = None,
    memory_deletion_authority: MemoryInvalidationAuthoritySource | None = None,
    memory_hydration_authority: MemoryHydrationAuthoritySource | None = None,
    memory_serving: bool = False,
) -> _SQLiteEngine:
    database_path = _validated_database_path(path)
    _refuse_quarantined_database(Path(database_path))
    if artifact_stager is not None and reserve_config is not None:
        # The reserve admits bytes by free space on the database volume. A
        # staged blob on another volume would not be covered by that measurement,
        # so a host that relies on the reserve must co-locate the root.
        try:
            database_device = os.stat(os.path.dirname(database_path)).st_dev
        except OSError as exc:
            raise SQLiteInitializationError(
                "database volume could not be inspected for the artifact root"
            ) from exc
        if artifact_stager.identity.device != database_device:
            raise SQLiteInitializationError(
                "artifact root and database must share one volume"
                " when an emergency reserve is configured"
            )
    setup: sqlite3.Connection | None = None
    try:
        setup = _open_connection(database_path)
        _configure_connection(setup, synchronous_full=True)
        journal_mode = _activate_journal_mode(setup, allow_rollback_journal)
        setup.execute(f"PRAGMA wal_autocheckpoint = {_WAL_AUTOCHECKPOINT_PAGES}")
        if not _verify_locking(database_path):
            raise SQLiteInitializationError("filesystem locking could not be verified")
        _initialize_schema(setup, database_path=database_path, journal_mode=journal_mode)
        sqlite_version_row = setup.execute("SELECT sqlite_version()").fetchone()
        sqlite_version = str(sqlite_version_row[0]) if sqlite_version_row is not None else ""
        wal_autocheckpoint = _pragma_int(setup, "PRAGMA wal_autocheckpoint")
        if wal_autocheckpoint != _WAL_AUTOCHECKPOINT_PAGES:
            raise SQLiteInitializationError("WAL autocheckpoint could not be configured")
        synchronous = _pragma_int(setup, "PRAGMA synchronous")
    except sqlite3.Error as exc:
        raise _translate_exception(exc) from exc
    finally:
        _close_quietly(setup)

    effective_readers = reader_pool_size if journal_mode == "wal" else 1
    reserve_gate: _ReserveGate | None = None
    try:
        if reserve_config is not None:
            reserve_gate = _open_reserve_gate(reserve_config, Path(database_path).parent)
        reserve_bytes = 0 if reserve_gate is None else reserve_gate.diagnostics().reserve_bytes
        guarantees = SQLiteGuarantees(
            sqlite_version=sqlite_version,
            journal_mode=journal_mode,
            synchronous=synchronous,
            foreign_keys=True,
            busy_timeout_ms=BUSY_TIMEOUT_MS,
            wal_autocheckpoint_pages=wal_autocheckpoint,
            wal_checkpoint_bytes=wal_checkpoint_bytes,
            wal_soft_limit_bytes=wal_soft_limit_bytes,
            writer_capacity=writer_capacity,
            critical_writer_capacity=DEFAULT_CRITICAL_WRITER_CAPACITY,
            reader_pool_size=effective_readers,
            schema_version=SCHEMA_VERSION,
            lock_probe_verified=True,
            emergency_reserve=reserve_gate is not None,
            emergency_reserve_bytes=reserve_bytes,
        )
        engine = _SQLiteEngine(
            path=database_path,
            loop=loop,
            writer_capacity=writer_capacity,
            reader_pool_size=effective_readers,
            journal_mode=journal_mode,
            guarantees=guarantees,
            checkpoint_bytes=wal_checkpoint_bytes,
            soft_limit_bytes=wal_soft_limit_bytes,
            reserve_gate=reserve_gate,
            effect_authority=effect_authority,
            artifact_stager=artifact_stager,
            artifact_clock=artifact_clock,
            memory_clock=memory_clock,
            memory_authority=memory_authority,
            memory_payload_authority=memory_payload_authority,
            memory_query_authority=memory_query_authority,
            memory_deletion_authority=memory_deletion_authority,
            memory_hydration_authority=memory_hydration_authority,
            memory_serving=memory_serving,
        )
        try:
            engine.start()
            # The setup connection above is closed by now; the interval that
            # matters is the one the writer connection verified for itself.
            if engine.writer_autocheckpoint_pages != _WAL_AUTOCHECKPOINT_PAGES:
                raise SQLiteInitializationError(
                    "the writer connection did not keep the required WAL autocheckpoint"
                )
        except BaseException:
            engine.stop_blocking()
            raise
    except BaseException:
        if reserve_gate is not None:
            reserve_gate.close()
        raise
    return engine


__all__ = [
    "ArtifactClockSource",
    "BoundSQLiteStorage",
    "DEFAULT_RESERVE_CRITICAL_DEMAND_BYTES",
    "DEFAULT_RESERVE_ORDINARY_DEMAND_BYTES",
    "DEFAULT_WAL_CHECKPOINT_BYTES",
    "DEFAULT_WAL_SOFT_LIMIT_BYTES",
    "EffectAuthoritySource",
    "MemoryClockSource",
    "MemoryHydrationAuthoritySource",
    "MemoryPayloadAuthority",
    "MemoryQueryAuthoritySource",
    "MemoryWriteAuthoritySource",
    "SQLiteArtifactStore",
    "SQLiteBusyError",
    "SQLiteClosedError",
    "SQLiteCorruptError",
    "SQLiteDiskReserveError",
    "SQLiteEffectJournal",
    "SQLiteFullError",
    "SQLiteGuarantees",
    "SQLiteInitializationError",
    "SQLiteIntegrityError",
    "SQLiteIntegrityReport",
    "SQLiteMemoryHydrator",
    "SQLiteMemoryStore",
    "SQLiteQuarantinedError",
    "SQLiteReserveConfig",
    "SQLiteReserveDiagnostics",
    "SQLiteStorage",
    "SQLiteStorageError",
    "SQLiteWalDiagnostics",
    "SQLiteWalPressureError",
]
