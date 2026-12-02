"""Focused tests for the reserved SQLite settlement writer lane.

The writer owns two bounded FIFO lanes: ``writer_capacity`` ordinary commands
and a fixed ``DEFAULT_CRITICAL_WRITER_CAPACITY`` reserved settlement lane that
only the trusted internal seam may use. These tests keep the writer thread
parked on a ``threading.Event`` so backlogs are built deterministically instead
of relying on sleeps or wall-clock races.

Every fixture is a temporary local database under ``tmp_path``; no real user
database or credential is touched.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import inspect
import sqlite3
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.storage.sqlite import (
    DEFAULT_CRITICAL_WRITER_CAPACITY,
    ORDINARY_BURST_BEFORE_CRITICAL,
    SQLiteClosedError,
    SQLiteStorage,
)

_OWNER_ID = UUID("00000000-0000-4000-8000-000000000011")
_INSTANCE_ID = UUID("00000000-0000-4000-8000-000000000012")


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
async def _opened(path: Path, *, writer_capacity: int) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path, principal=_principal(), writer_capacity=writer_capacity
    )
    try:
        yield storage
    finally:
        await storage.close()


async def _wait_until(condition: Callable[[], bool], *, cycles: int = 100_000) -> None:
    """Yield to the loop until a deterministic condition holds."""
    for _ in range(cycles):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


async def _idle(count: int = 32) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


class _Gate:
    """Park the writer thread and record the execution order of commands."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.order: list[tuple[str, int]] = []
        self._lock = threading.Lock()

    def operation(
        self, lane: str, index: int, *, block: bool = False
    ) -> Callable[[sqlite3.Connection], int]:
        def run(connection: sqlite3.Connection) -> int:
            with self._lock:
                self.order.append((lane, index))
            if block:
                self.started.set()
                self.release.wait()
            return index

        return run

    def sequence(self, lane: str) -> list[int]:
        with self._lock:
            return [index for recorded_lane, index in self.order if recorded_lane == lane]


def _max_ordinary_gap_between_criticals(order: list[tuple[str, int]]) -> int:
    longest = 0
    ordinary_run = 0
    seen_critical = False
    for lane, _index in order:
        if lane == "critical":
            if seen_critical:
                longest = max(longest, ordinary_run)
            ordinary_run = 0
            seen_critical = True
        elif seen_critical:
            ordinary_run += 1
    return longest


async def test_guarantees_report_reserved_settlement_capacity(tmp_path: Path) -> None:
    async with _opened(tmp_path / "capacity.db", writer_capacity=8) as storage:
        assert storage.writer_capacity == 8
        assert storage.critical_writer_capacity == DEFAULT_CRITICAL_WRITER_CAPACITY == 32
        assert storage.guarantees.critical_writer_capacity == 32


def test_public_write_surface_cannot_choose_the_critical_lane() -> None:
    for name in ("open", "create_session", "append_message", "append_event", "transition"):
        parameters = inspect.signature(getattr(SQLiteStorage, name)).parameters
        assert "critical" not in parameters
        assert "lane" not in parameters
    assert SQLiteStorage._run_settlement.__name__.startswith("_")


async def test_ordinary_saturation_cannot_consume_critical_slots(tmp_path: Path) -> None:
    gate = _Gate()
    async with _opened(tmp_path / "isolation.db", writer_capacity=4) as storage:
        try:
            ordinary = [
                asyncio.create_task(
                    storage._engine.submit_write(
                        gate.operation("ordinary", index, block=index == 0)
                    )
                )
                for index in range(4)
            ]
            await _wait_until(gate.started.is_set)
            await _wait_until(lambda: storage.pending_writes == 3)

            critical = [
                asyncio.create_task(storage._run_settlement(gate.operation("critical", index)))
                for index in range(DEFAULT_CRITICAL_WRITER_CAPACITY)
            ]
            await _wait_until(
                lambda: storage.pending_writes == 3 + DEFAULT_CRITICAL_WRITER_CAPACITY
            )

            # Both lanes are full: one more ordinary command and one more
            # settlement command must wait for their own lane's capacity.
            extra_ordinary = asyncio.create_task(storage._engine.submit_write(lambda conn: -1))
            extra_critical = asyncio.create_task(storage._run_settlement(lambda conn: -2))
            await _idle()
            assert not extra_ordinary.done()
            assert not extra_critical.done()
            assert storage.pending_writes == 3 + DEFAULT_CRITICAL_WRITER_CAPACITY

            gate.release.set()
            await asyncio.gather(*ordinary, *critical, extra_ordinary, extra_critical)
        finally:
            gate.release.set()

        assert gate.sequence("ordinary") == [0, 1, 2, 3]
        assert gate.sequence("critical") == list(range(DEFAULT_CRITICAL_WRITER_CAPACITY))
        assert extra_ordinary.result() == -1
        assert extra_critical.result() == -2


async def test_saturated_lanes_make_fair_progress_in_fifo_order(tmp_path: Path) -> None:
    gate = _Gate()
    ordinary_count = 40
    critical_count = 8
    async with _opened(tmp_path / "fairness.db", writer_capacity=ordinary_count) as storage:
        try:
            ordinary = [
                asyncio.create_task(
                    storage._engine.submit_write(
                        gate.operation("ordinary", index, block=index == 0)
                    )
                )
                for index in range(ordinary_count)
            ]
            await _wait_until(gate.started.is_set)
            await _wait_until(lambda: storage.pending_writes == ordinary_count - 1)

            critical = [
                asyncio.create_task(storage._run_settlement(gate.operation("critical", index)))
                for index in range(critical_count)
            ]
            await _wait_until(lambda: storage.pending_writes == ordinary_count - 1 + critical_count)

            gate.release.set()
            await asyncio.gather(*ordinary, *critical)
        finally:
            gate.release.set()

        order = list(gate.order)
        assert gate.sequence("ordinary") == list(range(ordinary_count))
        assert gate.sequence("critical") == list(range(critical_count))

        # The first critical command waits behind the already-running ordinary
        # command, then no critical command is separated from the previous one
        # by more than the bounded ordinary burst.
        critical_positions = [
            position for position, (lane, _) in enumerate(order) if lane == "critical"
        ]
        assert critical_positions[0] <= ORDINARY_BURST_BEFORE_CRITICAL + 1
        assert _max_ordinary_gap_between_criticals(order) <= ORDINARY_BURST_BEFORE_CRITICAL
        # Ordinary work is not starved by the settlement burst either.
        assert gate.sequence("ordinary")[-1] == ordinary_count - 1


async def test_cancelled_queued_settlement_releases_its_own_slot(tmp_path: Path) -> None:
    gate = _Gate()
    async with _opened(tmp_path / "cancel.db", writer_capacity=2) as storage:
        ordinary = [
            asyncio.create_task(
                storage._engine.submit_write(gate.operation("ordinary", index, block=index == 0))
            )
            for index in range(2)
        ]
        critical = [
            asyncio.create_task(storage._run_settlement(gate.operation("critical", index)))
            for index in range(DEFAULT_CRITICAL_WRITER_CAPACITY)
        ]
        extra_critical: asyncio.Task[int] | None = None
        try:
            await _wait_until(gate.started.is_set)
            await _wait_until(
                lambda: storage.pending_writes == 1 + DEFAULT_CRITICAL_WRITER_CAPACITY
            )

            cancelled = critical[-1]
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled

            # The cancelled command still holds its queue place and slot until
            # the writer reaches it, so a 33rd admitted settlement command has
            # to wait for that release.
            assert storage.pending_writes == 1 + DEFAULT_CRITICAL_WRITER_CAPACITY
            extra_critical = asyncio.create_task(
                storage._run_settlement(gate.operation("critical", 99))
            )
            await _idle()
            assert not extra_critical.done()

            gate.release.set()
            await asyncio.gather(*ordinary, *critical[:-1], extra_critical)
        finally:
            gate.release.set()

        assert cancelled.cancelled()
        assert extra_critical is not None and extra_critical.result() == 99
        assert gate.sequence("ordinary") == [0, 1]
        # The cancelled command never executed; the remaining 31 settlement
        # commands and the replacement ran in lane order.
        assert gate.sequence("critical") == [*range(DEFAULT_CRITICAL_WRITER_CAPACITY - 1), 99]


async def test_close_drains_both_lanes_and_rejects_new_work(tmp_path: Path) -> None:
    gate = _Gate()
    async with _opened(tmp_path / "close.db", writer_capacity=3) as storage:
        ordinary = [
            asyncio.create_task(
                storage._engine.submit_write(gate.operation("ordinary", index, block=index == 0))
            )
            for index in range(3)
        ]
        critical = [
            asyncio.create_task(storage._run_settlement(gate.operation("critical", index)))
            for index in range(2)
        ]
        try:
            await _wait_until(gate.started.is_set)
            await _wait_until(lambda: storage.pending_writes == 2 + 2)

            closing = asyncio.create_task(storage.close())
            await _wait_until(lambda: storage.closed)
            gate.release.set()

            await closing
            assert [task.result() for task in ordinary] == [0, 1, 2]
            assert [task.result() for task in critical] == [0, 1]
        finally:
            gate.release.set()

        assert storage.pending_writes == 0
        assert storage.closed

        with pytest.raises(SQLiteClosedError):
            await storage._engine.submit_write(lambda conn: 1)
        with pytest.raises(SQLiteClosedError):
            await storage._run_settlement(lambda conn: 1)
