"""Focused tests for durable effect support through the LocalHost boundary.

Every durable case uses an explicit temporary directory, a real same-volume
emergency reserve and a scripted volume model, so reserve pressure is
deterministic and no host file outside ``tmp_path`` is touched.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import functools
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.runtime import (
    AgentRunConfig,
    LocalHost,
    LocalHostClosedError,
    LocalHostConfigurationError,
    LocalPersistenceMode,
)
from yantra.runtime import host as host_module
from yantra.runtime.host import (
    LocalHostEffectConfig,
    LocalHostEffectSupport,
    LocalHostEffectUnavailableError,
)
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.effect_contract import (
    EffectBinding,
    EffectEvidence,
    EvidenceKind,
    LeaseFence,
)
from yantra.storage.effect_sql import PreDispatchFailureRequest, TrustedAuthority
from yantra.storage.sqlite import (
    SQLiteDiskReserveError,
    SQLiteInitializationError,
    SQLiteReserveConfig,
    SQLiteStorage,
)
from yantra.storage.sqlite_effects import (
    EffectJournalDenied,
    EffectJournalUnavailableError,
    SQLiteEffectJournal,
)
from yantra.storage.transitions import (
    PersistenceCapabilities,
    PersistenceCapabilityError,
)

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB
CRITICAL_REQUIRED = CRITICAL_DEMAND + MARGIN

NOW = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
POLICY = "policy:demo:v1"


def _principal(*, owner_id: UUID | None = None) -> Principal:
    owner = owner_id or uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=owner,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


class FixedAuthority:
    """Host-owned trusted clock, policy and epoch source."""

    def __init__(self, *, policy: str = POLICY, epoch: int = 3) -> None:
        self.policy = policy
        self.epoch = epoch
        self.calls = 0

    def sample(self) -> TrustedAuthority:
        self.calls += 1
        return TrustedAuthority(now=NOW, policy_version=self.policy, authority_epoch=self.epoch)


class VolumeModelProbe:
    """Pretend the volume has ``pool`` bytes, minus the present reserve file."""

    def __init__(self, directory: Path, *, pool: int) -> None:
        self.directory = directory
        self.pool = pool

    def __call__(self, path: str) -> SpaceSample:
        del path
        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = self.pool - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def _policy() -> DiskReservePolicy:
    return DiskReservePolicy(
        reserve_bytes=RESERVE,
        safety_margin_bytes=MARGIN,
        write_chunk_bytes=CHUNK,
        max_demand_bytes=MAX_DEMAND,
    )


def _reserve_config(directory: Path, probe: VolumeModelProbe) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


def _effect_config(
    directory: Path, probe: VolumeModelProbe, authority: Any | None = None
) -> LocalHostEffectConfig:
    return LocalHostEffectConfig(
        authority=authority or FixedAuthority(),
        reserve=_reserve_config(directory, probe),
    )


async def _open_effect_host(
    tmp_path: Path, *, pool: int = 8 * MIB
) -> tuple[LocalHost, VolumeModelProbe, FixedAuthority]:
    probe = VolumeModelProbe(tmp_path, pool=pool)
    authority = FixedAuthority()
    host = await LocalHost.open(
        principal=_principal(),
        data_directory=tmp_path,
        effects=LocalHostEffectConfig(
            authority=authority, reserve=_reserve_config(tmp_path, probe)
        ),
    )
    return host, probe, authority


async def _seed_session_and_run(host: LocalHost, run_id: UUID) -> UUID:
    session_id = uuid4()
    await host.storage.create_session(SessionRecord(session_id=session_id))
    await host.storage.append_event(
        RunCreatedEvent(session_id=session_id, run_id=run_id, sequence=1, agent_id="test.agent")
    )
    return session_id


def _message(text: str = "reserved") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def _pre_dispatch_request(principal: Principal, run_id: UUID) -> PreDispatchFailureRequest:
    binding = EffectBinding(
        owner_id=principal.owner_id,
        tenant_id=principal.tenant_id,
        run_id=run_id,
        task_id=uuid4(),
        policy_version=POLICY,
        authority_epoch=3,
    )
    return PreDispatchFailureRequest(
        binding=binding,
        effect_id=uuid4(),
        invocation_id=uuid4(),
        attempt_sequence=1,
        claim_digest="a" * 64,
        expected_version=1,
        lease_fence=LeaseFence(holder_id=uuid4(), fence=1, expires_at=NOW + timedelta(hours=1)),
        evidence=EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest="b" * 64,
            observed_at=NOW,
            trusted_executor=True,
        ),
    )


async def test_default_sqlite_host_exposes_no_effect_support(tmp_path: Path) -> None:
    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    try:
        assert host.mode is LocalPersistenceMode.SQLITE
        assert host.capabilities.durable_effect_journal is False
        with pytest.raises(LocalHostEffectUnavailableError) as caught:
            _ = host.effects
        assert caught.value.code == "local_host_effect_unavailable"
    finally:
        await host.close()


async def test_default_sqlite_journal_fails_closed_without_host_authority(
    tmp_path: Path,
) -> None:
    host = await LocalHost.open(principal=_principal(), data_directory=tmp_path)
    try:
        storage = cast(SQLiteStorage, host.storage)
        run_id = uuid4()
        await _seed_session_and_run(host, run_id)
        with pytest.raises(EffectJournalUnavailableError):
            await storage.effect_journal.record_pre_dispatch_failure(
                _pre_dispatch_request(host.principal, run_id)
            )
    finally:
        await host.close()


async def test_memory_mode_stays_ephemeral_and_has_no_effects() -> None:
    host = await LocalHost.open(principal=_principal(), mode=LocalPersistenceMode.MEMORY)
    try:
        assert host.mode is LocalPersistenceMode.MEMORY
        assert host.database_path is None
        assert host.capabilities.durable is False
        with pytest.raises(LocalHostEffectUnavailableError):
            _ = host.effects
    finally:
        await host.close()


async def test_memory_mode_rejects_effect_configuration(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    with pytest.raises(LocalHostEffectUnavailableError):
        await LocalHost.open(
            principal=_principal(),
            mode=LocalPersistenceMode.MEMORY,
            effects=_effect_config(tmp_path, probe),
        )
    assert not (tmp_path / DEFAULT_RESERVE_FILENAME).exists()


def test_effect_config_requires_both_host_owned_members(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    reserve = _reserve_config(tmp_path, probe)
    with pytest.raises(LocalHostConfigurationError):
        LocalHostEffectConfig(authority=FixedAuthority(), reserve=cast(Any, None))
    with pytest.raises(LocalHostConfigurationError):
        LocalHostEffectConfig(authority=cast(Any, object()), reserve=reserve)
    with pytest.raises(LocalHostConfigurationError):
        LocalHostEffectConfig(authority=cast(Any, "policy:trusted"), reserve=reserve)
    with pytest.raises(TypeError):
        LocalHostEffectConfig(authority=FixedAuthority())  # pyright: ignore[reportCallIssue]


def test_effect_config_is_not_model_or_transport_configuration() -> None:
    assert "effects" not in AgentRunConfig.model_fields
    assert "effect_config" not in AgentRunConfig.model_fields
    fields = LocalHostEffectConfig.__dataclass_fields__
    assert set(fields) == {"authority", "reserve"}
    for name in ("authority", "reserve"):
        assert fields[name].type not in {str, int, bool, bytes, dict, list}


async def test_unsupported_reserve_fails_closed_without_a_host(tmp_path: Path) -> None:
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)
    oversized = SQLiteReserveConfig(
        directory=tmp_path,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=MAX_DEMAND + 1,
        critical_demand_bytes=CRITICAL_DEMAND,
    )
    config = LocalHostEffectConfig(authority=FixedAuthority(), reserve=oversized)

    with pytest.raises(SQLiteInitializationError):
        await LocalHost.open(principal=_principal(), data_directory=tmp_path, effects=config)
    assert not (tmp_path / DEFAULT_RESERVE_FILENAME).exists()


async def test_unverified_effect_capability_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _UnverifiedStorage:
        def __init__(self) -> None:
            self.closed = False
            self.effect_journal = object()

        async def capabilities(self) -> PersistenceCapabilities:
            return PersistenceCapabilities(
                durable=True,
                atomic_transitions=True,
                durable_effect_journal=False,
                schema_version=1,
            )

        async def close(self) -> None:
            self.closed = True

    class _Adapter:
        def __init__(self) -> None:
            self.storage = _UnverifiedStorage()

        async def open(
            self, path: str | Path, *, principal: Principal, **options: object
        ) -> _UnverifiedStorage:
            del path, principal, options
            return self.storage

    adapter = _Adapter()
    monkeypatch.setattr(host_module, "SQLiteStorage", adapter)
    probe = VolumeModelProbe(tmp_path, pool=8 * MIB)

    with pytest.raises(PersistenceCapabilityError):
        await LocalHost.open(
            principal=_principal(),
            data_directory=tmp_path,
            effects=_effect_config(tmp_path, probe),
        )
    assert adapter.storage.closed is True


async def test_effect_host_exposes_owner_bound_journal_after_validation(tmp_path: Path) -> None:
    host, _probe, authority = await _open_effect_host(tmp_path)
    try:
        assert host.capabilities.durable_effect_journal is True
        capability = await host.effects.capability()
        assert capability.durable_effect_journal is True
        journal = host.effects.journal
        assert isinstance(journal, SQLiteEffectJournal)
        assert journal.principal == host.principal
        assert journal.principal.owner_id == host.principal.owner_id
        assert journal.principal.tenant_id == host.principal.tenant_id
        assert authority.calls == 0

        session_id = uuid4()
        await host.storage.create_session(SessionRecord(session_id=session_id))
        assert await host.storage.list_messages(session_id) == ()
    finally:
        await host.close()


async def test_another_owner_gets_a_differently_bound_journal(tmp_path: Path) -> None:
    first, _probe, _authority = await _open_effect_host(tmp_path)
    try:
        other = _principal()
        probe = VolumeModelProbe(tmp_path / "sub", pool=8 * MIB)
        (tmp_path / "sub").mkdir()
        other_host = await LocalHost.open(
            principal=other,
            data_directory=tmp_path / "sub",
            effects=_effect_config(tmp_path / "sub", probe),
        )
        try:
            assert first.effects.journal.principal.owner_id != other_host.principal.owner_id
            assert other_host.effects.journal.principal == other_host.principal
            assert other_host.effects.journal.principal.owner_id == other.owner_id
        finally:
            await other_host.close()
    finally:
        await first.close()


async def test_pressure_withdraws_new_work_capability_but_keeps_settlement_seam(
    tmp_path: Path,
) -> None:
    host, probe, authority = await _open_effect_host(tmp_path)
    try:
        run_id = uuid4()
        session_id = await _seed_session_and_run(host, run_id)
        storage = cast(SQLiteStorage, host.storage)
        assert (await host.effects.capability()).durable_effect_journal is True

        # With the reserve present only 1.5 MiB is free: ordinary is denied,
        # then the critical settlement lane frees the reserve under pressure.
        probe.pool = CRITICAL_REQUIRED + RESERVE // 2
        with pytest.raises(SQLiteDiskReserveError):
            await storage.append_message(session_id, _message("ordinary denied"))
        await storage._run_settlement(
            functools.partial(
                sqlite_module._append_message,
                host.principal,
                session_id,
                _message("emergency receipt"),
            )
        )
        assert storage.emergency_reserve_diagnostics().state == "released"
        assert storage.emergency_reserve_diagnostics().verified is False

        # New consequential work is no longer admitted, but the seam remains.
        assert (await host.effects.capability()).durable_effect_journal is False
        assert host.capabilities.durable_effect_journal is True
        journal = host.effects.journal
        assert journal.principal == host.principal

        # Enough headroom for the critical lane, never for ordinary admission.
        probe.pool = CRITICAL_REQUIRED + CHUNK
        with pytest.raises(SQLiteDiskReserveError):
            await storage.append_message(session_id, _message("still blocked"))
        with pytest.raises(EffectJournalDenied):
            await journal.record_pre_dispatch_failure(_pre_dispatch_request(host.principal, run_id))
        assert authority.calls >= 1
    finally:
        await host.close()


async def test_close_releases_effect_host_and_hides_the_seam(tmp_path: Path) -> None:
    host, _probe, _authority = await _open_effect_host(tmp_path)
    reserve_file = tmp_path / DEFAULT_RESERVE_FILENAME
    assert reserve_file.exists()

    await host.close()
    await host.close()

    assert host.closed is True
    assert not reserve_file.exists()
    with pytest.raises(LocalHostClosedError):
        _ = host.effects
    with pytest.raises(LocalHostClosedError):
        _ = host.storage


async def test_cancelled_close_still_releases_the_effect_host(tmp_path: Path) -> None:
    host, _probe, _authority = await _open_effect_host(tmp_path)
    reserve_file = tmp_path / DEFAULT_RESERVE_FILENAME
    release = cast(Any, host)._release
    assert release is not None
    started = asyncio.Event()
    finish = asyncio.Event()

    async def _slow_release() -> None:
        started.set()
        await finish.wait()
        await release()

    cast(Any, host)._release = _slow_release
    task = asyncio.create_task(host.close())
    await started.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert host.closed is True
    support = cast(LocalHostEffectSupport, cast(Any, host)._effects)
    assert support.journal.principal == host.principal
    assert not reserve_file.exists()
    with pytest.raises(LocalHostClosedError):
        _ = host.effects
