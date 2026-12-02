"""Durable async SQLite storage with a single bounded writer and short reads.

Scope
-----
This module implements the F08 SQLite persistence foundation from the approved
specification (dream_build.md §12.1, §12.2, §12.7.1 and §12.8) for sessions,
messages and execution events:

* one dedicated writer thread that owns the only write connection;
* a bounded number of in-flight write commands with backpressure applied to the
  caller instead of an unbounded queue;
* a small bounded pool of read-only connections with short read transactions;
* foreign-key enforcement, WAL (or an explicit tested rollback-journal
  fallback), ``synchronous=FULL`` and a busy timeout verified on every
  connection;
* a versioned migration ledger whose checksum is revalidated on every open;
* owner/tenant scoping where a foreign record is indistinguishable from an
  absent one.

What this module deliberately does not claim
--------------------------------------------
* It is not the runtime default yet; activation is a separate unit.
* It does not implement run state transitions, the durable effect journal,
  request/receipt settlement, detailed crash recovery, the emergency disk
  reserve, FTS5 search, retention, or artifact storage.
* It cannot encrypt the database file; OS ACLs and disk encryption remain host
  responsibilities.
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
import sqlite3
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeVar, cast
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, StorageConflictError, StorageError
from yantra.core.events import ExecutionEvent, deserialize_event, serialize_event
from yantra.core.identity import Principal
from yantra.core.messages import Message
from yantra.storage.base import SessionRecord

SCHEMA_VERSION: Final = 1
DEFAULT_WRITER_CAPACITY: Final = 128
DEFAULT_READER_POOL_SIZE: Final = 4
MAX_READER_POOL_SIZE: Final = 4
BUSY_TIMEOUT_MS: Final = 2000
_WAL_AUTOCHECKPOINT_PAGES: Final = 1000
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

_SCHEMA_CHECKSUM: Final = hashlib.sha256(
    "\n".join(statement.strip() for statement in _SCHEMA_STATEMENTS).encode("utf-8")
).hexdigest()

_REQUIRED_TABLES: Final[frozenset[str]] = frozenset(
    {"yantra_schema_migration", "sessions", "runs", "messages", "events"}
)

_MIGRATION_CHECKSUMS: Final[Mapping[int, str]] = {SCHEMA_VERSION: _SCHEMA_CHECKSUM}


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
    writer_capacity: int
    reader_pool_size: int
    schema_version: int
    lock_probe_verified: bool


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


def _verify_ledger(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
    ).fetchall()
    applied = [(int(row[0]), str(row[1])) for row in rows]
    if not applied:
        raise SQLiteInitializationError("schema migration ledger is empty")
    if any(version > SCHEMA_VERSION for version, _checksum in applied):
        raise SQLiteInitializationError("database schema version is not supported")
    expected_versions = sorted(_MIGRATION_CHECKSUMS)
    if [version for version, _checksum in applied] != expected_versions:
        raise SQLiteInitializationError("schema migration ledger is incomplete")
    for version, checksum in applied:
        if _MIGRATION_CHECKSUMS[version] != checksum:
            raise SQLiteInitializationError("schema migration checksum mismatch")


def _initialize_schema(connection: sqlite3.Connection) -> None:
    """Create the initial schema or fail closed on an unknown database."""
    try:
        connection.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error as exc:
        raise _translate_exception(exc) from exc
    try:
        tables = _user_table_names(connection)
        if not tables:
            for statement in _SCHEMA_STATEMENTS:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO yantra_schema_migration (version, checksum, applied_at) "
                "VALUES (?, ?, ?)",
                (SCHEMA_VERSION, _SCHEMA_CHECKSUM, datetime.now(UTC).isoformat()),
            )
        elif "yantra_schema_migration" not in tables:
            raise SQLiteInitializationError("database is not initialized by this adapter")
        else:
            _verify_ledger(connection)
        missing = _REQUIRED_TABLES - _user_table_names(connection)
        if missing:
            raise SQLiteInitializationError("database schema is incomplete")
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


def _append_event(
    principal: Principal,
    event: ExecutionEvent,
    connection: sqlite3.Connection,
) -> None:
    payload = serialize_event(event)
    with _write_transaction(connection):
        _require_scope(connection, event.session_id, principal.owner_id, principal.tenant_id)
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


class _WriterThread:
    """The single connection and thread allowed to mutate the database."""

    def __init__(
        self,
        path: str,
        loop: asyncio.AbstractEventLoop,
        capacity: int,
        journal_mode: str,
        release_slot: Callable[[], None],
    ) -> None:
        self._path = path
        self._loop = loop
        self._journal_mode = journal_mode
        self._release_slot = release_slot
        self._queue: queue.Queue[_Command[Any] | _Shutdown] = queue.Queue(maxsize=capacity)
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._connection: sqlite3.Connection | None = None
        self._started = False
        self._thread = threading.Thread(target=self._run, name="yantra-sqlite-writer", daemon=True)

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        self._started = True
        self._thread.start()
        if not self._ready.wait(timeout=_STARTUP_TIMEOUT_SECONDS):
            raise SQLiteInitializationError("sqlite writer did not start")
        if self._startup_error is not None:
            raise _translate_exception(self._startup_error)

    def enqueue(self, command: _Command[Any]) -> None:
        try:
            self._queue.put_nowait(command)
        except queue.Full as exc:
            raise SQLiteStorageError("sqlite writer queue is full") from exc

    def stop(self) -> None:
        if not self._started:
            return
        try:
            self._queue.put_nowait(_Shutdown())
        except queue.Full:
            return
        self._thread.join(timeout=_SHUTDOWN_TIMEOUT_SECONDS)

    def _run(self) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = _open_connection(self._path)
            _configure_writer_connection(connection, self._journal_mode)
            self._connection = connection
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
            _close_quietly(connection)
            return
        self._ready.set()
        shutdown = False
        try:
            while True:
                message = self._queue.get()
                if isinstance(message, _Shutdown):
                    shutdown = True
                    _checkpoint(connection)
                    return
                self._run_command(connection, message)
        finally:
            if not shutdown:
                self._fail_pending()
            self._connection = None
            _close_quietly(connection)

    def _run_command(self, connection: sqlite3.Connection, command: _Command[Any]) -> None:
        if command.future.cancelled():
            _schedule(command.loop, _release_only, self._release_slot)
            return
        try:
            result = command.operation(connection)
        except BaseException as exc:
            error = _translate_exception(exc)
            _schedule(command.loop, _complete, command.future, None, error, self._release_slot)
        else:
            _schedule(command.loop, _complete, command.future, result, None, self._release_slot)

    def _fail_pending(self) -> None:
        error = SQLiteStorageError("sqlite writer stopped before the operation completed")
        while True:
            try:
                message = self._queue.get_nowait()
            except queue.Empty:
                return
            if isinstance(message, _Command):
                _schedule(message.loop, _complete, message.future, None, error, self._release_slot)


class _ReaderThread:
    """One read-only connection served by its own thread."""

    def __init__(
        self,
        name: str,
        path: str,
        journal_mode: str,
        commands: queue.Queue[_Command[Any] | _Shutdown],
        release_slot: Callable[[], None],
        ready: threading.Event,
        errors: list[BaseException],
        errors_lock: threading.Lock,
    ) -> None:
        self._name = name
        self._path = path
        self._journal_mode = journal_mode
        self._commands = commands
        self._release_slot = release_slot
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
            _schedule(command.loop, _release_only, self._release_slot)
            return
        try:
            result = command.operation(connection)
        except BaseException as exc:
            error = _translate_exception(exc)
            _schedule(command.loop, _complete, command.future, None, error, self._release_slot)
        else:
            _schedule(command.loop, _complete, command.future, result, None, self._release_slot)

    def _fail_pending(self) -> None:
        error = SQLiteStorageError("sqlite reader stopped before the operation completed")
        while True:
            try:
                message = self._commands.get_nowait()
            except queue.Empty:
                return
            if isinstance(message, _Command):
                _schedule(message.loop, _complete, message.future, None, error, self._release_slot)


class _ReaderPool:
    """A fixed number of reader threads sharing one bounded command queue."""

    def __init__(
        self,
        path: str,
        journal_mode: str,
        size: int,
        release_slot: Callable[[], None],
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
                release_slot=release_slot,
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
    ) -> None:
        self.path = Path(path)
        self.guarantees = guarantees
        self._loop = loop
        self._writer_capacity = writer_capacity
        self._reader_pool_size = reader_pool_size
        self._write_slots = asyncio.Semaphore(writer_capacity)
        self._read_slots = asyncio.Semaphore(reader_pool_size)
        self._close_task: asyncio.Task[None] | None = None
        self._closing = False
        self._closed = False
        self._writer = _WriterThread(
            path=path,
            loop=loop,
            capacity=writer_capacity,
            journal_mode=journal_mode,
            release_slot=self._write_slots.release,
        )
        self._readers = _ReaderPool(
            path=path,
            journal_mode=journal_mode,
            size=reader_pool_size,
            release_slot=self._read_slots.release,
        )

    @property
    def closed(self) -> bool:
        return self._closed or self._closing

    @property
    def pending_writes(self) -> int:
        return self._writer.pending

    def start(self) -> None:
        self._writer.start()
        try:
            self._readers.start()
        except BaseException:
            self._writer.stop()
            raise

    def stop_blocking(self) -> None:
        self._readers.stop()
        self._writer.stop()

    async def close(self) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._finish_close())
        await asyncio.shield(self._close_task)

    async def _finish_close(self) -> None:
        await self._drain(self._write_slots, self._writer_capacity)
        await self._drain(self._read_slots, self._reader_pool_size)
        await asyncio.to_thread(self.stop_blocking)
        self._closed = True

    async def _drain(self, slots: asyncio.Semaphore, capacity: int) -> None:
        for _ in range(capacity):
            await slots.acquire()
        for _ in range(capacity):
            slots.release()

    async def submit_write(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        if self.closed:
            raise SQLiteClosedError("sqlite storage is closed")
        await self._write_slots.acquire()
        if self.closed:
            self._write_slots.release()
            raise SQLiteClosedError("sqlite storage is closed")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_ResultT] = loop.create_future()
        command: _Command[_ResultT] = _Command(operation=operation, future=future, loop=loop)
        self._writer.enqueue(cast("_Command[Any]", command))
        return await future

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        if self.closed:
            raise SQLiteClosedError("sqlite storage is closed")
        await self._read_slots.acquire()
        if self.closed:
            self._read_slots.release()
            raise SQLiteClosedError("sqlite storage is closed")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[_ResultT] = loop.create_future()
        command: _Command[_ResultT] = _Command(operation=operation, future=future, loop=loop)
        self._readers.enqueue(cast("_Command[Any]", command))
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
    ) -> SQLiteStorage:
        """Open or initialize a durable local database without blocking the loop.

        The caller must provide a local file path whose parent directory
        already exists. WAL is required unless `allow_rollback_journal` is set,
        in which case a verified rollback journal is accepted with a single
        reader connection.
        """
        if writer_capacity < 1:
            raise ValueError("writer_capacity must be at least 1")
        if reader_pool_size < 1:
            raise ValueError("reader_pool_size must be at least 1")
        effective_readers = min(reader_pool_size, MAX_READER_POOL_SIZE)
        loop = asyncio.get_running_loop()
        startup = asyncio.create_task(
            asyncio.to_thread(
                _initialize_engine,
                Path(path),
                loop,
                writer_capacity,
                effective_readers,
                allow_rollback_journal,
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
        """Return the bounded number of in-flight write commands."""
        return self._engine.guarantees.writer_capacity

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


def _initialize_engine(
    path: Path,
    loop: asyncio.AbstractEventLoop,
    writer_capacity: int,
    reader_pool_size: int,
    allow_rollback_journal: bool,
) -> _SQLiteEngine:
    database_path = _validated_database_path(path)
    setup: sqlite3.Connection | None = None
    try:
        setup = _open_connection(database_path)
        _configure_connection(setup, synchronous_full=True)
        journal_mode = _activate_journal_mode(setup, allow_rollback_journal)
        setup.execute(f"PRAGMA wal_autocheckpoint = {_WAL_AUTOCHECKPOINT_PAGES}")
        _initialize_schema(setup)
        if not _verify_locking(database_path):
            raise SQLiteInitializationError("filesystem locking could not be verified")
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
    guarantees = SQLiteGuarantees(
        sqlite_version=sqlite_version,
        journal_mode=journal_mode,
        synchronous=synchronous,
        foreign_keys=True,
        busy_timeout_ms=BUSY_TIMEOUT_MS,
        wal_autocheckpoint_pages=wal_autocheckpoint,
        writer_capacity=writer_capacity,
        reader_pool_size=effective_readers,
        schema_version=SCHEMA_VERSION,
        lock_probe_verified=True,
    )
    engine = _SQLiteEngine(
        path=database_path,
        loop=loop,
        writer_capacity=writer_capacity,
        reader_pool_size=effective_readers,
        journal_mode=journal_mode,
        guarantees=guarantees,
    )
    try:
        engine.start()
    except BaseException:
        engine.stop_blocking()
        raise
    return engine


__all__ = [
    "BoundSQLiteStorage",
    "SQLiteBusyError",
    "SQLiteClosedError",
    "SQLiteCorruptError",
    "SQLiteFullError",
    "SQLiteGuarantees",
    "SQLiteInitializationError",
    "SQLiteIntegrityError",
    "SQLiteIntegrityReport",
    "SQLiteStorage",
    "SQLiteStorageError",
]
