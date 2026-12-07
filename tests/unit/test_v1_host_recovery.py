"""Focused tests for host-composed runtime recovery.

Recovery must be an act of the host, not of a caller: the committed lifecycle
state, the exact scoped protected checkpoint, the durable journal snapshot and
the current authority and clock all come from live host capabilities. A host
that was never wired, that runs in memory, that lacks durable effect support,
that is closed, or whose trusted input cannot be read refuses without producing
a proposal and without writing anything.

The positive case drives real temporary SQLite storage, a real protected
artifact checkpoint and a real journal read, then proves the returned object is
only a linked plan: the original run keeps its terminal state and version, no
new run row appears and repeated admission is byte-identical.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.errors import RecordNotFoundError
from yantra.core.events import RunCreatedEvent, RunTransitionEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import ConfigEpoch, DisclosureSurface
from yantra.core.states import RunState
from yantra.runtime.admission import ResourceVector
from yantra.runtime.checkpoint_runtime import (
    CHECKPOINT_DESTINATION,
    CHECKPOINT_PURPOSE,
    CheckpointBoundaryObservation,
    CheckpointRetention,
    CheckpointRuntimeError,
    LocalCheckpointRuntime,
    LocalCheckpointStore,
)
from yantra.runtime.host import (
    HostRecoveryEvidenceError,
    LocalHost,
    LocalHostClosedError,
    LocalHostEffectConfig,
    LocalHostEffectSupport,
    LocalHostRecoveryRequest,
    LocalHostRecoveryUnavailableError,
    LocalPersistenceMode,
    RecoveryEvidenceScope,
    TrustedRecoveryAuthority,
    TrustedRecoveryEvidence,
)
from yantra.runtime.recovery import (
    BudgetEnvelope,
    EffectDisposition,
    EffectReconciliation,
    ReconciliationSource,
    RecoveryCheckpointStateError,
    RecoveryPolicyDriftError,
    RecoveryProposal,
)
from yantra.runtime.recovery_journal import RecoveryAttestationError
from yantra.storage.artifact_bytes import ArtifactByteReader
from yantra.storage.artifact_read import ArtifactAccessTerms, ArtifactAuthoritySample
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.effect_sql import (
    RecoveryEffectScope,
    RecoveryJournalSnapshot,
    read_effect_recovery_evidence,
)
from yantra.storage.sqlite import SQLiteReserveConfig, SQLiteStorage
from yantra.storage.transitions import TransitionRequest

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB

NOW = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
EPOCH = ConfigEpoch(
    version=1,
    schema_version=1,
    preference_digest="a" * 32,
    policy_version=1,
    grant_version=1,
    resource_ceiling_version=1,
)
DEFINITION_ID = "definition:local"
DEFINITION_DIGEST = "b" * 64
POLICY_REF = "policy:local"
POLICY_DIGEST = "c" * 64
AUTHORITY_EPOCH = 1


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


class _FixedClock:
    """Host-owned artifact clock."""

    def now(self) -> datetime:
        return NOW


class _FixedSampler:
    """Trusted artifact sampler reporting the pinned epoch and instant."""

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        assert dependency_ids == ()
        return ArtifactAuthoritySample(
            current=EPOCH,
            current_provider_policy_version=1,
            now=NOW,
            dependencies=(),
        )


class _EffectAuthority:
    """Host-owned trusted clock, policy and epoch for the durable journal."""

    def __init__(self) -> None:
        self.calls = 0

    def sample(self) -> Any:
        from yantra.storage.effect_sql import TrustedAuthority

        self.calls += 1
        return TrustedAuthority(now=NOW, policy_version=POLICY_REF, authority_epoch=AUTHORITY_EPOCH)


class _VolumeModelProbe:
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


def _reserve_config(directory: Path) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=DiskReservePolicy(
            reserve_bytes=RESERVE,
            safety_margin_bytes=MARGIN,
            write_chunk_bytes=CHUNK,
            max_demand_bytes=MAX_DEMAND,
        ),
        probe=_VolumeModelProbe(directory, pool=8 * MIB),
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


def _private_root(tmp_path: Path, name: str = "artifact-root") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def _access() -> ArtifactAccessTerms:
    return ArtifactAccessTerms(
        purpose=CHECKPOINT_PURPOSE,
        destination=CHECKPOINT_DESTINATION,
        surface=DisclosureSurface.LOCAL,
        snapshot=EPOCH,
    )


def _retention(*, task_id: UUID | None = None) -> CheckpointRetention:
    return CheckpointRetention(
        task_id=task_id or uuid4(),
        definition_id=DEFINITION_ID,
        definition_digest=DEFINITION_DIGEST,
        policy_ref=POLICY_REF,
        policy_digest=POLICY_DIGEST,
        authority_epoch=AUTHORITY_EPOCH,
    )


class _Lifecycle:
    """Scripted committed lifecycle read; records every sampled scope."""

    def __init__(self, *, state: RunState = RunState.FAILED) -> None:
        self.state = state
        self.calls: list[tuple[UUID, UUID]] = []

    async def read_run_state(self, *, session_id: UUID, run_id: UUID) -> RunState:
        self.calls.append((session_id, run_id))
        return self.state


class _BrokenLifecycle:
    async def read_run_state(self, *, session_id: UUID, run_id: UUID) -> RunState:
        del session_id, run_id
        raise RuntimeError("lifecycle unavailable")


class _SqlJournalEvidence:
    """Real scoped journal snapshot read over the host's database file."""

    def __init__(self, database_path: Path, principal: Principal) -> None:
        self.database_path = database_path
        self.principal = principal
        self.calls: list[RecoveryEffectScope] = []

    async def read_recovery_evidence(
        self, *, scope: RecoveryEffectScope
    ) -> RecoveryJournalSnapshot:
        self.calls.append(scope)
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            return read_effect_recovery_evidence(connection, principal=self.principal, scope=scope)
        finally:
            connection.close()


class _BrokenEvidence:
    async def read_recovery_evidence(self, *, scope: RecoveryEffectScope) -> Any:
        del scope
        raise RuntimeError("journal unavailable")


class _Authority:
    """Host-owned recovery authority sampler, counting fresh samples."""

    def __init__(self, *, epoch: int = AUTHORITY_EPOCH) -> None:
        self.epoch = epoch
        self.calls = 0

    def sample(self) -> TrustedRecoveryAuthority:
        self.calls += 1
        return TrustedRecoveryAuthority(
            definition_id=DEFINITION_ID,
            definition_digest=DEFINITION_DIGEST,
            policy_ref=POLICY_REF,
            policy_digest=POLICY_DIGEST,
            authority_epoch=self.epoch,
            now=NOW,
        )


class _CurrentEvidence:
    """Host-owned reader of current approvals, references and settlements.

    It records the exact scope and epoch the host asked about and can be told
    to answer for a different scope or epoch, which the host must refuse.
    """

    def __init__(
        self,
        *,
        approvals: tuple[Any, ...] = (),
        retained_evidence: tuple[str, ...] = (),
        reconciliations: tuple[EffectReconciliation, ...] = (),
        epoch: int | None = None,
        scope: RecoveryEvidenceScope | None = None,
    ) -> None:
        self.approvals = approvals
        self.retained_evidence = retained_evidence
        self.reconciliations = reconciliations
        self.epoch = epoch
        self.scope = scope
        self.calls: list[tuple[RecoveryEvidenceScope, int]] = []

    async def read_current_evidence(
        self, *, scope: RecoveryEvidenceScope, authority_epoch: int
    ) -> TrustedRecoveryEvidence:
        self.calls.append((scope, authority_epoch))
        return TrustedRecoveryEvidence(
            scope=self.scope or scope,
            authority_epoch=authority_epoch if self.epoch is None else self.epoch,
            approvals=self.approvals,
            retained_evidence=self.retained_evidence,
            reconciliations=self.reconciliations,
        )


class _BrokenCurrentEvidence:
    async def read_current_evidence(
        self, *, scope: RecoveryEvidenceScope, authority_epoch: int
    ) -> Any:
        del scope, authority_epoch
        raise RuntimeError("current evidence unavailable")


class _Opened:
    """One composed host with a real protected checkpoint and journal read."""

    def __init__(
        self,
        *,
        host: LocalHost,
        storage: SQLiteStorage,
        runtime: LocalCheckpointRuntime,
        store: LocalCheckpointStore,
        database_path: Path,
        root: Path,
        lifecycle: _Lifecycle,
        evidence: _SqlJournalEvidence,
        authority: _Authority,
        current_evidence: _CurrentEvidence,
    ) -> None:
        self.host = host
        self.storage = storage
        self.runtime = runtime
        self.store = store
        self.database_path = database_path
        self.root = root
        self.lifecycle = lifecycle
        self.evidence = evidence
        self.authority = authority
        self.current_evidence = current_evidence


@asynccontextmanager
async def _opened(
    tmp_path: Path,
    *,
    principal: Principal | None = None,
    with_effects: bool = True,
    lifecycle: Any | None = None,
    evidence: Any | None = None,
    authority: Any | None = None,
    current_evidence: Any | None = None,
    verifier: Any | None = None,
    compose: bool = True,
) -> AsyncGenerator[_Opened]:
    who = principal or _principal()
    root = _private_root(tmp_path)
    database_path = tmp_path / "local.db"
    storage = await SQLiteStorage.open(
        database_path,
        principal=who,
        artifact_root=root,
        artifact_clock=_FixedClock(),
        emergency_reserve=_reserve_config(tmp_path),
        effect_authority=_EffectAuthority(),
    )
    host = LocalHost(
        principal=who,
        mode=LocalPersistenceMode.SQLITE,
        storage=storage,
        capabilities=await storage.capabilities(),
        database_path=database_path,
        release=storage.close,
        effects=LocalHostEffectSupport(journal=storage.effect_journal, storage=storage)
        if with_effects
        else None,
    )
    reader = ArtifactByteReader.open(root)
    store = LocalCheckpointStore(
        storage.artifacts,
        reader=reader,
        sampler=_FixedSampler(),
        access=_access(),
    )
    runtime = LocalCheckpointRuntime(
        principal=who,
        storage=storage,
        store=store,
        retention=_retention(),
    )
    scripted_lifecycle = lifecycle or _Lifecycle()
    scripted_evidence = evidence or _SqlJournalEvidence(database_path, who)
    scripted_authority = authority or _Authority()
    scripted_current = current_evidence or _CurrentEvidence()
    opened = _Opened(
        host=host,
        storage=storage,
        runtime=runtime,
        store=store,
        database_path=database_path,
        root=root,
        lifecycle=scripted_lifecycle,
        evidence=scripted_evidence,
        authority=scripted_authority,
        current_evidence=scripted_current,
    )
    if compose:
        host.compose_recovery(
            checkpoints=runtime,
            lifecycle=scripted_lifecycle,
            evidence=scripted_evidence,
            authority=scripted_authority,
            current_evidence=scripted_current,
            reconciliation_authority=verifier,
        )
    try:
        yield opened
    finally:
        await store.aclose()
        await host.close()


@asynccontextmanager
async def _public_opened(
    tmp_path: Path,
    *,
    principal: Principal | None = None,
    with_effects: bool = True,
    compose: bool = True,
) -> AsyncGenerator[_Opened]:
    """Open the public ``LocalHost`` entry over real temporary SQLite.

    The host creates the lifecycle and journal-evidence read ports itself; this
    fixture never hands recovery a raw connection or an alternative principal.
    A verified checkpoint store is still composed from the host's own artifact
    surface, because retention and the protected boundary are host inputs.
    """
    who = principal or _principal()
    root = _private_root(tmp_path)
    effects = (
        LocalHostEffectConfig(authority=_EffectAuthority(), reserve=_reserve_config(tmp_path))
        if with_effects
        else None
    )
    host = await LocalHost.open(
        principal=who,
        data_directory=tmp_path,
        effects=effects,
        artifact_root=root,
        artifact_clock=_FixedClock(),
    )
    storage = host.storage
    assert isinstance(storage, SQLiteStorage)
    store = LocalCheckpointStore(
        storage.artifacts,
        reader=ArtifactByteReader.open(root),
        sampler=_FixedSampler(),
        access=_access(),
    )
    runtime = LocalCheckpointRuntime(
        principal=who,
        storage=storage,
        store=store,
        retention=_retention(),
    )
    opened = _Opened(
        host=host,
        storage=storage,
        runtime=runtime,
        store=store,
        database_path=tmp_path / "yantra.db",
        root=root,
        lifecycle=_Lifecycle(),
        evidence=_SqlJournalEvidence(tmp_path / "yantra.db", who),
        authority=_Authority(),
        current_evidence=_CurrentEvidence(),
    )
    if compose:
        host.compose_recovery(checkpoints=runtime, authority=opened.authority)
    try:
        yield opened
    finally:
        await store.aclose()
        await host.close()


def _query(database_path: Path, statement: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(database_path, timeout=5.0)
    try:
        return list(connection.execute(statement).fetchall())
    finally:
        connection.close()


def _event(session_id: UUID, run_id: UUID, sequence: int, state: RunState) -> RunTransitionEvent:
    return RunTransitionEvent(
        session_id=session_id,
        run_id=run_id,
        sequence=sequence,
        activity=state.value,
        state=state,
    )


async def _seed_terminal_run(opened: _Opened, principal: Principal) -> tuple[UUID, UUID, UUID]:
    """Commit a checkpoint at WAITING_FOR_MODEL, then settle the run as FAILED.

    The committed checkpoint therefore describes a boundary state that the live
    run no longer has, which is exactly the recovery case: the retained
    document, not the caller, must supply the boundary state.
    """
    session_id = uuid4()
    run_id = uuid4()
    await opened.host.storage.create_session(SessionRecord(session_id=session_id))
    await opened.host.storage.append_event(
        RunCreatedEvent(session_id=session_id, run_id=run_id, sequence=1, agent_id="test.agent")
    )
    await opened.host.storage.transition(
        TransitionRequest.for_principal(
            principal,
            session_id=session_id,
            run_id=run_id,
            current_state=RunState.CREATED,
            next_state=RunState.READY,
            expected_version=0,
            next_version=1,
            expected_event_sequence=2,
            event=_event(session_id, run_id, 2, RunState.READY),
            idempotency_key=f"run-transition:{run_id}:2",
        )
    )
    await opened.host.storage.transition(
        TransitionRequest.for_principal(
            principal,
            session_id=session_id,
            run_id=run_id,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            expected_version=1,
            next_version=2,
            expected_event_sequence=3,
            event=_event(session_id, run_id, 3, RunState.RUNNING),
            idempotency_key=f"run-transition:{run_id}:3",
        )
    )
    waiting = TransitionRequest.for_principal(
        principal,
        session_id=session_id,
        run_id=run_id,
        current_state=RunState.RUNNING,
        next_state=RunState.WAITING_FOR_MODEL,
        expected_version=2,
        next_version=3,
        expected_event_sequence=4,
        event=_event(session_id, run_id, 4, RunState.WAITING_FOR_MODEL),
        idempotency_key=f"run-transition:{run_id}:4",
    )
    bound = await opened.runtime.attach(
        waiting,
        observation=CheckpointBoundaryObservation(
            pending_external_attempts=0,
            model_stream_open=False,
            remaining_budget=BudgetEnvelope(resources=ResourceVector(provider_requests=1000)),
        ),
    )
    await opened.host.storage.transition(bound)
    await opened.host.storage.transition(
        TransitionRequest.for_principal(
            principal,
            session_id=session_id,
            run_id=run_id,
            current_state=RunState.WAITING_FOR_MODEL,
            next_state=RunState.FAILED,
            expected_version=3,
            next_version=4,
            expected_event_sequence=5,
            event=_event(session_id, run_id, 5, RunState.FAILED),
            idempotency_key=f"run-transition:{run_id}:5",
        )
    )
    checkpoint_id = UUID(
        _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
    )
    return session_id, run_id, checkpoint_id


def _request(
    session_id: UUID,
    run_id: UUID,
    checkpoint_id: UUID,
    **overrides: Any,
) -> LocalHostRecoveryRequest:
    values: dict[str, Any] = {
        "session_id": session_id,
        "run_id": run_id,
        "checkpoint_id": checkpoint_id,
        "new_run_id": uuid4(),
        "allocation": BudgetEnvelope(resources=ResourceVector(provider_requests=100)),
    }
    values.update(overrides)
    return LocalHostRecoveryRequest(**values)


async def test_unwired_host_refuses_recovery(tmp_path: Path) -> None:
    async with _opened(tmp_path, compose=False) as opened:
        with pytest.raises(LocalHostRecoveryUnavailableError):
            _ = opened.host.recovery
        with pytest.raises(LocalHostRecoveryUnavailableError):
            await opened.host.propose_recovery(_request(uuid4(), uuid4(), uuid4()))


async def test_memory_host_cannot_compose_recovery() -> None:
    host = await LocalHost.open(principal=_principal(), mode=LocalPersistenceMode.MEMORY)
    try:
        with pytest.raises(LocalHostRecoveryUnavailableError):
            host.compose_recovery(
                checkpoints=None,  # pyright: ignore[reportArgumentType]
                lifecycle=_Lifecycle(),
                evidence=_BrokenEvidence(),
                authority=_Authority(),
            )
    finally:
        await host.close()


async def test_host_without_effect_support_cannot_compose_recovery(tmp_path: Path) -> None:
    async with _opened(tmp_path, with_effects=False, compose=False) as opened:
        with pytest.raises(LocalHostRecoveryUnavailableError):
            opened.host.compose_recovery(
                checkpoints=opened.runtime,
                lifecycle=opened.lifecycle,
                evidence=opened.evidence,
                authority=opened.authority,
            )


async def test_second_composition_is_refused(tmp_path: Path) -> None:
    async with _opened(tmp_path) as opened:
        with pytest.raises(LocalHostRecoveryUnavailableError):
            opened.host.compose_recovery(
                checkpoints=opened.runtime,
                lifecycle=opened.lifecycle,
                evidence=opened.evidence,
                authority=opened.authority,
            )


async def test_closed_host_refuses_recovery(tmp_path: Path) -> None:
    async with _opened(tmp_path) as opened:
        host = opened.host
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, host.principal)
        request = _request(session_id, run_id, checkpoint_id)
    from yantra.runtime.host import LocalHostClosedError

    with pytest.raises(LocalHostClosedError):
        await host.propose_recovery(request)


async def test_foreign_checkpoint_reader_is_refused(tmp_path: Path) -> None:
    other_root = _private_root(tmp_path, "other-root")
    other_path = tmp_path / "other.db"
    other_storage = await SQLiteStorage.open(
        other_path,
        principal=_principal(),
        artifact_root=other_root,
        artifact_clock=_FixedClock(),
    )
    other_store = LocalCheckpointStore(
        other_storage.artifacts,
        reader=ArtifactByteReader.open(other_root),
        sampler=_FixedSampler(),
        access=_access(),
    )
    other_runtime = LocalCheckpointRuntime(
        principal=other_storage.principal,
        storage=other_storage,
        store=other_store,
        retention=_retention(),
    )
    try:
        async with _opened(tmp_path, compose=False) as opened:
            with pytest.raises(LocalHostRecoveryUnavailableError):
                opened.host.compose_recovery(
                    checkpoints=other_runtime,
                    lifecycle=opened.lifecycle,
                    evidence=opened.evidence,
                    authority=opened.authority,
                )
    finally:
        await other_store.aclose()
        await other_storage.close()


@pytest.mark.parametrize("state", [RunState.RUNNING, RunState.WAITING_FOR_APPROVAL])
async def test_active_run_is_refused_without_writing(tmp_path: Path, state: RunState) -> None:
    lifecycle = _Lifecycle(state=state)
    async with _opened(tmp_path, lifecycle=lifecycle) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        before = _query(opened.database_path, "SELECT state, state_version FROM run_state")
        with pytest.raises(RecoveryCheckpointStateError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))
        assert _query(opened.database_path, "SELECT state, state_version FROM run_state") == before


async def test_completed_run_is_refused(tmp_path: Path) -> None:
    lifecycle = _Lifecycle(state=RunState.COMPLETED)
    async with _opened(tmp_path, lifecycle=lifecycle) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(RecoveryCheckpointStateError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_unavailable_lifecycle_evidence_refuses(tmp_path: Path) -> None:
    async with _opened(tmp_path, lifecycle=_BrokenLifecycle()) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_unavailable_journal_evidence_refuses(tmp_path: Path) -> None:
    async with _opened(tmp_path, evidence=_BrokenEvidence()) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_checkpoint_from_another_run_is_refused(tmp_path: Path) -> None:
    async with _opened(tmp_path) as opened:
        session_id, _, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(CheckpointRuntimeError):
            await opened.host.propose_recovery(_request(session_id, uuid4(), checkpoint_id))


async def test_verified_input_yields_linked_proposal(tmp_path: Path) -> None:
    async with _opened(tmp_path) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        before_run_state = _query(
            opened.database_path, "SELECT state, state_version FROM run_state"
        )
        before_runs = _query(opened.database_path, "SELECT count(*) FROM run_state")
        before_checkpoints = _query(opened.database_path, "SELECT count(*) FROM checkpoints")

        request = _request(session_id, run_id, checkpoint_id)
        proposal = await opened.host.propose_recovery(request)

        assert isinstance(proposal, RecoveryProposal)
        assert proposal.new_run_id == request.new_run_id
        assert proposal.original_run_id == run_id
        assert proposal.session_id == session_id
        assert proposal.checkpoint_id == checkpoint_id
        assert proposal.source_state is RunState.WAITING_FOR_MODEL
        assert proposal.source_state_version == 3
        assert proposal.event_cursor == 4
        assert proposal.reopens_original is False
        assert proposal.allocation == request.allocation
        assert (
            _query(opened.database_path, "SELECT state, state_version FROM run_state")
            == before_run_state
        )
        assert _query(opened.database_path, "SELECT count(*) FROM run_state") == before_runs
        assert (
            _query(opened.database_path, "SELECT count(*) FROM checkpoints") == before_checkpoints
        )
        # The host sampled current authority around the current evidence read.
        assert opened.authority.calls == 2
        assert opened.lifecycle.calls == [(session_id, run_id)]
        assert [scope.run_id for scope in opened.evidence.calls] == [run_id]
        assert opened.current_evidence.calls == [
            (
                RecoveryEvidenceScope(
                    owner_id=opened.host.principal.owner_id,
                    tenant_id=opened.host.principal.tenant_id,
                    run_id=run_id,
                    task_id=opened.runtime.retention.task_id,
                ),
                AUTHORITY_EPOCH,
            )
        ]


async def test_repeated_admission_is_identical_and_writes_nothing(tmp_path: Path) -> None:
    async with _opened(tmp_path) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        request = _request(session_id, run_id, checkpoint_id)
        first = await opened.host.propose_recovery(request)
        second = await opened.host.propose_recovery(request)

        assert first.proposal_digest == second.proposal_digest
        assert first.reopens_original is False and second.reopens_original is False
        assert _query(opened.database_path, "SELECT count(*) FROM run_state") == [(1,)]
        assert opened.authority.calls == 4


async def test_authority_drift_is_refused_from_a_fresh_sample(tmp_path: Path) -> None:
    authority = _Authority()
    async with _opened(tmp_path, authority=authority) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        request = _request(session_id, run_id, checkpoint_id)
        await opened.host.propose_recovery(request)

        authority.epoch = AUTHORITY_EPOCH + 1
        with pytest.raises(RecoveryPolicyDriftError):
            await opened.host.propose_recovery(request)
        assert authority.calls == 4


async def test_authority_change_during_current_evidence_read_refuses(tmp_path: Path) -> None:
    authority = _Authority()

    class ChangingEvidence(_CurrentEvidence):
        async def read_current_evidence(
            self, *, scope: RecoveryEvidenceScope, authority_epoch: int
        ) -> TrustedRecoveryEvidence:
            evidence = await super().read_current_evidence(
                scope=scope, authority_epoch=authority_epoch
            )
            authority.epoch += 1
            return evidence

    async with _opened(
        tmp_path, authority=authority, current_evidence=ChangingEvidence()
    ) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(RecoveryPolicyDriftError, match="changed while reading"):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_reconciliation_without_host_verifier_is_refused(tmp_path: Path) -> None:
    reconciliation = EffectReconciliation(
        owner_id=uuid4(),
        tenant_id=uuid4(),
        run_id=uuid4(),
        task_id=uuid4(),
        effect_id=uuid4(),
        attempt_id=uuid4(),
        attempt_sequence=1,
        claim_digest="d" * 64,
        disposition=EffectDisposition.CONFIRMED,
        source=ReconciliationSource.PROVIDER_RECEIPT,
        evidence_digest="e" * 64,
        observed_at=NOW,
        expires_at=datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
    )
    current = _CurrentEvidence(reconciliations=(reconciliation,))
    async with _opened(tmp_path, current_evidence=current) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(RecoveryAttestationError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))
        # The settlement reached admission through the host reader only.
        assert len(current.calls) == 1


async def test_unavailable_current_evidence_refuses(tmp_path: Path) -> None:
    async with _opened(tmp_path, current_evidence=_BrokenCurrentEvidence()) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_stale_current_evidence_epoch_refuses(tmp_path: Path) -> None:
    current = _CurrentEvidence(epoch=AUTHORITY_EPOCH - 1)
    async with _opened(tmp_path, current_evidence=current) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(RecoveryPolicyDriftError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


async def test_current_evidence_from_another_scope_refuses(tmp_path: Path) -> None:
    scope = RecoveryEvidenceScope(
        owner_id=uuid4(), tenant_id=uuid4(), run_id=uuid4(), task_id=uuid4()
    )
    async with _opened(tmp_path, current_evidence=_CurrentEvidence(scope=scope)) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))


def test_request_cannot_supply_trusted_recovery_inputs() -> None:
    for forbidden in (
        "snapshot",
        "checkpoint",
        "retained",
        "authority",
        "original_state",
        "now",
        "principal",
        "approvals",
        "retained_evidence",
        "reconciliations",
    ):
        assert forbidden not in LocalHostRecoveryRequest.model_fields
    with pytest.raises(ValidationError):
        LocalHostRecoveryRequest.model_validate(
            {
                "session_id": str(uuid4()),
                "run_id": str(uuid4()),
                "checkpoint_id": str(uuid4()),
                "new_run_id": str(uuid4()),
                "allocation": BudgetEnvelope().model_dump(mode="python"),
                "original_state": RunState.FAILED.value,
            }
        )


def test_request_cannot_assert_approvals_or_settlement() -> None:
    """A parsed request cannot fabricate a current approval or settlement."""
    with pytest.raises(ValidationError):
        LocalHostRecoveryRequest.model_validate(
            {
                "session_id": str(uuid4()),
                "run_id": str(uuid4()),
                "checkpoint_id": str(uuid4()),
                "new_run_id": str(uuid4()),
                "allocation": BudgetEnvelope().model_dump(mode="python"),
                "approvals": [],
            }
        )
    with pytest.raises(ValidationError):
        LocalHostRecoveryRequest.model_validate(
            {
                "session_id": str(uuid4()),
                "run_id": str(uuid4()),
                "checkpoint_id": str(uuid4()),
                "new_run_id": str(uuid4()),
                "allocation": BudgetEnvelope().model_dump(mode="python"),
                "reconciliations": [],
            }
        )


def test_request_rejects_reusing_the_original_run_id() -> None:
    run_id = uuid4()
    with pytest.raises(ValidationError):
        LocalHostRecoveryRequest(
            session_id=uuid4(),
            run_id=run_id,
            checkpoint_id=uuid4(),
            new_run_id=run_id,
            allocation=BudgetEnvelope(),
        )


async def test_public_host_creates_real_sqlite_recovery_reads(tmp_path: Path) -> None:
    """The public entry binds scoped lifecycle and bounded journal reads itself."""
    async with _public_opened(tmp_path) as opened:
        session_id, run_id, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        storage = opened.host.storage
        assert isinstance(storage, SQLiteStorage)

        # The host-created lifecycle port reads the exact committed state...
        assert await storage.read_run_state(session_id=session_id, run_id=run_id) is RunState.FAILED
        # ...and refuses a session outside the bound principal scope.
        with pytest.raises(RecordNotFoundError):
            await storage.read_run_state(session_id=uuid4(), run_id=run_id)
        # ...and refuses a run bound to another session.
        with pytest.raises(RecordNotFoundError):
            await storage.read_run_state(session_id=uuid4(), run_id=uuid4())

        scope = RecoveryEffectScope(
            owner_id=opened.host.principal.owner_id,
            tenant_id=opened.host.principal.tenant_id,
            run_id=run_id,
        )
        snapshot = await storage.read_recovery_evidence(scope=scope)
        assert isinstance(snapshot, RecoveryJournalSnapshot)
        assert (snapshot.scope.owner_id, snapshot.scope.tenant_id) == (
            scope.owner_id,
            scope.tenant_id,
        )
        assert snapshot.effects == ()

        before_runs = _query(opened.database_path, "SELECT count(*) FROM run_state")
        proposal = await opened.host.propose_recovery(_request(session_id, run_id, checkpoint_id))
        assert isinstance(proposal, RecoveryProposal)
        assert proposal.original_run_id == run_id
        assert proposal.checkpoint_id == checkpoint_id
        assert proposal.source_state is RunState.WAITING_FOR_MODEL
        assert proposal.reopens_original is False
        assert _query(opened.database_path, "SELECT count(*) FROM run_state") == before_runs


async def test_public_host_denies_foreign_scope(tmp_path: Path) -> None:
    async with _public_opened(tmp_path) as opened:
        _, run_id, _ = await _seed_terminal_run(opened, opened.host.principal)
        # A request naming another session cannot read this principal's journal
        # or lifecycle; the host reads refuse it rather than substituting data.
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(uuid4(), run_id, uuid4()))


async def test_public_host_denies_absent_run(tmp_path: Path) -> None:
    async with _public_opened(tmp_path) as opened:
        session_id, _, checkpoint_id = await _seed_terminal_run(opened, opened.host.principal)
        with pytest.raises(HostRecoveryEvidenceError):
            await opened.host.propose_recovery(_request(session_id, uuid4(), checkpoint_id))


async def test_closed_host_refuses_host_created_composition(tmp_path: Path) -> None:
    async with _public_opened(tmp_path, compose=False) as opened:
        await opened.host.close()
        with pytest.raises(LocalHostClosedError):
            opened.host.compose_recovery(checkpoints=opened.runtime, authority=opened.authority)


async def test_public_host_without_effects_refuses_composition(tmp_path: Path) -> None:
    async with _public_opened(tmp_path, with_effects=False, compose=False) as opened:
        with pytest.raises(LocalHostRecoveryUnavailableError):
            opened.host.compose_recovery(checkpoints=opened.runtime, authority=opened.authority)


async def test_artifact_root_requires_a_trusted_clock(tmp_path: Path) -> None:
    """Partial checkpoint-artifact configuration is refused, not inferred."""
    from yantra.runtime.host import LocalHostConfigurationError

    with pytest.raises(LocalHostConfigurationError):
        await LocalHost.open(
            principal=_principal(),
            data_directory=tmp_path,
            artifact_root=_private_root(tmp_path),
        )
