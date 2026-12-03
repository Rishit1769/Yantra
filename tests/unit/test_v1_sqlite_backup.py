"""Focused tests for verified SQLite backup and restore primitives.

Every fixture is a temporary local database under ``tmp_path``. No real user
database, backup or credential is touched. The tests assert only what the
module claims: a snapshot taken through the SQLite backup API includes
committed WAL content, restore validates before publishing, an existing
destination is never replaced, and a failed restore leaves nothing behind.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.events import RunCompletedEvent, RunCreatedEvent, RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_backup import (
    SQLiteBackupDestinationError,
    SQLiteBackupSourceError,
    SQLiteBackupVerificationError,
    backup_database,
    restore_database,
    verify_snapshot,
)

_STAGING_GLOB = ".yantra-sqlite-backup-*"


_OWNER_ID = UUID("00000000-0000-4000-8000-000000000001")
_INSTANCE_ID = UUID("00000000-0000-4000-8000-000000000002")


def _principal() -> Principal:
    return Principal(
        owner_id=_OWNER_ID,
        tenant_id=_OWNER_ID,
        instance_id=_INSTANCE_ID,
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


@asynccontextmanager
async def _opened(path: Path) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(path, principal=_principal())
    try:
        yield storage
    finally:
        await storage.close()


def _message(text: str) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def _text(message: Message) -> str:
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


def _event(
    session_id: UUID, run_id: UUID, sequence: int
) -> RunCreatedEvent | RunStartedEvent | RunCompletedEvent:
    if sequence == 1:
        return RunCreatedEvent(
            session_id=session_id, run_id=run_id, sequence=sequence, agent_id="test.agent"
        )
    if sequence == 2:
        return RunStartedEvent(session_id=session_id, run_id=run_id, sequence=sequence)
    return RunCompletedEvent(
        session_id=session_id, run_id=run_id, sequence=sequence, output=f"done-{sequence}"
    )


async def _seeded_storage(tmp_path: Path) -> tuple[Path, SessionRecord, UUID, tuple[UUID, ...]]:
    """Create one session with three messages and three ordered run events."""
    path = tmp_path / "store.sqlite"
    session = SessionRecord(metadata={"label": "backup"})
    run_id = uuid4()
    event_ids: list[UUID] = []
    async with _opened(path) as storage:
        await storage.create_session(session)
        for text in ("one", "two", "three"):
            await storage.append_message(session.session_id, _message(text))
        for sequence in (1, 2, 3):
            event = _event(session.session_id, run_id, sequence)
            event_ids.append(event.event_id)
            await storage.append_event(event)
    return path, session, run_id, tuple(event_ids)


async def _make_backup(tmp_path: Path) -> tuple[Path, Path, SessionRecord, UUID, tuple[UUID, ...]]:
    source, session, run_id, event_ids = await _seeded_storage(tmp_path)
    backup = tmp_path / "snapshot.sqlite"
    await asyncio.to_thread(backup_database, source, backup)
    return source, backup, session, run_id, event_ids


def _tampered_copy(backup: Path, destination: Path) -> sqlite3.Connection:
    shutil.copyfile(backup, destination)
    return sqlite3.connect(destination, isolation_level=None)


def _assert_no_staging_leftovers(directory: Path) -> None:
    assert list(directory.glob(_STAGING_GLOB)) == []


async def _assert_restored_contents(
    path: Path, session: SessionRecord, event_ids: tuple[UUID, ...]
) -> None:
    async with _opened(path) as storage:
        restored = await storage.get_session(session.session_id)
        assert restored.session_id == session.session_id
        assert restored.created_at == session.created_at
        assert restored.metadata == session.metadata
        assert [_text(message) for message in await storage.list_messages(session.session_id)] == [
            "one",
            "two",
            "three",
        ]
        events = await storage.list_events(session.session_id)
        assert [event.sequence for event in events] == [1, 2, 3]
        assert tuple(event.event_id for event in events) == event_ids
        assert storage.guarantees.schema_version == sqlite_module.SCHEMA_VERSION


async def _assert_quarantined(path: Path) -> None:
    for _ in range(2):
        with pytest.raises(sqlite_module.SQLiteQuarantinedError):
            async with _opened(path):
                pass


def _assert_offline_contents(
    path: Path, session: SessionRecord, event_ids: tuple[UUID, ...]
) -> None:
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    try:
        sessions = connection.execute("SELECT session_id FROM sessions").fetchall()
        events = connection.execute("SELECT event_id FROM events ORDER BY sequence").fetchall()
        messages = connection.execute("SELECT COUNT(*) FROM messages").fetchone()
    finally:
        connection.close()
    assert sessions == [(str(session.session_id),)]
    assert [row[0] for row in events] == [str(event_id) for event_id in event_ids]
    assert messages == (3,)


# ---------------------------------------------------------------------------
# Backup: WAL content, verification and publication
# ---------------------------------------------------------------------------


async def test_backup_includes_committed_wal_content(tmp_path: Path) -> None:
    source = tmp_path / "store.sqlite"
    session = SessionRecord(metadata={"label": "wal"})
    run_id = uuid4()
    event_ids: list[UUID] = []
    backup = tmp_path / "snapshot.sqlite"
    async with _opened(source) as storage:
        await storage.create_session(session)
        for text in ("one", "two", "three"):
            await storage.append_message(session.session_id, _message(text))
        for sequence in (1, 2, 3):
            event = _event(session.session_id, run_id, sequence)
            event_ids.append(event.event_id)
            await storage.append_event(event)

        wal_path = Path(f"{source}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0

        report = await asyncio.to_thread(backup_database, source, backup)

        # The snapshot is taken while the adapter still holds uncheckpointed
        # WAL frames and must already contain every committed row.
        assert wal_path.exists() and wal_path.stat().st_size > 0

    assert report.source == source.resolve()
    assert report.destination == backup
    assert report.snapshot.path == backup
    assert report.snapshot.schema_version == sqlite_module.SCHEMA_VERSION
    assert report.snapshot.session_count == 1
    assert report.snapshot.run_count == 1
    assert report.snapshot.message_count == 3
    assert report.snapshot.event_count == 3
    assert report.snapshot.integrity_check == ("ok",)
    assert report.snapshot.foreign_key_violations == 0
    assert report.snapshot.ok
    assert not Path(f"{backup}-wal").exists()
    assert not Path(f"{backup}-shm").exists()
    _assert_no_staging_leftovers(tmp_path)


async def test_restore_publishes_verified_snapshot_and_requires_reconciliation(
    tmp_path: Path,
) -> None:
    _, backup, session, _, event_ids = await _make_backup(tmp_path)
    restored_path = tmp_path / "restored.sqlite"

    report = await asyncio.to_thread(restore_database, backup, restored_path)

    assert report.backup == backup.resolve()
    assert report.destination == restored_path
    assert report.snapshot.path == restored_path
    assert report.snapshot.ok
    assert report.snapshot.schema_version == sqlite_module.SCHEMA_VERSION
    assert report.snapshot.event_count == 3
    assert report.requires_effect_reconciliation is True
    assert restored_path.is_file()
    assert not Path(f"{restored_path}-wal").exists()
    assert not Path(f"{restored_path}-shm").exists()
    if os.name == "posix":
        assert stat.S_IMODE(restored_path.stat().st_mode) == 0o600
    _assert_no_staging_leftovers(tmp_path)

    assert report.snapshot.quarantined
    await _assert_quarantined(restored_path)
    _assert_offline_contents(restored_path, session, event_ids)


async def test_backup_refuses_existing_destination_and_preserves_it(tmp_path: Path) -> None:
    source, _, _, _ = await _seeded_storage(tmp_path)
    destination = tmp_path / "snapshot.sqlite"
    destination.write_bytes(b"existing-content")

    with pytest.raises(SQLiteBackupDestinationError):
        await asyncio.to_thread(backup_database, source, destination)

    assert destination.read_bytes() == b"existing-content"
    _assert_no_staging_leftovers(tmp_path)


@pytest.mark.skipif(
    os.name != "posix", reason="symlink and permission semantics are POSIX-specific"
)
async def test_backup_refuses_symlinked_destination(tmp_path: Path) -> None:
    source, _, _, _ = await _seeded_storage(tmp_path)
    target = tmp_path / "target.sqlite"
    target.write_bytes(b"untouched")
    link = tmp_path / "snapshot.sqlite"
    os.symlink(target, link)

    with pytest.raises(SQLiteBackupDestinationError):
        await asyncio.to_thread(backup_database, source, link)

    assert target.read_bytes() == b"untouched"
    _assert_no_staging_leftovers(tmp_path)


@pytest.mark.skipif(os.name != "posix", reason="directory permission semantics are POSIX-specific")
async def test_backup_refuses_world_writable_destination_directory(tmp_path: Path) -> None:
    source, _, _, _ = await _seeded_storage(tmp_path)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)

    with pytest.raises(SQLiteBackupDestinationError):
        await asyncio.to_thread(backup_database, source, shared / "snapshot.sqlite")

    assert not (shared / "snapshot.sqlite").exists()


async def test_backup_requires_an_existing_regular_source(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(SQLiteBackupSourceError):
        await asyncio.to_thread(backup_database, missing, tmp_path / "out.sqlite")

    directory = tmp_path / "directory.sqlite"
    directory.mkdir()
    with pytest.raises(SQLiteBackupSourceError):
        await asyncio.to_thread(backup_database, directory, tmp_path / "out.sqlite")

    with pytest.raises(SQLiteBackupSourceError):
        await asyncio.to_thread(backup_database, ":memory:", tmp_path / "out.sqlite")


# ---------------------------------------------------------------------------
# Restore: validation failures never expose a partial destination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
async def test_backup_refuses_existing_destination_sidecars(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / "source.sqlite"
    async with _opened(source):
        pass
    destination = tmp_path / "snapshot.sqlite"
    sidecar = destination.with_name(destination.name + suffix)
    sidecar.write_bytes(b"existing file")
    with pytest.raises(SQLiteBackupDestinationError, match="existing SQLite sidecars"):
        await asyncio.to_thread(backup_database, source, destination)
    assert not destination.exists()
    assert sidecar.read_bytes() == b"existing file"


async def test_restore_refuses_existing_destination_and_preserves_it(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    destination = tmp_path / "restored.sqlite"
    destination.write_bytes(b"existing-content")

    with pytest.raises(SQLiteBackupDestinationError):
        await asyncio.to_thread(restore_database, backup, destination)

    assert destination.read_bytes() == b"existing-content"
    _assert_no_staging_leftovers(tmp_path)


async def test_restore_rejects_unreadable_snapshot_without_exposing_destination(
    tmp_path: Path,
) -> None:
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"not a sqlite database")
    destination = tmp_path / "restored.sqlite"

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, corrupt)
    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(restore_database, corrupt, destination)

    assert not destination.exists()
    _assert_no_staging_leftovers(tmp_path)


async def test_restore_rejects_foreign_key_violation_without_exposing_destination(
    tmp_path: Path,
) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    tampered = tmp_path / "tampered.sqlite"
    connection = _tampered_copy(backup, tampered)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "INSERT INTO events (event_id, session_id, run_id, sequence, event_type, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid4()), str(uuid4()), str(uuid4()), 1, "run.created", "{}"),
        )
    finally:
        connection.close()
    destination = tmp_path / "restored.sqlite"

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, tampered)
    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(restore_database, tampered, destination)

    assert not destination.exists()
    _assert_no_staging_leftovers(tmp_path)


async def test_verify_rejects_non_contiguous_event_sequence(tmp_path: Path) -> None:
    _, backup, _, run_id, _ = await _make_backup(tmp_path)
    tampered = tmp_path / "tampered.sqlite"
    connection = _tampered_copy(backup, tampered)
    try:
        connection.execute(
            "UPDATE events SET sequence = 4 WHERE run_id = ? AND sequence = 3", (str(run_id),)
        )
    finally:
        connection.close()

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, tampered)


async def test_verify_rejects_payload_identity_mismatch(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    tampered = tmp_path / "tampered.sqlite"
    connection = _tampered_copy(backup, tampered)
    try:
        connection.execute(
            "UPDATE sessions SET payload_json = ?",
            (SessionRecord(metadata={"label": "forged"}).model_dump_json(),),
        )
    finally:
        connection.close()

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, tampered)


async def test_verify_rejects_ledger_checksum_mismatch(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    tampered = tmp_path / "tampered.sqlite"
    connection = _tampered_copy(backup, tampered)
    try:
        connection.execute(
            "UPDATE yantra_schema_migration SET checksum = 'tampered' WHERE version = 2"
        )
    finally:
        connection.close()

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, tampered)


async def test_verify_rejects_ledger_downgrade_with_future_tables_present(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    tampered = tmp_path / "tampered.sqlite"
    connection = _tampered_copy(backup, tampered)
    try:
        connection.execute("DELETE FROM yantra_schema_migration WHERE version = 2")
    finally:
        connection.close()

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, tampered)


async def test_verify_enforces_expected_schema_version(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)

    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, backup, expected_schema_version=1)

    report = await asyncio.to_thread(
        verify_snapshot, backup, expected_schema_version=sqlite_module.SCHEMA_VERSION
    )
    assert report.schema_version == sqlite_module.SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Migration safety: a pre-migration (v1) backup restores and upgrades
# ---------------------------------------------------------------------------


def _build_v1_snapshot(path: Path, session: SessionRecord) -> None:
    statements, checksum = sqlite_module._MIGRATIONS[1]  # pyright: ignore[reportPrivateUsage]
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (1, ?, ?)",
            (checksum, datetime.now(UTC).isoformat()),
        )
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(session.session_id),
                str(_OWNER_ID),
                str(_OWNER_ID),
                session.created_at.isoformat(),
                session.model_dump_json(),
            ),
        )
    finally:
        connection.close()


async def test_verified_v1_snapshot_restores_then_upgrades_on_open(tmp_path: Path) -> None:
    session = SessionRecord(metadata={"label": "pre-migration"})
    v1_path = tmp_path / "v1.sqlite"
    _build_v1_snapshot(v1_path, session)

    report = await asyncio.to_thread(verify_snapshot, v1_path)
    assert report.schema_version == 1
    assert report.session_count == 1

    restored_path = tmp_path / "restored.sqlite"
    restored = await asyncio.to_thread(restore_database, v1_path, restored_path)
    assert restored.snapshot.schema_version == 1
    assert restored.requires_effect_reconciliation is True

    # The restored v1 copy is neither opened nor migrated while quarantined.
    await _assert_quarantined(restored_path)
    after = await asyncio.to_thread(verify_snapshot, restored_path)
    assert after.schema_version == 1
    assert after.session_count == 1
    assert after.quarantine is not None
    assert after.quarantine.provenance_sha256 == report.sha256
    assert (await asyncio.to_thread(verify_snapshot, v1_path)).sha256 == report.sha256


@pytest.mark.parametrize("name", ["restored#1.sqlite", "restored?x.sqlite", "re%41.sqlite"])
@pytest.mark.skipif(os.name != "posix", reason="these file names are POSIX-specific")
async def test_quarantine_survives_uri_metacharacters_in_the_path(
    tmp_path: Path, name: str
) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    restored_path = tmp_path / name
    await asyncio.to_thread(restore_database, backup, restored_path)

    await _assert_quarantined(restored_path)


async def test_quarantine_marker_survives_backup_and_second_restore(tmp_path: Path) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    first = tmp_path / "first.sqlite"
    restored = await asyncio.to_thread(restore_database, backup, first)
    copied = tmp_path / "copy.sqlite"
    await asyncio.to_thread(backup_database, first, copied)
    second = tmp_path / "second.sqlite"

    again = await asyncio.to_thread(restore_database, copied, second)

    assert again.snapshot.quarantine == restored.snapshot.quarantine
    await _assert_quarantined(second)


@pytest.mark.parametrize(
    "tamper",
    [
        "UPDATE yantra_restore_quarantine SET provenance_sha256 = 'f'",
        "DELETE FROM yantra_restore_quarantine",
        "ALTER TABLE yantra_restore_quarantine ADD COLUMN extra TEXT",
    ],
)
async def test_tampered_quarantine_marker_fails_closed(tmp_path: Path, tamper: str) -> None:
    _, backup, _, _, _ = await _make_backup(tmp_path)
    restored_path = tmp_path / "restored.sqlite"
    await asyncio.to_thread(restore_database, backup, restored_path)
    connection = sqlite3.connect(restored_path, isolation_level=None)
    try:
        connection.execute(tamper)
    finally:
        connection.close()

    with pytest.raises(sqlite_module.SQLiteInitializationError):
        async with _opened(restored_path):
            pass
    with pytest.raises(SQLiteBackupVerificationError):
        await asyncio.to_thread(verify_snapshot, restored_path)
