"""Emergency-reserve admission wired into the SQLite writer (dream_build.md §12.8).

Every fixture uses pytest's temporary directory. Free space is injected through
a scripted same-volume volume model so low-space and ENOSPC decisions are
deterministic; the reserve file itself is allocated for real. No host-wide
stress, real user database or arbitrary path removal is involved.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import functools
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest

import yantra.storage.disk_reserve as reserve_module
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.sqlite import (
    SQLiteDiskReserveError,
    SQLiteInitializationError,
    SQLiteReserveConfig,
    SQLiteStorage,
)

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB
# Ordinary admission needs demand + margin + reserve (3 MiB). Critical
# settlement needs demand + margin (2 MiB). A present reserve occupies 1 MiB.
ORDINARY_REQUIRED = ORDINARY_DEMAND + MARGIN + RESERVE
CRITICAL_REQUIRED = CRITICAL_DEMAND + MARGIN


def _policy() -> DiskReservePolicy:
    return DiskReservePolicy(
        reserve_bytes=RESERVE,
        safety_margin_bytes=MARGIN,
        write_chunk_bytes=CHUNK,
        max_demand_bytes=MAX_DEMAND,
    )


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


def _message(text: str = "reserved") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


class VolumeModelProbe:
    """Simulate a volume where the reserve file occupies its allocated bytes.

    The pool is the total free space the fixture pretends the volume has. While
    the reserve file exists its size is subtracted, so releasing the reserve is
    observable as freed space without touching real host capacity.
    """

    def __init__(self, directory: Path, *, pool: int) -> None:
        self.directory = directory
        self.pool = pool
        self.unavailable = False
        self.calls = 0

    def __call__(self, path: str) -> SpaceSample:
        del path
        self.calls += 1
        if self.unavailable:
            raise OSError(5, "injected stat failure")
        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = self.pool - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def _config(directory: Path, probe: VolumeModelProbe | None = None) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    principal: Principal | None = None,
    reserve: SQLiteReserveConfig | None = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=principal or _principal(),
        emergency_reserve=reserve,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _reserve_file(directory: Path) -> Path:
    return directory / DEFAULT_RESERVE_FILENAME


def _entries(directory: Path) -> set[str]:
    return {entry.name for entry in directory.iterdir()}


async def _create_session(storage: SQLiteStorage) -> SessionRecord:
    session = SessionRecord()
    await storage.create_session(session)
    return session


# ---------------------------------------------------------------------------
# Capability and open-time verification
# ---------------------------------------------------------------------------


async def test_opening_without_a_reserve_reports_unconfigured(tmp_path: Path) -> None:
    async with _opened(tmp_path / "plain.db") as storage:
        assert storage.guarantees.emergency_reserve is False
        assert storage.guarantees.emergency_reserve_bytes == 0
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.configured is False
        assert diagnostics.verified is False
        assert diagnostics.state == "unconfigured"
        # The ordinary local mode is still usable and writes are not gated.
        await storage.create_session(SessionRecord())


async def test_rejects_a_reserve_when_verified_directory_operations_are_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_supports: set[object] = set()
    monkeypatch.setattr(os, "supports_dir_fd", empty_supports)
    with pytest.raises(SQLiteInitializationError, match="emergency disk reserve"):
        await SQLiteStorage.open(
            tmp_path / "unsupported.db",
            principal=_principal(),
            emergency_reserve=_config(tmp_path, VolumeModelProbe(tmp_path, pool=16 * MIB)),
        )


async def test_rejects_a_reserve_on_a_different_volume_from_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    store.mkdir()
    reserve_dir = tmp_path / "reserve"
    reserve_dir.mkdir()
    real_stat = os.stat

    def shifted_stat(path: object, *args: object, **kwargs: object) -> os.stat_result:
        observed = real_stat(path, *args, **kwargs)  # pyright: ignore[reportArgumentType]
        if str(path) == str(store):
            values = list(observed)
            values[2] += 1  # st_dev
            return os.stat_result(values)
        return observed

    monkeypatch.setattr(reserve_module, "_stat", shifted_stat)
    with pytest.raises(SQLiteInitializationError, match="emergency disk reserve"):
        await SQLiteStorage.open(
            store / "mismatch.db",
            principal=_principal(),
            emergency_reserve=_config(reserve_dir, VolumeModelProbe(reserve_dir, pool=16 * MIB)),
        )
    assert _entries(reserve_dir) == set()


def test_rejects_a_relative_reserve_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute"):
        SQLiteReserveConfig(directory=Path("relative/reserve"), policy=_policy())


# ---------------------------------------------------------------------------
# Positive admission and verified allocation
# ---------------------------------------------------------------------------


async def test_verified_same_volume_reserve_admits_normal_writes_and_settlement(
    tmp_path: Path,
) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    config = _config(tmp_path, probe)
    async with _opened(tmp_path / "normal.db", reserve=config) as storage:
        assert storage.guarantees.emergency_reserve is True
        assert storage.guarantees.emergency_reserve_bytes == RESERVE
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.configured is True
        assert diagnostics.verified is True
        assert diagnostics.state == "ready"
        assert diagnostics.reserve_bytes == RESERVE
        assert _reserve_file(tmp_path).stat().st_size == RESERVE

        session = await _create_session(storage)
        await storage.append_message(session.session_id, _message("ordinary"))

        # A normal-capacity settlement needs no release.
        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                storage.principal,
                session.session_id,
                _message("settled"),
            )
        )
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.release_count == 0
        assert diagnostics.critical_releases == 0
        assert len(await storage.list_messages(session.session_id)) == 2
        owner = storage.principal
        session_id = session.session_id

    # A clean close removes the owned reserve file.
    assert not _reserve_file(tmp_path).exists()

    # Reopening allocates and verifies a fresh reserve; committed data survives.
    async with _opened(
        tmp_path / "normal.db", principal=owner, reserve=_config(tmp_path, probe)
    ) as reopened:
        assert reopened.emergency_reserve_diagnostics().verified is True
        assert len(await reopened.list_messages(session_id)) == 2


# ---------------------------------------------------------------------------
# Pressure: ordinary refusal, one critical release, guarded recreation
# ---------------------------------------------------------------------------


async def test_low_space_refuses_ordinary_writes_and_stores_nothing(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(tmp_path / "low.db", reserve=_config(tmp_path, probe)) as storage:
        session = await _create_session(storage)
        # With the reserve present only 1.5 MiB is free, below ordinary demand.
        probe.pool = 2 * MIB + RESERVE // 2

        with pytest.raises(SQLiteDiskReserveError) as raised:
            await storage.append_message(session.session_id, _message("denied"))
        assert raised.value.reason == "insufficient_headroom"
        assert len(await storage.list_messages(session.session_id)) == 0

        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "ready"
        assert diagnostics.verified is True
        assert diagnostics.ordinary_rejections == 1
        assert diagnostics.release_count == 0
        assert diagnostics.free_bytes is not None
        assert diagnostics.free_bytes < ORDINARY_REQUIRED


async def test_critical_settlement_releases_the_reserve_at_most_once(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(tmp_path / "release.db", reserve=_config(tmp_path, probe)) as storage:
        session = await _create_session(storage)
        # Present: 1.5 MiB free. Ordinary needs 3 MiB; critical needs 2 MiB.
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2

        with pytest.raises(SQLiteDiskReserveError):
            await storage.append_message(session.session_id, _message("ordinary denied"))

        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                storage.principal,
                session.session_id,
                _message("settled once"),
            )
        )
        assert not _reserve_file(tmp_path).exists()
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "released"
        assert diagnostics.verified is False
        assert diagnostics.release_count == 1
        assert diagnostics.critical_releases == 1
        assert len(await storage.list_messages(session.session_id)) == 1

        # The same pressure event cannot release the reserve a second time.
        probe.pool = RESERVE // 2
        with pytest.raises(SQLiteDiskReserveError) as raised:
            await storage._run_settlement(
                functools.partial(
                    sqlite_module._append_message,
                    storage.principal,
                    session.session_id,
                    _message("settled twice"),
                )
            )
        assert raised.value.reason == "insufficient_headroom"
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.release_count == 1
        assert diagnostics.critical_rejections == 1
        assert len(await storage.list_messages(session.session_id)) == 1


async def test_emergency_settlement_uses_measured_demand_below_normal_margin(
    tmp_path: Path,
) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(
        tmp_path / "critical-headroom.db", reserve=_config(tmp_path, probe)
    ) as storage:
        session = await _create_session(storage)
        probe.pool = CRITICAL_DEMAND + MARGIN // 2

        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                storage.principal,
                session.session_id,
                _message("emergency receipt"),
            )
        )
        assert storage.emergency_reserve_diagnostics().state == "released"
        assert len(await storage.list_messages(session.session_id)) == 1
        with pytest.raises(SQLiteDiskReserveError):
            await storage.append_message(session.session_id, _message("still blocked"))


async def test_verified_recreation_resumes_ordinary_writes(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(tmp_path / "recover.db", reserve=_config(tmp_path, probe)) as storage:
        session = await _create_session(storage)
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2
        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                storage.principal,
                session.session_id,
                _message("settled"),
            )
        )
        assert storage.emergency_reserve_diagnostics().state == "released"

        # Space recovers: the next ordinary write recreates and re-verifies the
        # reserve before it is admitted, then commits normally.
        probe.pool = 8 * MIB
        await storage.append_message(session.session_id, _message("recovered"))
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "ready"
        assert diagnostics.verified is True
        assert diagnostics.release_count == 1
        assert _reserve_file(tmp_path).stat().st_size == RESERVE
        assert len(await storage.list_messages(session.session_id)) == 2


async def test_persistent_enospc_keeps_ordinary_writes_stopped(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(tmp_path / "enospc.db", reserve=_config(tmp_path, probe)) as storage:
        session = await _create_session(storage)
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2
        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                storage.principal,
                session.session_id,
                _message("settled"),
            )
        )
        assert storage.emergency_reserve_diagnostics().state == "released"

        # The volume never recovers enough to recreate the reserve.
        probe.pool = RESERVE // 2
        with pytest.raises(SQLiteDiskReserveError) as raised:
            await storage.append_message(session.session_id, _message("blocked"))
        assert raised.value.reason == "reserve_released"
        assert not _reserve_file(tmp_path).exists()
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "released"
        assert diagnostics.verified is False
        assert diagnostics.release_count == 1
        assert diagnostics.ordinary_rejections >= 1
        # Nothing was stored by the refused writes.
        assert len(await storage.list_messages(session.session_id)) == 1


async def test_unmeasurable_space_denies_consequential_writes(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    async with _opened(tmp_path / "probe.db", reserve=_config(tmp_path, probe)) as storage:
        session = await _create_session(storage)
        probe.unavailable = True

        with pytest.raises(SQLiteDiskReserveError) as raised:
            await storage.append_message(session.session_id, _message("ordinary"))
        assert raised.value.reason == "probe_unavailable"

        with pytest.raises(SQLiteDiskReserveError) as settlement:
            await storage._run_settlement(
                functools.partial(
                    sqlite_module._append_message,
                    storage.principal,
                    session.session_id,
                    _message("settled"),
                )
            )
        assert settlement.value.reason == "probe_unavailable"
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.state == "ready"
        assert diagnostics.release_count == 0
        assert len(await storage.list_messages(session.session_id)) == 0


async def test_rejects_a_demand_beyond_the_reserve_policy(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    config = SQLiteReserveConfig(
        directory=tmp_path,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=MAX_DEMAND + 1,
        critical_demand_bytes=CRITICAL_DEMAND,
    )
    with pytest.raises(SQLiteInitializationError, match="demand"):
        await SQLiteStorage.open(
            tmp_path / "oversized.db", principal=_principal(), emergency_reserve=config
        )
