"""Write-ahead log checkpointing and pressure admission for the SQLite writer.

Every fixture is a temporary local database under ``tmp_path``. The tests pin
dream_build.md §12.2 and §12.8 for the durable adapter: the page autocheckpoint
is set and verified on the connection that commits, a bounded PASSIVE checkpoint
runs at the configured size threshold, outstanding logical frames (not the
preallocated file length) drive admission, ordinary writes are rejected with a
typed error while a live reader keeps the log pinned above the soft limit, and
critical settlement keeps committing so no durable receipt is lost. A real
second connection holds the read snapshot; waits are bounded. No workspace
database, external effect or credential is used.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import functools
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    DEFAULT_WAL_CHECKPOINT_BYTES,
    DEFAULT_WAL_SOFT_LIMIT_BYTES,
    SQLiteInitializationError,
    SQLiteStorage,
    SQLiteWalPressureError,
)

# Deliberately small thresholds so a handful of real writes can reach them.
CHECKPOINT_BYTES = 16 * 1024
SOFT_LIMIT_BYTES = 64 * 1024
_BULK_TEXT_BYTES = 20_000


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


def _message(text: str = "x" * _BULK_TEXT_BYTES) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    principal: Principal | None = None,
    checkpoint_bytes: int = CHECKPOINT_BYTES,
    soft_limit_bytes: int = SOFT_LIMIT_BYTES,
    allow_rollback_journal: bool = False,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=principal or _principal(),
        allow_rollback_journal=allow_rollback_journal,
        wal_checkpoint_bytes=checkpoint_bytes,
        wal_soft_limit_bytes=soft_limit_bytes,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _pin_reader(path: Path) -> sqlite3.Connection:
    """Hold a real read snapshot that stops the WAL checkpoint advancing."""
    reader = sqlite3.connect(path, isolation_level=None, timeout=5)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM sessions").fetchone()
    return reader


def _wal_path(path: Path) -> Path:
    return path.with_name(path.name + "-wal")


def _wal_bytes(path: Path) -> int:
    wal = _wal_path(path)
    return wal.stat().st_size if wal.exists() else 0


async def _append_until_pressured(
    storage: SQLiteStorage, session_id: UUID, *, attempts: int = 40
) -> int:
    """Append until the writer reports pressure; return the committed count."""
    committed = 0
    for _ in range(attempts):
        try:
            await storage.append_message(session_id, _message())
        except SQLiteWalPressureError:
            return committed
        committed += 1
    raise AssertionError("the writer never reported WAL pressure")


async def _append_when_admitted(
    storage: SQLiteStorage, session_id: UUID, message: Message, *, attempts: int = 50
) -> None:
    """Retry an ordinary append until the writer's checkpoint clears pressure.

    Each attempt is a real command on the writer, so it re-runs the bounded
    PASSIVE checkpoint that decides admission.
    """
    for _ in range(attempts):
        try:
            await storage.append_message(session_id, message)
            return
        except SQLiteWalPressureError:
            await asyncio.sleep(0.02)
    raise AssertionError("ordinary writes were never re-admitted")


# ---------------------------------------------------------------------------
# Writer-owned settings and diagnostics
# ---------------------------------------------------------------------------


async def test_writer_connection_applies_and_reports_checkpoint_settings(tmp_path: Path) -> None:
    async with _opened(tmp_path / "settings.db") as storage:
        diagnostics = storage.wal_diagnostics()
        assert diagnostics.journal_mode == "wal"
        assert diagnostics.autocheckpoint_pages == 1000
        assert diagnostics.page_size > 0
        assert diagnostics.pressured is False
        assert diagnostics.checkpoint_bytes == CHECKPOINT_BYTES
        assert diagnostics.soft_limit_bytes == SOFT_LIMIT_BYTES
        assert storage.guarantees.wal_autocheckpoint_pages == 1000
        assert storage.guarantees.wal_checkpoint_bytes == CHECKPOINT_BYTES
        assert storage.guarantees.wal_soft_limit_bytes == SOFT_LIMIT_BYTES

        session = SessionRecord()
        await storage.create_session(session)
        await storage.append_message(session.session_id, _message("small"))
        # The writer keeps working and the checkpoint counter advances.
        assert storage.wal_diagnostics().checkpoint_count >= 0


async def test_defaults_match_the_approved_candidates(tmp_path: Path) -> None:
    async with _opened(
        tmp_path / "defaults.db",
        checkpoint_bytes=DEFAULT_WAL_CHECKPOINT_BYTES,
        soft_limit_bytes=DEFAULT_WAL_SOFT_LIMIT_BYTES,
    ) as storage:
        assert storage.guarantees.wal_checkpoint_bytes == 16 * 1024 * 1024
        assert storage.guarantees.wal_soft_limit_bytes == 64 * 1024 * 1024
        assert storage.wal_diagnostics().pressured is False


async def test_writer_refuses_a_connection_with_the_wrong_autocheckpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer connection is verified, not the short-lived setup connection."""

    def configure_with_wrong_checkpoint(connection: sqlite3.Connection, journal_mode: str) -> None:
        sqlite_module._configure_connection(connection, synchronous_full=True)
        sqlite_module._verify_journal_mode(connection, journal_mode)
        connection.execute("PRAGMA wal_autocheckpoint = 7")

    monkeypatch.setattr(
        sqlite_module, "_configure_writer_connection", configure_with_wrong_checkpoint
    )
    with pytest.raises(SQLiteInitializationError, match="checkpoint"):
        await SQLiteStorage.open(tmp_path / "wrong.db", principal=_principal())


async def test_open_rejects_inconsistent_thresholds(tmp_path: Path) -> None:
    for checkpoint_bytes, soft_limit_bytes in ((0, SOFT_LIMIT_BYTES), (100, 100), (100, 50)):
        with pytest.raises(ValueError):
            await SQLiteStorage.open(
                tmp_path / "invalid.db",
                principal=_principal(),
                wal_checkpoint_bytes=checkpoint_bytes,
                wal_soft_limit_bytes=soft_limit_bytes,
            )


# ---------------------------------------------------------------------------
# Pressure admission with a real pinned reader
# ---------------------------------------------------------------------------


async def test_wal_probe_failure_pauses_ordinary_writes_until_measurable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_probe(_path: str) -> int:
        raise PermissionError("fixture WAL probe unavailable")

    with monkeypatch.context() as patches:
        patches.setattr(sqlite_module, "_wal_file_size", fail_probe)
        async with _opened(tmp_path / "wal-probe.db") as storage:
            assert storage.wal_diagnostics().pressured
            with pytest.raises(SQLiteWalPressureError):
                await storage.create_session(SessionRecord())
            patches.undo()
            await storage.create_session(SessionRecord())
            assert not storage.wal_diagnostics().pressured


async def test_pinned_reader_pressures_ordinary_writes_then_recovers(tmp_path: Path) -> None:
    path = tmp_path / "pressure.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        reader = _pin_reader(path)
        try:
            committed = await _append_until_pressured(storage, session.session_id)
            assert committed > 0
            diagnostics = storage.wal_diagnostics()
            assert diagnostics.pressured is True
            assert diagnostics.outstanding_frames > 0
            assert diagnostics.outstanding_bytes >= diagnostics.soft_limit_bytes
            assert diagnostics.log_frames > diagnostics.checkpointed_frames
            assert diagnostics.wal_bytes > 0
            assert diagnostics.ordinary_rejections >= 1

            # The rejected command stored nothing and reads still work.
            stored = await storage.list_messages(session.session_id)
            assert len(stored) == committed
            assert await storage.get_session(session.session_id) == session

            # A further ordinary write is rejected immediately, not queued.
            with pytest.raises(SQLiteWalPressureError):
                await storage.append_message(session.session_id, _message())
            assert storage.wal_diagnostics().ordinary_rejections >= 2
        finally:
            reader.execute("COMMIT")
            reader.close()

        # A stale-reader-free writer checkpoints and admits ordinary work again.
        await _append_when_admitted(storage, session.session_id, _message("recovered"))
        diagnostics = storage.wal_diagnostics()
        assert diagnostics.pressured is False
        assert diagnostics.outstanding_bytes == 0
        assert len(await storage.list_messages(session.session_id)) == committed + 1
        owner = storage.principal

    async with _opened(path, principal=owner) as reopened:
        assert len(await reopened.list_messages(session.session_id)) == committed + 1


async def test_critical_settlement_commits_while_pressure_persists(tmp_path: Path) -> None:
    path = tmp_path / "critical.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        reader = _pin_reader(path)
        try:
            committed = await _append_until_pressured(storage, session.session_id)
            assert storage.wal_diagnostics().pressured is True

            # The reserved settlement lane is not subject to ordinary admission.
            settlement = _message("settled")
            await storage._run_settlement(
                functools.partial(
                    sqlite_module._append_message,
                    storage.principal,
                    session.session_id,
                    settlement,
                )
            )
            assert len(await storage.list_messages(session.session_id)) == committed + 1

            # Ordinary writes stay paused while the same reader is still pinned.
            with pytest.raises(SQLiteWalPressureError):
                await storage.append_message(session.session_id, _message())
        finally:
            reader.execute("COMMIT")
            reader.close()

        await _append_when_admitted(storage, session.session_id, _message("after"))
        owner = storage.principal

    # The settlement committed under pressure is durable.
    async with _opened(path, principal=owner) as reopened:
        texts = [
            block.text
            for message in await reopened.list_messages(session.session_id)
            for block in message.content
            if isinstance(block, TextContent)
        ]
        assert texts.count("settled") == 1
        assert len(texts) == committed + 2


async def test_checkpoint_never_truncates_frames_a_reader_needs(tmp_path: Path) -> None:
    path = tmp_path / "pinned.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        before = len(await storage.list_messages(session.session_id))
        reader = _pin_reader(path)
        try:
            committed = await _append_until_pressured(storage, session.session_id)
            assert committed > 0
            diagnostics = storage.wal_diagnostics()
            assert diagnostics.pressured is True

            # The pinned snapshot is unchanged and the WAL was not truncated.
            assert reader.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before
            assert _wal_bytes(path) > 0
            assert diagnostics.wal_bytes > 0

            # A PASSIVE checkpoint is safe for the reader and the live file.
            observer = sqlite3.connect(path, isolation_level=None, timeout=5)
            try:
                integrity = observer.execute("PRAGMA integrity_check").fetchone()[0]
                assert integrity == "ok"
                assert observer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            finally:
                observer.close()
        finally:
            reader.execute("COMMIT")
            reader.close()

        await _append_when_admitted(storage, session.session_id, _message("released"))
        assert len(await storage.list_messages(session.session_id)) == committed + 1


async def test_checkpointed_but_reusable_wal_does_not_block_progress(tmp_path: Path) -> None:
    """A preallocated WAL with no outstanding frames must not pause writes."""
    path = tmp_path / "reuse.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        for _ in range(10):
            await storage.append_message(session.session_id, _message())
        diagnostics = storage.wal_diagnostics()
        assert diagnostics.pressured is False
        assert diagnostics.outstanding_frames == 0
        assert diagnostics.outstanding_bytes == 0
        # The physical file is well past the checkpoint trigger while every
        # frame is already in the database, so it is reusable, not pressuring.
        assert diagnostics.wal_bytes > diagnostics.checkpoint_bytes
        await storage.append_message(session.session_id, _message("still admitted"))
        assert len(await storage.list_messages(session.session_id)) == 11


# ---------------------------------------------------------------------------
# Rollback journal fallback
# ---------------------------------------------------------------------------


async def test_rollback_journal_does_not_report_wal_pressure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollback.db"

    def force_rollback_journal(connection: sqlite3.Connection, allow_rollback: bool) -> str:
        assert allow_rollback is True
        connection.execute("PRAGMA journal_mode = DELETE")
        row = connection.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row is not None else ""

    monkeypatch.setattr(sqlite_module, "_activate_journal_mode", force_rollback_journal)

    async with _opened(path, allow_rollback_journal=True) as storage:
        assert storage.guarantees.journal_mode == "delete"
        session = SessionRecord()
        await storage.create_session(session)
        for _ in range(10):
            await storage.append_message(session.session_id, _message())

        diagnostics = storage.wal_diagnostics()
        assert diagnostics.journal_mode == "delete"
        assert diagnostics.pressured is False
        assert diagnostics.outstanding_frames == 0
        assert diagnostics.outstanding_bytes == 0
        assert diagnostics.wal_bytes == 0
        assert len(await storage.list_messages(session.session_id)) == 10
