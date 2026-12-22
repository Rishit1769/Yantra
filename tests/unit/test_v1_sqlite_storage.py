"""Focused tests for the durable SQLite session/message/event adapter.

Every fixture uses a temporary local database path. The tests assert only
controls this module actually provides: verified pragmas, the migration
ledger, owner-scoped reads, bounded writer behavior and truthful cancellation.
No real user database or credential is touched.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import RunCreatedEvent, RunStartedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    SQLiteClosedError,
    SQLiteInitializationError,
    SQLiteStorage,
    _activate_journal_mode,  # pyright: ignore[reportPrivateUsage]
)


def _principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    principal: Principal | None = None,
    **options: object,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=principal or _principal(),
        **options,  # type: ignore[arg-type]
    )
    try:
        yield storage
    finally:
        await storage.close()


def _message(text: str, *, metadata: dict[str, JsonValue] | None = None) -> Message:
    return Message(
        role=MessageRole.USER,
        content=(TextContent(text=text),),
        metadata=metadata or {},
    )


def _text(message: Message) -> str:
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


def _run_event(session_id: UUID, run_id: UUID, sequence: int) -> RunCreatedEvent | RunStartedEvent:
    if sequence == 1:
        return RunCreatedEvent(
            session_id=session_id,
            run_id=run_id,
            sequence=sequence,
            agent_id="test.agent",
        )
    return RunStartedEvent(session_id=session_id, run_id=run_id, sequence=sequence)


async def _wait_for(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition was not reached before the timeout")
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# Durability, migration and pragma evidence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_committed_data_survives_close_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "durable.db"
    principal = _principal()
    session = SessionRecord(metadata={"label": "durable"})
    run_id = uuid4()
    message = _message("hello")
    created = _run_event(session.session_id, run_id, 1)
    started = _run_event(session.session_id, run_id, 2)

    async with _opened(path, principal=principal) as storage:
        guarantees = storage.guarantees
        assert guarantees.sqlite_version
        assert guarantees.journal_mode == "wal"
        assert guarantees.synchronous == 2
        assert guarantees.foreign_keys is True
        assert guarantees.busy_timeout_ms == 2000
        assert guarantees.wal_autocheckpoint_pages == 1000
        # On-disk migration ledger: baseline v1, the additive transition
        # migration (v2), the additive effect-journal migration (v3), the
        # additive artifact metadata/lease migration (v4), the additive
        # durable retained-memory schema migration (v5) and the additive
        # covering keyword term-lookup index migration (v6) and the additive
        # durable schedule admission migration (v7). The shared
        # persistence protocol version is separate.
        assert guarantees.schema_version == 7
        assert guarantees.lock_probe_verified is True
        assert guarantees.writer_capacity == 128
        assert guarantees.reader_pool_size == 4

        await storage.create_session(session)
        await storage.append_message(session.session_id, message)
        await storage.append_event(created)
        await storage.append_event(started)

        probe = sqlite3.connect(path)
        try:
            row = probe.execute("PRAGMA journal_mode").fetchone()
            assert row is not None and str(row[0]).lower() == "wal"
        finally:
            probe.close()

    async with _opened(path, principal=principal) as reopened:
        assert await reopened.get_session(session.session_id) == session
        assert await reopened.list_messages(session.session_id) == (message,)
        assert await reopened.list_events(session.session_id) == (created, started)
        assert await reopened.list_events(session.session_id, run_id=run_id, after_sequence=1) == (
            started,
        )


@pytest.mark.asyncio
async def test_unmanaged_database_and_checksum_mismatch_fail_closed(tmp_path: Path) -> None:
    unmanaged = tmp_path / "unmanaged.db"
    connection = sqlite3.connect(unmanaged)
    try:
        connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="not initialized"):
        await SQLiteStorage.open(unmanaged, principal=_principal())

    managed = tmp_path / "managed.db"
    async with _opened(managed):
        pass
    connection = sqlite3.connect(managed)
    try:
        connection.execute("UPDATE yantra_schema_migration SET checksum = ?", ("0" * 64,))
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="checksum"):
        await SQLiteStorage.open(managed, principal=_principal())


@pytest.mark.asyncio
async def test_integrity_report_confirms_foreign_keys_and_structure(tmp_path: Path) -> None:
    async with _opened(tmp_path / "integrity.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        await storage.append_message(session.session_id, _message("checked"))
        report = await storage.check_integrity()
        assert report.quick_check == ("ok",)
        assert report.foreign_key_violations == 0
        assert report.ok is True


def test_unavailable_journal_mode_fails_closed() -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        with pytest.raises(SQLiteInitializationError, match="write-ahead logging"):
            _activate_journal_mode(connection, allow_rollback=False)
        with pytest.raises(SQLiteInitializationError, match="rollback journal"):
            _activate_journal_mode(connection, allow_rollback=True)
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Ownership privacy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_foreign_and_absent_sessions_are_indistinguishable(tmp_path: Path) -> None:
    path = tmp_path / "ownership.db"
    session = SessionRecord()
    run_id = uuid4()
    async with _opened(path, principal=_principal()) as storage:
        await storage.create_session(session)
        await storage.append_message(session.session_id, _message("owner"))
        await storage.append_event(_run_event(session.session_id, run_id, 1))
        foreign = storage.bind_principal(_principal())
        absent_id = uuid4()

        for session_id in (session.session_id, absent_id):
            expected = f"session {session_id} was not found"
            with pytest.raises(RecordNotFoundError) as read_error:
                await foreign.get_session(session_id)
            assert str(read_error.value) == expected
            with pytest.raises(RecordNotFoundError) as messages_error:
                await foreign.list_messages(session_id)
            assert str(messages_error.value) == expected
            with pytest.raises(RecordNotFoundError) as append_error:
                await foreign.append_message(session_id, _message("intruder"))
            assert str(append_error.value) == expected
            with pytest.raises(RecordNotFoundError) as events_error:
                await foreign.list_events(session_id)
            assert str(events_error.value) == expected
            with pytest.raises(RecordNotFoundError):
                await foreign.append_event(_run_event(session_id, uuid4(), 1))

        with pytest.raises(StorageConflictError, match="already exists"):
            await foreign.create_session(session)

        owner_messages = await storage.list_messages(session.session_id)
        assert [_text(message) for message in owner_messages] == ["owner"]


# ---------------------------------------------------------------------------
# Ordering, sequence and cursor semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_appends_preserve_count_and_run_sequences(tmp_path: Path) -> None:
    async with _opened(tmp_path / "concurrent.db", writer_capacity=8) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        texts = [f"message-{index}" for index in range(40)]
        await asyncio.gather(
            *(storage.append_message(session.session_id, _message(text)) for text in texts)
        )
        stored = await storage.list_messages(session.session_id)
        assert len(stored) == len(texts)
        assert sorted(_text(message) for message in stored) == sorted(texts)

        run_ids = [uuid4() for _ in range(4)]

        async def append_run(run_id: UUID) -> None:
            for sequence in range(1, 6):
                await storage.append_event(_run_event(session.session_id, run_id, sequence))

        await asyncio.gather(*(append_run(run_id) for run_id in run_ids))
        for run_id in run_ids:
            events = await storage.list_events(session.session_id, run_id=run_id)
            assert tuple(event.sequence for event in events) == (1, 2, 3, 4, 5)
        all_events = await storage.list_events(session.session_id)
        assert len(all_events) == 20
        for run_id in run_ids:
            assert [event.sequence for event in all_events if event.run_id == run_id] == [
                1,
                2,
                3,
                4,
                5,
            ]


@pytest.mark.asyncio
async def test_event_cursor_and_run_filters(tmp_path: Path) -> None:
    async with _opened(tmp_path / "cursor.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        events = [_run_event(session.session_id, run_id, sequence) for sequence in range(1, 5)]
        for event in events:
            await storage.append_event(event)

        assert await storage.list_events(session.session_id, after_sequence=2) == tuple(events[2:])
        assert await storage.list_events(session.session_id, after_sequence=4) == ()
        assert await storage.list_events(session.session_id, run_id=uuid4()) == ()
        with pytest.raises(ValueError, match="after_sequence"):
            await storage.list_events(session.session_id, after_sequence=-1)


@pytest.mark.asyncio
async def test_snapshots_do_not_share_mutable_payloads(tmp_path: Path) -> None:
    async with _opened(tmp_path / "snapshots.db") as storage:
        session = SessionRecord(metadata={"source": "original"})
        await storage.create_session(session)
        session.metadata["source"] = "changed by caller"

        message = _message("hello", metadata={"source": "original"})
        await storage.append_message(session.session_id, message)
        message.metadata["source"] = "changed by caller"

        run_id = uuid4()
        event = _run_event(session.session_id, run_id, 1)
        assert isinstance(event, RunCreatedEvent)
        event.metadata["source"] = "original"
        await storage.append_event(event)
        event.metadata["source"] = "changed by caller"

        assert await storage.get_session(session.session_id) == SessionRecord(
            session_id=session.session_id,
            created_at=session.created_at,
            metadata={"source": "original"},
        )

        stored_message = (await storage.list_messages(session.session_id))[0]
        stored_message.metadata["source"] = "changed by reader"
        assert (await storage.list_messages(session.session_id))[0].metadata["source"] == (
            "original"
        )

        stored_event = (await storage.list_events(session.session_id))[0]
        stored_event.metadata["source"] = "changed by reader"
        assert (await storage.list_events(session.session_id))[0].metadata["source"] == ("original")


# ---------------------------------------------------------------------------
# Conflict handling and transaction rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_event_append_rolls_back_run_and_sequence_state(tmp_path: Path) -> None:
    path = tmp_path / "rollback.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()

        with pytest.raises(StorageConflictError, match="expected event sequence 1"):
            await storage.append_event(_run_event(session.session_id, run_id, 2))

        probe = sqlite3.connect(path)
        try:
            assert (
                probe.execute(
                    "SELECT COUNT(*) FROM runs WHERE run_id = ?", (str(run_id),)
                ).fetchone()[0]
                == 0
            )
        finally:
            probe.close()

        first = _run_event(session.session_id, run_id, 1)
        await storage.append_event(first)

        duplicate = RunCreatedEvent(
            event_id=first.event_id,
            session_id=session.session_id,
            run_id=run_id,
            sequence=2,
            agent_id="test.agent",
        )
        with pytest.raises(StorageConflictError, match="already exists"):
            await storage.append_event(duplicate)

        second = _run_event(session.session_id, run_id, 2)
        await storage.append_event(second)
        assert await storage.list_events(session.session_id) == (first, second)

        with pytest.raises(StorageConflictError, match="multiple sessions"):
            other_session = SessionRecord()
            await storage.create_session(other_session)
            await storage.append_event(_run_event(other_session.session_id, run_id, 3))


# ---------------------------------------------------------------------------
# Bounded writer, backpressure and cancellation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bounded_writer_backpressure_and_truthful_cancellation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bounded.db"
    async with _opened(path, writer_capacity=2) as storage:
        assert storage.writer_capacity == 2
        session = SessionRecord()
        await storage.create_session(session)

        locker = sqlite3.connect(path, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            first = asyncio.create_task(
                storage.append_message(session.session_id, _message("first"))
            )
            second = asyncio.create_task(
                storage.append_message(session.session_id, _message("second"))
            )
            await _wait_for(lambda: storage.pending_writes == 1)
            third = asyncio.create_task(
                storage.append_message(session.session_id, _message("third"))
            )
            await asyncio.sleep(0.05)
            assert storage.pending_writes == 1
            assert storage.pending_writes <= storage.writer_capacity
            assert not third.done()
            second.cancel()
            third.cancel()
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        await first
        results = await asyncio.gather(second, third, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        await _wait_for(lambda: storage.pending_writes == 0)
        stored = await storage.list_messages(session.session_id)
        assert [_text(message) for message in stored] == ["first"]


# ---------------------------------------------------------------------------
# Lifecycle and argument validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closed_storage_rejects_operations_and_close_is_idempotent(
    tmp_path: Path,
) -> None:
    storage = await SQLiteStorage.open(tmp_path / "closed.db", principal=_principal())
    session = SessionRecord()
    await storage.create_session(session)
    await storage.close()
    assert storage.closed is True
    with pytest.raises(SQLiteClosedError):
        await storage.append_message(session.session_id, _message("late"))
    with pytest.raises(SQLiteClosedError):
        await storage.get_session(session.session_id)
    await storage.close()


@pytest.mark.asyncio
async def test_invalid_open_arguments_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(SQLiteInitializationError, match="local database file"):
        await SQLiteStorage.open(":memory:", principal=_principal())
    with pytest.raises(SQLiteInitializationError, match="directory does not exist"):
        await SQLiteStorage.open(tmp_path / "missing" / "store.db", principal=_principal())
    with pytest.raises(SQLiteInitializationError, match="regular file"):
        await SQLiteStorage.open(tmp_path, principal=_principal())
    with pytest.raises(ValueError, match="writer_capacity"):
        await SQLiteStorage.open(
            tmp_path / "capacity.db", principal=_principal(), writer_capacity=0
        )


@pytest.mark.asyncio
async def test_cancelled_open_closes_worker_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    resume = threading.Event()
    created = []
    initialize = sqlite._initialize_engine

    def paused_initialize(*args):
        started.set()
        assert resume.wait(2.0)
        engine = initialize(*args)
        created.append(engine)
        return engine

    monkeypatch.setattr(sqlite, "_initialize_engine", paused_initialize)
    opening = asyncio.create_task(
        SQLiteStorage.open(tmp_path / "cancel.db", principal=_principal())
    )
    try:
        assert await asyncio.to_thread(started.wait, 2.0)
        opening.cancel()
        await asyncio.sleep(0)
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(opening, 5.0)
    assert len(created) == 1 and created[0].closed


@pytest.mark.asyncio
async def test_cancelled_close_can_be_rejoined_while_writer_drains(tmp_path: Path) -> None:
    path = tmp_path / "cancel-close.db"
    storage = await SQLiteStorage.open(path, principal=_principal(), writer_capacity=2)
    session = SessionRecord()
    await storage.create_session(session)
    locker = sqlite3.connect(path, isolation_level=None)
    locker.execute("BEGIN IMMEDIATE")
    try:
        write = asyncio.create_task(storage.append_message(session.session_id, _message("queued")))
        await asyncio.sleep(0)
        closing = asyncio.create_task(storage.close())
        await _wait_for(lambda: storage.closed)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
    finally:
        locker.execute("ROLLBACK")
        locker.close()

    await write
    await asyncio.wait_for(storage.close(), 5.0)
