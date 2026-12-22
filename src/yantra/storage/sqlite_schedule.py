"""Durable schedule admission on the SQLite adapter (§15.3, §15.4, §15.6).

The store is bound to one authenticated :class:`~yantra.core.identity.Principal`
and runs every mutation through the adapter's single writer lane inside one
``BEGIN IMMEDIATE`` transaction. Occurrence ids are the deterministic hashes
computed by :mod:`yantra.workflows.schedule`, so an atomic unique insert makes
repeated claims, restarts and concurrent callers observe one firing at most
once. A claim creates a fresh run id for each newly claimed occurrence and
links missed occurrences to no run at all; missed firings never imply success.

No timer loop, deferred execution engine or outbound notification path is
implemented here: callers pass aware UTC ``now`` and use ``earliest_due`` /
``next_wake_delay`` to schedule the host timer.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol, TypeVar
from uuid import UUID, uuid4

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.workflows.schedule import (
    Occurrence,
    OverlapPolicy,
    ScheduleDefinition,
    due_occurrences,
    next_occurrence,
)

_ResultT = TypeVar("_ResultT")

#: At most this many schedules are examined in one admission call.
MAX_SCHEDULES_PER_CLAIM: Final = 64

#: Automatic settlement outcomes accepted by :meth:`SQLiteScheduleStore.settle`.
_SETTLEABLE_STATES: Final = frozenset({"completed", "failed", "cancelled"})


class SQLiteScheduleError(StorageError):
    """A durable schedule definition, claim or settlement operation failed."""

    code = "sqlite_schedule_error"


class ScheduleEngine(Protocol):
    """The subset of the SQLite engine the schedule store needs."""

    async def submit_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary writer command."""
        ...

    async def submit_read(self, operation: Callable[[sqlite3.Connection], _ResultT]) -> _ResultT:
        """Run one bounded read on the shared reader pool."""
        ...


@dataclass(frozen=True, slots=True)
class ClaimedOccurrence:
    """One newly claimed occurrence paired with its fresh run id."""

    occurrence: Occurrence
    run_id: UUID


@contextmanager
def _immediate_transaction(
    connection: sqlite3.Connection,
) -> Generator[None, None, None]:
    """Run one bounded write transaction, rolling back on any failure."""
    if connection.in_transaction:
        raise SQLiteScheduleError("schedule write requires an idle connection")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise SQLiteScheduleError("schedule write lock is unavailable") from exc
    try:
        yield
    except BaseException:
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


def _require_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise SQLiteScheduleError(f"{label} must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise SQLiteScheduleError(f"{label} must be UTC")
    return value.astimezone(UTC)


def _format_utc(value: datetime) -> str:
    return _require_utc(value, "timestamp").isoformat(timespec="microseconds")


def _parse_utc(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise SQLiteScheduleError("stored schedule timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SQLiteScheduleError("stored schedule timestamp is not timezone-aware")
    return parsed.astimezone(UTC)


def _decode_definition(
    schedule_id: str,
    definition_json: str,
    definition_digest: str,
) -> ScheduleDefinition:
    if hashlib.sha256(definition_json.encode("utf-8")).hexdigest() != definition_digest:
        raise SQLiteScheduleError("stored schedule definition digest does not match")
    try:
        definition = ScheduleDefinition.model_validate_json(definition_json)
    except ValueError as exc:
        raise SQLiteScheduleError("stored schedule definition is invalid") from exc
    if str(definition.schedule_id) != schedule_id:
        raise SQLiteScheduleError("stored schedule definition identity does not match")
    return definition


def _insert_missed(
    connection: sqlite3.Connection,
    owner_text: str,
    tenant_text: str,
    now_text: str,
    occurrence: Occurrence,
) -> None:
    connection.execute(
        "INSERT OR IGNORE INTO schedule_occurrence "
        "(owner_id, tenant_id, occurrence_id, schedule_id, schedule_version, "
        "local_time, fold, due_utc, state, run_id, claimed_at, settled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'missed', NULL, NULL, ?)",
        (
            owner_text,
            tenant_text,
            occurrence.occurrence_id,
            str(occurrence.schedule_id),
            occurrence.schedule_version,
            occurrence.local_time.isoformat(),
            occurrence.fold,
            _format_utc(occurrence.utc),
            now_text,
        ),
    )


def _upsert_definition(
    connection: sqlite3.Connection,
    principal: Principal,
    definition: ScheduleDefinition,
    now: datetime,
) -> None:
    if definition.owner_id != principal.owner_id or definition.tenant_id != principal.tenant_id:
        raise SQLiteScheduleError("schedule scope does not match the bound principal")
    owner_text = str(principal.owner_id)
    tenant_text = str(principal.tenant_id)
    schedule_id = str(definition.schedule_id)
    now_text = _format_utc(now)
    with _immediate_transaction(connection):
        existing = connection.execute(
            "SELECT version FROM schedule_definition "
            "WHERE owner_id = ? AND tenant_id = ? AND schedule_id = ?",
            (owner_text, tenant_text, schedule_id),
        ).fetchone()
        if existing is not None and definition.version <= int(existing[0]):
            raise SQLiteScheduleError("schedule version must increase")
        definition_json = definition.model_dump_json()
        definition_digest = hashlib.sha256(definition_json.encode("utf-8")).hexdigest()
        next_due = next_occurrence(definition, now) if definition.enabled else None
        next_due_text = _format_utc(next_due.utc) if next_due is not None else None
        enabled_value = 1 if definition.enabled else 0
        connection.execute(
            "INSERT INTO schedule_definition "
            "(owner_id, tenant_id, schedule_id, version, definition_json, "
            "definition_digest, enabled, next_due_utc, last_evaluated_utc, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, tenant_id, schedule_id) DO UPDATE SET "
            "version = excluded.version, "
            "definition_json = excluded.definition_json, "
            "definition_digest = excluded.definition_digest, "
            "enabled = excluded.enabled, "
            "next_due_utc = excluded.next_due_utc, "
            "last_evaluated_utc = excluded.last_evaluated_utc, "
            "updated_at = excluded.updated_at",
            (
                owner_text,
                tenant_text,
                schedule_id,
                definition.version,
                definition_json,
                definition_digest,
                enabled_value,
                next_due_text,
                now_text,
                now_text,
            ),
        )


def _disable_schedule(
    connection: sqlite3.Connection,
    principal: Principal,
    schedule_id: str,
    now: datetime,
) -> None:
    owner_text = str(principal.owner_id)
    tenant_text = str(principal.tenant_id)
    with _immediate_transaction(connection):
        updated = connection.execute(
            "UPDATE schedule_definition SET enabled = 0, next_due_utc = NULL, updated_at = ? "
            "WHERE owner_id = ? AND tenant_id = ? AND schedule_id = ?",
            (_format_utc(now), owner_text, tenant_text, schedule_id),
        )
        if updated.rowcount != 1:
            raise SQLiteScheduleError("schedule was not found")


def _claim_due(
    connection: sqlite3.Connection,
    principal: Principal,
    now: datetime,
) -> tuple[ClaimedOccurrence, ...]:
    owner_text = str(principal.owner_id)
    tenant_text = str(principal.tenant_id)
    now_text = _format_utc(now)
    claimed: list[ClaimedOccurrence] = []
    with _immediate_transaction(connection):
        rows = connection.execute(
            "SELECT schedule_id, version, definition_json, definition_digest, "
            "last_evaluated_utc "
            "FROM schedule_definition "
            "WHERE owner_id = ? AND tenant_id = ? AND enabled = 1 "
            "AND next_due_utc IS NOT NULL AND next_due_utc <= ? "
            "ORDER BY next_due_utc ASC, schedule_id ASC LIMIT ?",
            (owner_text, tenant_text, now_text, MAX_SCHEDULES_PER_CLAIM),
        ).fetchall()
        for row in rows:
            schedule_id = str(row[0])
            version = int(row[1])
            definition = _decode_definition(schedule_id, str(row[2]), str(row[3]))
            last_evaluated = _parse_utc(row[4])
            due = due_occurrences(definition, last_evaluated, now)
            previous_claimed = (
                connection.execute(
                    "SELECT 1 FROM schedule_occurrence "
                    "WHERE owner_id = ? AND tenant_id = ? AND schedule_id = ? "
                    "AND state = 'claimed' LIMIT 1",
                    (owner_text, tenant_text, schedule_id),
                ).fetchone()
                is not None
            )
            blocked = previous_claimed
            deferring = blocked and definition.overlap is OverlapPolicy.DEFER
            for missed_occurrence in due.missed:
                _insert_missed(connection, owner_text, tenant_text, now_text, missed_occurrence)
            for run_occurrence in due.run:
                if deferring:
                    continue
                if blocked:
                    _insert_missed(connection, owner_text, tenant_text, now_text, run_occurrence)
                    continue
                run_id = uuid4()
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO schedule_occurrence "
                    "(owner_id, tenant_id, occurrence_id, schedule_id, schedule_version, "
                    "local_time, fold, due_utc, state, run_id, claimed_at, settled_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?, NULL)",
                    (
                        owner_text,
                        tenant_text,
                        run_occurrence.occurrence_id,
                        str(run_occurrence.schedule_id),
                        run_occurrence.schedule_version,
                        run_occurrence.local_time.isoformat(),
                        run_occurrence.fold,
                        _format_utc(run_occurrence.utc),
                        str(run_id),
                        now_text,
                    ),
                )
                if inserted.rowcount == 1:
                    claimed.append(ClaimedOccurrence(occurrence=run_occurrence, run_id=run_id))
            if deferring and due.run:
                # Leave the deferred occurrences unclaimed for a later claim;
                # last_evaluated and next_due stay unchanged so they are retried.
                continue
            next_due = next_occurrence(definition, now)
            next_due_text = _format_utc(next_due.utc) if next_due is not None else None
            updated = connection.execute(
                "UPDATE schedule_definition SET last_evaluated_utc = ?, next_due_utc = ?, "
                "updated_at = ? "
                "WHERE owner_id = ? AND tenant_id = ? AND schedule_id = ? AND version = ?",
                (
                    now_text,
                    next_due_text,
                    now_text,
                    owner_text,
                    tenant_text,
                    schedule_id,
                    version,
                ),
            )
            if updated.rowcount != 1:
                raise SQLiteScheduleError("schedule changed during admission")
    return tuple(claimed)


def _settle_occurrence(
    connection: sqlite3.Connection,
    principal: Principal,
    occurrence_id: str,
    state: str,
    now: datetime,
) -> None:
    if state not in _SETTLEABLE_STATES:
        raise SQLiteScheduleError("invalid settlement state")
    owner_text = str(principal.owner_id)
    tenant_text = str(principal.tenant_id)
    with _immediate_transaction(connection):
        updated = connection.execute(
            "UPDATE schedule_occurrence SET state = ?, settled_at = ? "
            "WHERE owner_id = ? AND tenant_id = ? AND occurrence_id = ? "
            "AND state = 'claimed'",
            (state, _format_utc(now), owner_text, tenant_text, occurrence_id),
        )
        if updated.rowcount != 1:
            raise SQLiteScheduleError("schedule occurrence was not found or already settled")


class SQLiteScheduleStore:
    """Principal-bound durable schedule definitions and occurrence claims."""

    def __init__(self, engine: ScheduleEngine, principal: Principal) -> None:
        self._engine = engine
        self._principal = principal

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this store was bound to."""
        return self._principal

    async def upsert(
        self,
        definition: ScheduleDefinition,
        now_utc: datetime | None = None,
    ) -> None:
        """Persist a new schedule version and arm its next due time.

        The version must strictly increase for an existing schedule id. Already
        claimed occurrence rows are preserved; unclaimed future occurrences are
        not stored, so an edit only changes how future due times are computed.
        ``now_utc`` anchors ``last_evaluated_utc`` and the first ``next_due_utc``;
        when omitted the current UTC wall clock is used.
        """
        now = _require_utc(now_utc, "now_utc") if now_utc is not None else datetime.now(UTC)
        await self._engine.submit_write(
            lambda connection: _upsert_definition(connection, self._principal, definition, now)
        )

    async def disable(
        self,
        schedule_id: UUID | str,
        now_utc: datetime | None = None,
    ) -> None:
        """Disable one schedule in the bound scope and clear its next due time."""
        now = _require_utc(now_utc, "now_utc") if now_utc is not None else datetime.now(UTC)
        identifier = str(schedule_id)
        await self._engine.submit_write(
            lambda connection: _disable_schedule(connection, self._principal, identifier, now)
        )

    async def earliest_due(self) -> datetime | None:
        """Return the earliest enabled schedule's next due UTC time, if any."""
        owner_text = str(self._principal.owner_id)
        tenant_text = str(self._principal.tenant_id)

        def _read(connection: sqlite3.Connection) -> datetime | None:
            from yantra.storage.sqlite import _read_transaction  # pyright: ignore[reportPrivateUsage]

            with _read_transaction(connection):
                row = connection.execute(
                    "SELECT MIN(next_due_utc) FROM schedule_definition "
                    "WHERE owner_id = ? AND tenant_id = ? AND enabled = 1 "
                    "AND next_due_utc IS NOT NULL",
                    (owner_text, tenant_text),
                ).fetchone()
            if row is None or row[0] is None:
                return None
            return _parse_utc(row[0])

        return await self._engine.submit_read(_read)

    async def next_wake_delay(self, now_utc: datetime) -> float | None:
        """Return seconds until the earliest due schedule, or ``None`` if idle."""
        now = _require_utc(now_utc, "now_utc")
        earliest = await self.earliest_due()
        if earliest is None:
            return None
        delay = (earliest - now).total_seconds()
        return delay if delay > 0.0 else 0.0

    async def claim_due(self, now_utc: datetime) -> tuple[ClaimedOccurrence, ...]:
        """Claim all due occurrences for bounded enabled schedules at ``now_utc``.

        At most :data:`MAX_SCHEDULES_PER_CLAIM` schedules are processed per call.
        Each newly claimed occurrence receives a fresh run id; occurrence ids are
        unique per scope so repeats, restarts and concurrent callers never
        duplicate a firing. Returns only rows newly claimed by this call.
        """
        now = _require_utc(now_utc, "now_utc")
        return await self._engine.submit_write(
            lambda connection: _claim_due(connection, self._principal, now)
        )

    async def settle(
        self,
        occurrence_id: str,
        state: str,
        now_utc: datetime | None = None,
    ) -> None:
        """Settle one claimed occurrence as ``completed``, ``failed`` or ``cancelled``."""
        if state not in _SETTLEABLE_STATES:
            raise SQLiteScheduleError("invalid settlement state")
        now = _require_utc(now_utc, "now_utc") if now_utc is not None else datetime.now(UTC)
        identifier = str(occurrence_id)
        await self._engine.submit_write(
            lambda connection: _settle_occurrence(
                connection, self._principal, identifier, state, now
            )
        )


__all__ = [
    "MAX_SCHEDULES_PER_CLAIM",
    "ClaimedOccurrence",
    "SQLiteScheduleError",
    "SQLiteScheduleStore",
]
