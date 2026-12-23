"""Verified pre-migration snapshot gate for the SQLite migration ledger.

Every fixture is a temporary local SQLite database under ``tmp_path``. The
tests pin dream_build.md 12.2 and 12.8 for the durable adapter: an existing
database whose ledger is older than this adapter must be snapshotted through
the SQLite backup API and validated before the first migration statement runs,
the snapshot must be the committed pre-migration state, a failed or unverified
snapshot must abort the upgrade with the old ledger intact and readable, and a
fresh or already current database must not grow a redundant backup. No
workspace database, external effect or credential is used.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import threading
from collections.abc import AsyncGenerator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra import hostfs
from yantra.core.events import (
    ExecutionEvent,
    RunCreatedEvent,
    RunStartedEvent,
    serialize_event,
)
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite as sqlite_module
from yantra.storage import sqlite_backup as backup_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import SQLiteInitializationError, SQLiteStorage, SQLiteStorageError
from yantra.storage.sqlite_backup import (
    SQLiteBackupDestinationError,
    SQLiteBackupVerificationError,
    verify_snapshot,
)

OCCURRED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
_BACKUP_GLOB = "*.pre-migration-v1-*.bak"
_STAGING_GLOB = ".yantra-sqlite-backup-*"
_V2_TABLES = {"run_state", "checkpoints", "transition_receipts"}


def _principal() -> Principal:
    owner = uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=owner,
        instance_id=uuid4(),
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


def _message(text: str) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def _text(message: Message) -> str:
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


def _v1_events(session_id: UUID, run_id: UUID) -> tuple[ExecutionEvent, ...]:
    return (
        RunCreatedEvent(
            session_id=session_id,
            run_id=run_id,
            sequence=1,
            occurred_at=OCCURRED_AT,
            agent_id="test.agent",
        ),
        RunStartedEvent(
            session_id=session_id,
            run_id=run_id,
            sequence=2,
            occurred_at=OCCURRED_AT,
        ),
    )


def _write_v1_database(
    path: Path,
    *,
    principal: Principal,
    session: SessionRecord,
    message: Message,
    run_id: UUID,
    events: tuple[ExecutionEvent, ...],
) -> None:
    """Create a valid migration-1 database using only the frozen v1 statements."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN EXCLUSIVE")
        for statement in sqlite_module._SCHEMA_STATEMENTS:  # pyright: ignore[reportPrivateUsage]
            connection.execute(statement)
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (1, ?, ?)",
            (
                sqlite_module._SCHEMA_CHECKSUM,  # pyright: ignore[reportPrivateUsage]
                datetime.now(UTC).isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(session.session_id),
                str(principal.owner_id),
                str(principal.tenant_id),
                session.created_at.isoformat(),
                session.model_dump_json(),
            ),
        )
        connection.execute(
            "INSERT INTO runs (run_id, session_id) VALUES (?, ?)",
            (str(run_id), str(session.session_id)),
        )
        connection.execute(
            "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
            "VALUES (?, ?, ?, ?)",
            (str(session.session_id), 1, str(message.message_id), message.to_json()),
        )
        for event in events:
            connection.execute(
                "INSERT INTO events (event_id, session_id, run_id, sequence, event_type, "
                "payload_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(event.event_id),
                    str(event.session_id),
                    str(event.run_id),
                    event.sequence,
                    event.event_type,
                    serialize_event(event),
                ),
            )
        connection.execute("COMMIT")
    finally:
        connection.close()


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
    finally:
        connection.close()
    return [(int(row[0]), str(row[1])) for row in rows]


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


def _event_rows(path: Path) -> list[tuple[str, int]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT event_id, sequence FROM events ORDER BY ordinal"
        ).fetchall()
    finally:
        connection.close()
    return [(str(row[0]), int(row[1])) for row in rows]


def _message_texts(path: Path) -> list[str]:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT payload_json FROM messages ORDER BY ordinal").fetchall()
    finally:
        connection.close()
    return [_text(Message.from_json(str(row[0]))) for row in rows]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _backups(directory: Path) -> list[Path]:
    return sorted(directory.glob(_BACKUP_GLOB))


def _assert_no_staging_leftovers(directory: Path) -> None:
    assert list(directory.glob(_STAGING_GLOB)) == []


@asynccontextmanager
async def _opened_storage(
    path: Path, principal: Principal, **options: object
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(path, principal=principal, **options)  # type: ignore[arg-type]
    try:
        yield storage
    finally:
        await storage.close()


async def _open_and_close(path: Path, principal: Principal | None = None) -> None:
    storage = await SQLiteStorage.open(path, principal=principal or _principal())
    await storage.close()


# ---------------------------------------------------------------------------
# Successful upgrade: snapshot identity, order and verification
# ---------------------------------------------------------------------------


async def test_v1_upgrade_takes_a_verified_pre_migration_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    principal = _principal()
    session = SessionRecord(metadata={"label": "pre-migration"})
    message = _message("keep me")
    run_id = uuid4()
    events = _v1_events(session.session_id, run_id)
    _write_v1_database(
        path,
        principal=principal,
        session=session,
        message=message,
        run_id=run_id,
        events=events,
    )
    assert _ledger(path) == [(1, sqlite_module._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    expected_events = [(str(event.event_id), event.sequence) for event in events]
    pre_migration_sha = _sha256(path)

    async with _opened_storage(path, principal) as storage:
        assert storage.guarantees.schema_version == sqlite_module.SCHEMA_VERSION
        assert storage.guarantees.journal_mode == "wal"
        assert _ledger(path)[-1][0] == sqlite_module.SCHEMA_VERSION
        assert await storage.get_session(session.session_id) == session
        assert [_text(item) for item in await storage.list_messages(session.session_id)] == [
            "keep me"
        ]
        assert [
            (str(event.event_id), event.sequence)
            for event in await storage.list_events(session.session_id, run_id=run_id)
        ] == expected_events

    # Exactly one pre-migration snapshot was published beside the database.
    backups = _backups(tmp_path)
    assert len(backups) == 1
    snapshot_path = backups[0]
    assert hostfs.stat(snapshot_path).st_mode & 0o777 == 0o600
    assert not any(
        os.path.lexists(snapshot_path.with_name(snapshot_path.name + suffix))
        for suffix in ("-wal", "-shm", "-journal")
    )

    # It is the committed pre-migration state: v1 ledger, v1 tables only, the
    # original rows in the original order, and a different file from the live
    # (now v2) database.
    report = await asyncio.to_thread(verify_snapshot, snapshot_path, expected_schema_version=1)
    assert report.ok is True
    assert report.schema_version == 1
    assert (report.session_count, report.run_count, report.message_count, report.event_count) == (
        1,
        1,
        1,
        2,
    )
    assert _event_rows(snapshot_path) == expected_events
    assert _message_texts(snapshot_path) == ["keep me"]
    assert _ledger(snapshot_path) == [(1, sqlite_module._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    assert _tables(snapshot_path).isdisjoint(_V2_TABLES)
    assert _sha256(snapshot_path) != pre_migration_sha
    assert _sha256(snapshot_path) != _sha256(path)
    _assert_no_staging_leftovers(tmp_path)


# ---------------------------------------------------------------------------
# Failed or unverified snapshot: no upgrade, old ledger intact
# ---------------------------------------------------------------------------


async def test_corrupt_snapshot_prevents_the_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "v1.db"
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    events = _v1_events(session.session_id, run_id)
    _write_v1_database(
        path,
        principal=principal,
        session=session,
        message=_message("survives"),
        run_id=run_id,
        events=events,
    )
    pre_migration_sha = _sha256(path)
    expected_events = [(str(event.event_id), event.sequence) for event in events]

    real_validate = backup_module._validate_snapshot  # pyright: ignore[reportPrivateUsage]

    def corrupt_then_validate(staged: Path, expected: int | None) -> object:
        # Simulate a snapshot whose bytes cannot be verified: the real
        # validation code must reject it before any migration statement runs.
        staged.write_bytes(b"not a sqlite database" * 64)
        return real_validate(staged, expected)

    monkeypatch.setattr(backup_module, "_validate_snapshot", corrupt_then_validate)

    with pytest.raises(SQLiteBackupVerificationError):
        await SQLiteStorage.open(path, principal=principal)

    # The old ledger is unchanged and independently readable. The journal-mode
    # conversion of the open attempt is not a migration; the ledger, the table
    # set and every row are untouched.
    assert _ledger(path) == [(1, sqlite_module._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    assert _tables(path).isdisjoint(_V2_TABLES)
    assert _event_rows(path) == expected_events
    assert _message_texts(path) == ["survives"]
    assert _sha256(path) != pre_migration_sha
    # Nothing unverified was published and no staging file was left behind.
    assert _backups(tmp_path) == []
    _assert_no_staging_leftovers(tmp_path)


async def test_unwritable_snapshot_destination_fails_closed(
    tmp_path: Path, share_with_others
) -> None:
    path = tmp_path / "v1.db"
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    _write_v1_database(
        path,
        principal=principal,
        session=session,
        message=_message("survives"),
        run_id=run_id,
        events=_v1_events(session.session_id, run_id),
    )
    directory = tmp_path / "shared"
    directory.mkdir()
    share_with_others(directory, write=True)
    shared_path = directory / "v1.db"
    shared_path.write_bytes(path.read_bytes())
    with pytest.raises(SQLiteBackupDestinationError):
        await SQLiteStorage.open(shared_path, principal=principal)
    assert _ledger(shared_path) == [(1, sqlite_module._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    assert _tables(shared_path).isdisjoint(_V2_TABLES)
    assert _backups(directory) == []


# ---------------------------------------------------------------------------
# No unnecessary snapshot
# ---------------------------------------------------------------------------


async def test_unverified_locking_refuses_schema_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "unverified.db"
    monkeypatch.setattr(sqlite_module, "_verify_locking", lambda _path: False)

    with pytest.raises(SQLiteInitializationError, match="filesystem locking"):
        await SQLiteStorage.open(path, principal=_principal())

    assert _tables(path) == set()
    assert _backups(tmp_path) == []


async def test_fresh_and_current_databases_get_no_migration_snapshot(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh.db"
    await _open_and_close(fresh)
    assert _backups(tmp_path) == []
    _assert_no_staging_leftovers(tmp_path)

    # Reopening an already current ledger is not a migration.
    await _open_and_close(fresh)
    assert _backups(tmp_path) == []
    assert _ledger(fresh) == [
        (1, sqlite_module._SCHEMA_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (2, sqlite_module._MIGRATION_2_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (3, sqlite_module._MIGRATION_3_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (4, sqlite_module._MIGRATION_4_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (5, sqlite_module._MIGRATION_5_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (6, sqlite_module._MIGRATION_6_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (7, sqlite_module._MIGRATION_7_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
    ]
    _assert_no_staging_leftovers(tmp_path)


# ---------------------------------------------------------------------------
# Concurrency and rollback-journal fallback
# ---------------------------------------------------------------------------


def test_concurrent_opens_serialize_to_one_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "v1.db"
    owner = _principal()
    session = SessionRecord()
    run_id = uuid4()
    events = _v1_events(session.session_id, run_id)
    _write_v1_database(
        path,
        principal=owner,
        session=session,
        message=_message("race"),
        run_id=run_id,
        events=events,
    )
    barrier = threading.Barrier(2)

    def attempt() -> None:
        barrier.wait(timeout=5)
        asyncio.run(_open_and_close(path, owner))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        failures = [error for future in futures for error in [future.exception()] if error]

    # The migration writer is exclusive: at most one attempt may lose the
    # bounded busy timeout, and a loser must be a typed storage failure rather
    # than a partial upgrade.
    assert all(isinstance(error, SQLiteStorageError) for error in failures)
    backups = _backups(tmp_path)
    assert len(backups) == 1
    assert _ledger(path) == [
        (1, sqlite_module._SCHEMA_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (2, sqlite_module._MIGRATION_2_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (3, sqlite_module._MIGRATION_3_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (4, sqlite_module._MIGRATION_4_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (5, sqlite_module._MIGRATION_5_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (6, sqlite_module._MIGRATION_6_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        (7, sqlite_module._MIGRATION_7_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
    ]
    assert _event_rows(path) == [(str(event.event_id), event.sequence) for event in events]
    report = verify_snapshot(backups[0], expected_schema_version=1)
    assert report.ok is True
    assert _event_rows(backups[0]) == [(str(event.event_id), event.sequence) for event in events]
    _assert_no_staging_leftovers(tmp_path)


async def test_rollback_journal_migration_snapshots_before_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "v1.db"
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    events = _v1_events(session.session_id, run_id)
    _write_v1_database(
        path,
        principal=principal,
        session=session,
        message=_message("rollback"),
        run_id=run_id,
        events=events,
    )

    def force_rollback_journal(connection: sqlite3.Connection, allow_rollback: bool) -> str:
        # This host supports WAL, so force the tested fallback path explicitly.
        assert allow_rollback is True
        connection.execute("PRAGMA journal_mode = DELETE")
        row = connection.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row is not None else ""

    monkeypatch.setattr(sqlite_module, "_activate_journal_mode", force_rollback_journal)

    async with _opened_storage(path, principal, allow_rollback_journal=True) as storage:
        assert storage.guarantees.journal_mode == "delete"
        assert storage.guarantees.schema_version == sqlite_module.SCHEMA_VERSION
        assert [
            (str(event.event_id), event.sequence)
            for event in await storage.list_events(session.session_id, run_id=run_id)
        ] == [(str(event.event_id), event.sequence) for event in events]

    backups = _backups(tmp_path)
    assert len(backups) == 1
    report = await asyncio.to_thread(verify_snapshot, backups[0], expected_schema_version=1)
    assert report.ok is True
    assert _tables(backups[0]).isdisjoint(_V2_TABLES)
    _assert_no_staging_leftovers(tmp_path)
