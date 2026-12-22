"""Atomic transition, migration and replay tests for the SQLite adapter.

Every fixture is a temporary local SQLite database. The tests pin dream_build.md
12.4, 12.7.1 and 13.1 for the durable adapter: one writer transaction commits
the run-state compare-and-set, the ordered event, the optional safe checkpoint
and the exact replay receipt together, or none of them. A v1-only database is
built directly from the immutable migration-1 statements (with a consistent
pre-migration backup) to prove the additive migration preserves identity and
event ordering. No workspace database, external effect or credential is used.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import ExecutionEvent, RunCreatedEvent, RunStartedEvent, serialize_event
from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.storage import sqlite
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    BoundSQLiteStorage,
    SQLiteInitializationError,
    SQLiteStorage,
)
from yantra.storage.transitions import (
    SUPPORTED_BACKEND_SCHEMA_VERSION,
    IdempotencyConflictError,
    PersistenceTransitionError,
    PersistenceTransitionPort,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

OCCURRED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
CHECKPOINT_DIGEST = "c" * 64


def _principal(*, owner_id: UUID | None = None) -> Principal:
    owner = owner_id or uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=owner,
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


def _checkpoint_for(
    *, run_id: UUID, state_version: int = 1, event_cursor: int = 1
) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=uuid4(),
        run_id=run_id,
        state_version=state_version,
        event_cursor=event_cursor,
        digest=CHECKPOINT_DIGEST,
        state_ref=f"artifact:sha256:{'d' * 64}",
    )


def _transition(
    view: SQLiteStorage | BoundSQLiteStorage,
    *,
    session_id: UUID,
    run_id: UUID,
    idempotency_key: str,
    sequence: int = 1,
    current_state: RunState = RunState.CREATED,
    next_state: RunState = RunState.READY,
    expected_version: int = 0,
    checkpoint: TransitionCheckpoint | None = None,
    event_id: UUID | None = None,
) -> TransitionRequest:
    return TransitionRequest.for_principal(
        view.principal,
        session_id=session_id,
        run_id=run_id,
        current_state=current_state,
        next_state=next_state,
        expected_version=expected_version,
        next_version=expected_version + 1,
        expected_event_sequence=sequence,
        event=RunStartedEvent(
            event_id=event_id or uuid4(),
            session_id=session_id,
            run_id=run_id,
            sequence=sequence,
            occurred_at=OCCURRED_AT,
        ),
        idempotency_key=idempotency_key,
        checkpoint=checkpoint,
    )


async def _wait_for(condition: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition was not reached before the timeout")
        await asyncio.sleep(0.01)


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
    finally:
        connection.close()
    return [(int(row[0]), str(row[1])) for row in rows]


def _table_names(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


def _write_v1_database(
    path: Path,
    *,
    principal: Principal,
    session: SessionRecord,
    run_id: UUID,
    events: tuple[ExecutionEvent, ...],
) -> None:
    """Create a valid migration-1 database using only the frozen v1 statements."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN EXCLUSIVE")
        for statement in sqlite._SCHEMA_STATEMENTS:  # pyright: ignore[reportPrivateUsage]
            connection.execute(statement)
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (1, ?, ?)",
            (
                sqlite._SCHEMA_CHECKSUM,  # pyright: ignore[reportPrivateUsage]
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


# ---------------------------------------------------------------------------
# Capabilities and the durable transition surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sqlite_reports_durable_atomic_transitions(tmp_path: Path) -> None:
    async with _opened(tmp_path / "capabilities.db") as storage:
        assert isinstance(storage, PersistenceTransitionPort)
        capabilities = await storage.capabilities()

        assert capabilities.durable
        assert capabilities.atomic_transitions
        assert capabilities.transitions_supported
        assert not capabilities.durable_effect_journal
        assert not capabilities.distributed_leases
        # Shared persistence protocol version, not the on-disk ledger version.
        assert capabilities.schema_version == SUPPORTED_BACKEND_SCHEMA_VERSION
        assert storage.guarantees.schema_version == sqlite.SCHEMA_VERSION  # pyright: ignore[reportPrivateUsage]
        assert storage.guarantees.schema_version == 7


@pytest.mark.asyncio
async def test_transition_commits_state_event_and_checkpoint_together(tmp_path: Path) -> None:
    path = tmp_path / "commit.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        safe_point = _checkpoint_for(run_id=run_id, state_version=1, event_cursor=1)
        request = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
            checkpoint=safe_point,
        )

        result = await storage.transition(request)

        assert isinstance(result, TransitionResult)
        assert not result.replayed
        assert result.state is RunState.READY
        assert result.version == 1
        assert result.event_sequence == 1
        assert result.request_digest == request.request_digest
        assert result.checkpoint_id == safe_point.checkpoint_id
        assert await storage.list_events(session.session_id, run_id=run_id) == (request.event,)
        assert await storage.get_checkpoint(session.session_id, safe_point.checkpoint_id) == (
            safe_point
        )

        probe = sqlite3.connect(path)
        try:
            assert probe.execute(
                "SELECT state, state_version FROM run_state WHERE run_id = ?",
                (str(run_id),),
            ).fetchone() == ("ready", 1)
            assert probe.execute("SELECT COUNT(*) FROM transition_receipts").fetchone()[0] == 1
        finally:
            probe.close()


# ---------------------------------------------------------------------------
# Compare-and-set, concurrency and replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_writers_from_one_expected_version_have_one_winner(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path / "winners.db", writer_capacity=8) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        requests = [
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key=f"transition:create:{index}",
            )
            for index in range(8)
        ]

        outcomes = await asyncio.gather(
            *(storage.transition(request) for request in requests), return_exceptions=True
        )

        winners = [outcome for outcome in outcomes if isinstance(outcome, TransitionResult)]
        conflicts = [outcome for outcome in outcomes if isinstance(outcome, StorageConflictError)]
        assert len(winners) == 1
        assert len(conflicts) == 7
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 1

        advanced = await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:start:1",
                sequence=2,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                expected_version=1,
            )
        )
        assert advanced.version == 2
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 2


@pytest.mark.asyncio
async def test_concurrent_duplicate_requests_commit_once_and_replay(tmp_path: Path) -> None:
    async with _opened(tmp_path / "duplicates.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        request = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )

        outcomes = await asyncio.gather(
            *(storage.transition(request) for _ in range(4)), return_exceptions=True
        )

        results = [outcome for outcome in outcomes if isinstance(outcome, TransitionResult)]
        assert len(results) == len(outcomes)
        assert sorted(result.replayed for result in results) == [False, True, True, True]
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_replay_with_same_key_and_digest_returns_the_original_result(tmp_path: Path) -> None:
    async with _opened(tmp_path / "replay.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        request = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )

        committed = await storage.transition(request)
        replayed = await storage.transition(request)

        assert replayed.replayed
        assert replayed.version == committed.version
        assert replayed.state == committed.state
        assert replayed.request_digest == committed.request_digest
        assert replayed.checkpoint_id == committed.checkpoint_id
        assert replayed.committed_at == committed.committed_at
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 1


@pytest.mark.asyncio
async def test_reused_key_with_changed_digest_conflicts_without_a_second_event(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path / "digest.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        original = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
        committed = await storage.transition(original)
        changed = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
            event_id=uuid4(),
        )
        assert changed.request_digest != committed.request_digest

        with pytest.raises(IdempotencyConflictError):
            await storage.transition(changed)

        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 1
        assert (await storage.transition(original)).replayed


@pytest.mark.asyncio
async def test_stale_version_conflict_leaves_state_untouched(tmp_path: Path) -> None:
    async with _opened(tmp_path / "stale.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:create:1",
            )
        )
        stale = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:2",
        )

        with pytest.raises(StorageConflictError, match="run state conflict"):
            await storage.transition(stale)

        advanced = await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:start:1",
                sequence=2,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                expected_version=1,
            )
        )
        assert advanced.version == 2
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 2


@pytest.mark.asyncio
async def test_cross_owner_transition_is_not_found_and_does_not_mutate(tmp_path: Path) -> None:
    path = tmp_path / "cross-owner.db"
    owner = _principal()
    async with _opened(path, principal=owner) as storage:
        foreign = storage.bind_principal(_principal())
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()

        foreign_request = _transition(
            foreign,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
        with pytest.raises(RecordNotFoundError):
            await foreign.transition(foreign_request)

        borrowed = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
        )
        with pytest.raises(PersistenceTransitionError):
            await foreign.transition(borrowed)

        committed = await storage.transition(borrowed)
        assert committed.version == 1
        assert await storage.list_events(session.session_id, run_id=run_id) == (borrowed.event,)
        with pytest.raises(RecordNotFoundError):
            await foreign.get_checkpoint(session.session_id, uuid4())

        probe = sqlite3.connect(path)
        try:
            assert probe.execute("SELECT COUNT(*) FROM transition_receipts").fetchone()[0] == 1
        finally:
            probe.close()


# ---------------------------------------------------------------------------
# Rollback of state, event, checkpoint and receipt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_event_sequence_rolls_back_state_checkpoint_and_receipt(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rollback.db"
    async with _opened(path) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:create:1",
                checkpoint=_checkpoint_for(run_id=run_id, state_version=1, event_cursor=1),
            )
        )
        rejected_checkpoint = _checkpoint_for(run_id=run_id, state_version=2, event_cursor=3)
        out_of_order = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:start:1",
            sequence=3,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
            checkpoint=rejected_checkpoint,
        )

        with pytest.raises(StorageConflictError, match="expected event sequence 2"):
            await storage.transition(out_of_order)

        with pytest.raises(RecordNotFoundError):
            await storage.get_checkpoint(session.session_id, rejected_checkpoint.checkpoint_id)
        # Replaying the rejected request conflicts again: no receipt was stored.
        with pytest.raises(StorageConflictError, match="expected event sequence 2"):
            await storage.transition(out_of_order)

        probe = sqlite3.connect(path)
        try:
            assert probe.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
            assert probe.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 1
            assert probe.execute("SELECT COUNT(*) FROM transition_receipts").fetchone()[0] == 1
            assert probe.execute(
                "SELECT state, state_version FROM run_state WHERE run_id = ?",
                (str(run_id),),
            ).fetchone() == ("ready", 1)
        finally:
            probe.close()

        accepted = await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:start:2",
                sequence=2,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                expected_version=1,
            )
        )
        assert accepted.version == 2


# ---------------------------------------------------------------------------
# Durability of committed transition state across reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_committed_state_checkpoint_and_receipt_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "reopen.db"
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    safe_point = _checkpoint_for(run_id=run_id, state_version=1, event_cursor=1)

    async with _opened(path, principal=principal) as storage:
        await storage.create_session(session)
        request = _transition(
            storage,
            session_id=session.session_id,
            run_id=run_id,
            idempotency_key="transition:create:1",
            checkpoint=safe_point,
        )
        committed = await storage.transition(request)

    async with _opened(path, principal=principal) as reopened:
        replayed = await reopened.transition(request)
        assert replayed.replayed
        assert replayed.version == committed.version
        assert replayed.request_digest == committed.request_digest
        assert replayed.committed_at == committed.committed_at
        assert await reopened.get_checkpoint(session.session_id, safe_point.checkpoint_id) == (
            safe_point
        )

        advanced = await reopened.transition(
            _transition(
                reopened,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:start:1",
                sequence=2,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                expected_version=1,
            )
        )
        assert advanced.version == 2
        assert len(await reopened.list_events(session.session_id, run_id=run_id)) == 2


# ---------------------------------------------------------------------------
# Additive v1 -> v2 migration and fail-closed ledger validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v1_database_migrates_additively_with_a_pre_migration_backup(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v1.db"
    backup = tmp_path / "v1.backup.db"
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    created = RunCreatedEvent(
        session_id=session.session_id,
        run_id=run_id,
        sequence=1,
        occurred_at=OCCURRED_AT,
        agent_id="test.agent",
    )
    started = RunStartedEvent(
        session_id=session.session_id,
        run_id=run_id,
        sequence=2,
        occurred_at=OCCURRED_AT,
    )
    _write_v1_database(
        path,
        principal=principal,
        session=session,
        run_id=run_id,
        events=(created, started),
    )
    assert _ledger(path) == [(1, sqlite._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    shutil.copyfile(path, backup)

    async with _opened(path, principal=principal) as storage:
        assert storage.guarantees.schema_version == 7
        assert _ledger(path) == [
            (1, sqlite._SCHEMA_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (2, sqlite._MIGRATION_2_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (3, sqlite._MIGRATION_3_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (4, sqlite._MIGRATION_4_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (5, sqlite._MIGRATION_5_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (6, sqlite._MIGRATION_6_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
            (7, sqlite._MIGRATION_7_CHECKSUM),  # pyright: ignore[reportPrivateUsage]
        ]
        assert await storage.get_session(session.session_id) == session
        assert await storage.list_events(session.session_id, run_id=run_id) == (
            created,
            started,
        )

        committed = await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:create:1",
                sequence=3,
                checkpoint=_checkpoint_for(run_id=run_id, state_version=1, event_cursor=3),
            )
        )
        assert committed.version == 1
        assert len(await storage.list_events(session.session_id, run_id=run_id)) == 3

    # The pre-migration backup is untouched and still a valid v1 database.
    assert _ledger(backup) == [(1, sqlite._SCHEMA_CHECKSUM)]  # pyright: ignore[reportPrivateUsage]
    assert "run_state" not in _table_names(backup)

    async with _opened(path, principal=principal) as reopened:
        assert len(await reopened.list_events(session.session_id, run_id=run_id)) == 3
        advanced = await reopened.transition(
            _transition(
                reopened,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:start:1",
                sequence=4,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                expected_version=1,
            )
        )
        assert advanced.version == 2


@pytest.mark.asyncio
async def test_corrupt_or_unknown_migration_ledger_fails_closed(tmp_path: Path) -> None:
    principal = _principal()
    session = SessionRecord()
    run_id = uuid4()
    events: tuple[ExecutionEvent, ...] = (
        RunCreatedEvent(
            session_id=session.session_id,
            run_id=run_id,
            sequence=1,
            occurred_at=OCCURRED_AT,
            agent_id="test.agent",
        ),
    )

    tampered = tmp_path / "tampered.db"
    _write_v1_database(tampered, principal=principal, session=session, run_id=run_id, events=events)
    connection = sqlite3.connect(tampered)
    try:
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (8, ?, ?)",
            ("0" * 64, datetime.now(UTC).isoformat()),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="not supported"):
        await SQLiteStorage.open(tampered, principal=principal)

    gapped = tmp_path / "gapped.db"
    _write_v1_database(gapped, principal=principal, session=session, run_id=run_id, events=events)
    connection = sqlite3.connect(gapped)
    try:
        connection.execute("DELETE FROM yantra_schema_migration WHERE version = 1")
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) VALUES (2, ?, ?)",
            (
                sqlite._MIGRATION_2_CHECKSUM,  # pyright: ignore[reportPrivateUsage]
                datetime.now(UTC).isoformat(),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="incomplete"):
        await SQLiteStorage.open(gapped, principal=principal)

    mismatched = tmp_path / "mismatched.db"
    _write_v1_database(
        mismatched, principal=principal, session=session, run_id=run_id, events=events
    )
    connection = sqlite3.connect(mismatched)
    try:
        connection.execute(
            "UPDATE yantra_schema_migration SET checksum = ? WHERE version = 1", ("0" * 64,)
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="checksum"):
        await SQLiteStorage.open(mismatched, principal=principal)


# ---------------------------------------------------------------------------
# Cancellation truthfulness and legacy interop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_queued_transition_never_commits(tmp_path: Path) -> None:
    path = tmp_path / "cancel.db"
    async with _opened(path, writer_capacity=2) as storage:
        session = SessionRecord()
        await storage.create_session(session)
        first_run, second_run = uuid4(), uuid4()
        locker = sqlite3.connect(path, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            first = asyncio.create_task(
                storage.transition(
                    _transition(
                        storage,
                        session_id=session.session_id,
                        run_id=first_run,
                        idempotency_key="transition:create:first",
                    )
                )
            )
            await _wait_for(lambda: storage.pending_writes == 0)
            second_request = _transition(
                storage,
                session_id=session.session_id,
                run_id=second_run,
                idempotency_key="transition:create:second",
            )
            second = asyncio.create_task(storage.transition(second_request))
            await _wait_for(lambda: storage.pending_writes == 1)
            second.cancel()
        finally:
            locker.execute("ROLLBACK")
            locker.close()

        await first
        with pytest.raises(asyncio.CancelledError):
            await second
        await _wait_for(lambda: storage.pending_writes == 0)

        assert await storage.list_events(session.session_id, run_id=second_run) == ()
        probe = sqlite3.connect(path)
        try:
            assert (
                probe.execute(
                    "SELECT COUNT(*) FROM transition_receipts WHERE idempotency_key = ?",
                    ("transition:create:second",),
                ).fetchone()[0]
                == 0
            )
        finally:
            probe.close()

        # The cancelled request did not settle, so an identical retry commits.
        retried = await storage.transition(second_request)
        assert not retried.replayed
        assert retried.version == 1
        assert len(await storage.list_events(session.session_id, run_id=second_run)) == 1


@pytest.mark.asyncio
async def test_legacy_append_event_keeps_the_shared_ordering(tmp_path: Path) -> None:
    async with _opened(tmp_path / "legacy.db") as storage:
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()
        created = RunCreatedEvent(
            session_id=session.session_id,
            run_id=run_id,
            sequence=1,
            occurred_at=OCCURRED_AT,
            agent_id="test.agent",
        )
        await storage.append_event(created)

        committed = await storage.transition(
            _transition(
                storage,
                session_id=session.session_id,
                run_id=run_id,
                idempotency_key="transition:create:1",
                sequence=2,
            )
        )

        events = await storage.list_events(session.session_id, run_id=run_id)
        assert committed.event_sequence == 2
        assert events[0] == created
        assert events[1].sequence == 2
        assert len(events) == 2
