"""Durable SQLite schedule admission tests (§15.3, §15.4, §15.6)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_backup import verify_snapshot
from yantra.storage.sqlite_schedule import SQLiteScheduleError
from yantra.workflows.schedule import (
    Daily,
    OverlapPolicy,
    ScheduleDefinition,
)

OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
SCHEDULE_ID = UUID("11111111-1111-4111-8111-111111111111")


def _principal(owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=uuid4(),
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


def _definition(
    *,
    version: int = 1,
    hour: int = 9,
    overlap: OverlapPolicy = OverlapPolicy.NO_OVERLAP,
    catch_up_cap: int = 3,
    catch_up_window_seconds: int = 7 * 24 * 60 * 60,
    enabled: bool = True,
    timezone: str = "UTC",
    schedule_id: UUID = SCHEDULE_ID,
) -> ScheduleDefinition:
    return ScheduleDefinition(
        schedule_id=schedule_id,
        version=version,
        owner_id=OWNER,
        tenant_id=TENANT,
        timezone=timezone,
        recurrence=Daily(times=(time(hour, 0),)),
        enabled=enabled,
        overlap=overlap,
        catch_up_cap=catch_up_cap,
        catch_up_window_seconds=catch_up_window_seconds,
        target="mail-reader@1",
    )


@asynccontextmanager
async def _opened(
    path: Path,
    principal: Principal | None = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(path, principal=principal or _principal())
    try:
        yield storage
    finally:
        await storage.close()


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(sql, params).fetchall()
    finally:
        connection.close()
    return [tuple(row) for row in rows]


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
    finally:
        connection.close()
    return [(int(row[0]), str(row[1])) for row in rows]


def _write_v6_database(path: Path) -> SessionRecord:
    session = SessionRecord(metadata={"label": "pre-v7"})
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN EXCLUSIVE")
        for version in range(1, 7):
            statements, checksum = sqlite_module._MIGRATIONS[version]  # pyright: ignore[reportPrivateUsage]
            for statement in statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO yantra_schema_migration (version, checksum, applied_at) "
                "VALUES (?, ?, ?)",
                (version, checksum, datetime.now(UTC).isoformat()),
            )
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(session.session_id),
                str(OWNER),
                str(TENANT),
                session.created_at.isoformat(),
                session.model_dump_json(),
            ),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()
    return session


async def test_v6_database_upgrades_to_v7_with_verified_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "v6.db"
    session = _write_v6_database(path)
    assert _ledger(path)[-1][0] == 6

    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7
        assert (await storage.get_session(session.session_id)) == session

    assert _ledger(path)[-1] == (
        7,
        sqlite_module._MIGRATION_7_CHECKSUM,  # pyright: ignore[reportPrivateUsage]
    )
    snapshots = sorted(tmp_path.glob("*.pre-migration-v6-*.bak"))
    assert len(snapshots) == 1
    report = verify_snapshot(snapshots[0], expected_schema_version=6)
    assert report.ok is True
    assert report.schema_version == 6

    report_v7 = verify_snapshot(path, expected_schema_version=7)
    assert report_v7.ok is True
    assert report_v7.schema_version == 7


async def test_claim_due_is_unique_across_repeat_calls_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "claim.db"
    principal = _principal()
    defn = _definition()
    due = datetime(2024, 5, 1, 9, 0, tzinfo=UTC)
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(defn, now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC))
        assert await storage.schedules.claim_due(datetime(2024, 5, 1, 8, 30, tzinfo=UTC)) == ()
        first = await storage.schedules.claim_due(due)
        assert len(first) == 1
        assert first[0].occurrence.utc == due
        assert isinstance(first[0].run_id, UUID)
        assert await storage.schedules.claim_due(due) == ()
        assert await storage.schedules.claim_due(due + timedelta(minutes=5)) == ()

    async with _opened(path, principal) as storage:
        assert await storage.schedules.claim_due(due) == ()
        assert await storage.schedules.claim_due(due + timedelta(minutes=1)) == ()
        rows = _rows(
            path,
            "SELECT occurrence_id, state, run_id FROM schedule_occurrence WHERE schedule_id = ?",
            (str(SCHEDULE_ID),),
        )
        assert len(rows) == 1
        assert str(rows[0][1]) == "claimed"
        assert str(rows[0][2]) == str(first[0].run_id)


async def test_restart_after_ten_missed_runs_claims_three_and_records_seven_missed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "catchup.db"
    principal = _principal()
    defn = _definition(catch_up_cap=3, catch_up_window_seconds=7 * 24 * 60 * 60)
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(
            defn,
            now_utc=datetime(2024, 5, 1, 8, 59, tzinfo=UTC),
        )

    async with _opened(path, principal) as storage:
        claimed = await storage.schedules.claim_due(datetime(2024, 5, 10, 9, 30, tzinfo=UTC))
        assert len(claimed) == 3
        assert [item.occurrence.local_time.day for item in claimed] == [8, 9, 10]
        state_rows = _rows(
            path,
            "SELECT due_utc, state FROM schedule_occurrence WHERE schedule_id = ? ORDER BY due_utc",
            (str(SCHEDULE_ID),),
        )
        assert len(state_rows) == 10
        claimed_rows = [row for row in state_rows if str(row[1]) == "claimed"]
        missed_rows = [row for row in state_rows if str(row[1]) == "missed"]
        assert len(claimed_rows) == 3
        assert len(missed_rows) == 7
        assert len({str(row[0]) for row in state_rows}) == 10


async def test_no_overlap_records_new_due_occurrence_as_missed(tmp_path: Path) -> None:
    path = tmp_path / "overlap.db"
    principal = _principal()
    defn = _definition(overlap=OverlapPolicy.NO_OVERLAP)
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(defn, now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC))
        first = await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC))
        assert len(first) == 1
        second = await storage.schedules.claim_due(datetime(2024, 5, 2, 9, 0, tzinfo=UTC))
        assert second == ()
        rows = _rows(
            path,
            "SELECT due_utc, state, run_id FROM schedule_occurrence WHERE schedule_id = ? "
            "ORDER BY due_utc",
            (str(SCHEDULE_ID),),
        )
        assert len(rows) == 2
        assert str(rows[0][1]) == "claimed"
        assert str(rows[1][1]) == "missed"
        assert rows[1][2] is None


async def test_defer_leaves_occurrence_unclaimed_until_previous_settles(tmp_path: Path) -> None:
    path = tmp_path / "defer.db"
    principal = _principal()
    defn = _definition(overlap=OverlapPolicy.DEFER)
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(defn, now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC))
        first = await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC))
        assert len(first) == 1
        deferred = await storage.schedules.claim_due(datetime(2024, 5, 2, 9, 0, tzinfo=UTC))
        assert deferred == ()
        assert (
            len(
                _rows(
                    path,
                    "SELECT 1 FROM schedule_occurrence WHERE schedule_id = ?",
                    (str(SCHEDULE_ID),),
                )
            )
            == 1
        )
        await storage.schedules.settle(
            first[0].occurrence.occurrence_id,
            "completed",
            now_utc=datetime(2024, 5, 2, 9, 5, tzinfo=UTC),
        )
        retried = await storage.schedules.claim_due(datetime(2024, 5, 2, 9, 5, tzinfo=UTC))
        assert len(retried) == 1
        assert retried[0].occurrence.utc == datetime(2024, 5, 2, 9, 0, tzinfo=UTC)


async def test_version_edit_preserves_claimed_row_and_requires_increase(
    tmp_path: Path,
) -> None:
    path = tmp_path / "edit.db"
    principal = _principal()
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(
            _definition(), now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC)
        )
        first = await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC))
        assert len(first) == 1
        await storage.schedules.upsert(
            _definition(version=2, hour=10),
            now_utc=datetime(2024, 5, 1, 9, 30, tzinfo=UTC),
        )
        rows = _rows(
            path,
            "SELECT occurrence_id, state, run_id FROM schedule_occurrence WHERE schedule_id = ?",
            (str(SCHEDULE_ID),),
        )
        assert rows == [
            (
                first[0].occurrence.occurrence_id,
                "claimed",
                str(first[0].run_id),
            )
        ]
        assert await storage.schedules.earliest_due() == datetime(2024, 5, 1, 10, 0, tzinfo=UTC)
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.upsert(
                _definition(version=2, hour=11),
                now_utc=datetime(2024, 5, 1, 9, 30, tzinfo=UTC),
            )


async def test_foreign_tenant_cannot_see_or_claim(tmp_path: Path) -> None:
    path = tmp_path / "foreign.db"
    principal = _principal()
    other = _principal(owner=OTHER_OWNER, tenant=OTHER_TENANT)
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(
            _definition(), now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC)
        )
        claimed = await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC))
        assert len(claimed) == 1
        occurrence_id = claimed[0].occurrence.occurrence_id

    async with _opened(path, other) as storage:
        assert await storage.schedules.earliest_due() is None
        assert await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC)) == ()
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.settle(occurrence_id, "completed")
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.disable(SCHEDULE_ID)
        with pytest.raises(SQLiteScheduleError):
            mismatch = ScheduleDefinition(
                schedule_id=uuid4(),
                version=1,
                owner_id=OWNER,
                tenant_id=TENANT,
                timezone="UTC",
                recurrence=Daily(times=(time(9, 0),)),
                target="mail-reader@1",
            )
            await storage.schedules.upsert(mismatch, now_utc=datetime(2024, 5, 1, 9, 0, tzinfo=UTC))

    async with _opened(path, principal) as storage:
        rows = _rows(
            path,
            "SELECT state FROM schedule_occurrence WHERE occurrence_id = ?",
            (occurrence_id,),
        )
        assert rows == [("claimed",)]


async def test_earliest_due_and_next_wake_delay(tmp_path: Path) -> None:
    path = tmp_path / "wake.db"
    principal = _principal()
    async with _opened(path, principal) as storage:
        assert await storage.schedules.earliest_due() is None
        assert (
            await storage.schedules.next_wake_delay(datetime(2024, 5, 1, 8, 0, tzinfo=UTC)) is None
        )
        await storage.schedules.upsert(
            _definition(schedule_id=UUID("aaaaaaaa-1111-4111-8111-111111111111"), hour=10),
            now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC),
        )
        await storage.schedules.upsert(
            _definition(schedule_id=UUID("bbbbbbbb-2222-4222-8222-222222222222"), hour=9),
            now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC),
        )
        assert await storage.schedules.earliest_due() == datetime(2024, 5, 1, 9, 0, tzinfo=UTC)
        assert (
            await storage.schedules.next_wake_delay(datetime(2024, 5, 1, 8, 30, tzinfo=UTC))
            == 1800.0
        )
        assert (
            await storage.schedules.next_wake_delay(datetime(2024, 5, 1, 9, 30, tzinfo=UTC)) == 0.0
        )


async def test_disable_stops_and_settle_validates_state(tmp_path: Path) -> None:
    path = tmp_path / "disable.db"
    principal = _principal()
    async with _opened(path, principal) as storage:
        await storage.schedules.upsert(
            _definition(), now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC)
        )
        claimed = await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0, tzinfo=UTC))
        assert len(claimed) == 1
        occurrence_id = claimed[0].occurrence.occurrence_id
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.settle(occurrence_id, "claimed")
        await storage.schedules.settle(occurrence_id, "cancelled")
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.settle(occurrence_id, "completed")
        await storage.schedules.disable(SCHEDULE_ID, now_utc=datetime(2024, 5, 1, 9, 1, tzinfo=UTC))
        assert await storage.schedules.earliest_due() is None
        assert await storage.schedules.claim_due(datetime(2024, 5, 2, 9, 0, tzinfo=UTC)) == ()


async def test_naive_now_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "naive.db"
    principal = _principal()
    async with _opened(path, principal) as storage:
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.upsert(_definition(), now_utc=datetime(2024, 5, 1, 8, 0))
        with pytest.raises(SQLiteScheduleError):
            await storage.schedules.claim_due(datetime(2024, 5, 1, 9, 0))
