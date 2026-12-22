"""Unknown effects are recorded conservatively and never automatically retried."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.runtime.durable_effects import (
    DurableEffectCoordinator,
    DurableEffectStatus,
    ExecutorReceipt,
    SealedDispatch,
)
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import DiskReservePolicy, SpaceSample
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AuthorizeAttemptRequest,
    EffectBinding,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    ReceiptOutcome,
    UncertaintyReason,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    LeaseProvisioningRequest,
    TrustedAuthority,
)
from yantra.storage.sqlite import SQLiteReserveConfig, SQLiteStorage
from yantra.storage.sqlite_effects import SQLiteEffectJournal
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalPreviewArgument,
    ApprovalRequest,
    ApprovalStatus,
    approval_preview_digest,
)
from yantra.tools.execution import ExactDispatchBinding
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactPolicyDecision,
    GrantProposal,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    ToolRiskLevel,
    proposal_digest,
)

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM_ID = UUID("00000000-0000-4000-8000-0000000000a7")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000c1")
SESSION = UUID("00000000-0000-4000-8000-0000000000c2")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)
RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
BOUND_DIGEST = proposal_digest(
    GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    ),
    POLICY,
)

MIB = 1024 * 1024
RESERVE = MIB
MARGIN = MIB
CHUNK = 64 * 1024


def _principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def _binding() -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def _proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _decision() -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=BOUND_DIGEST,
        conditions=frozenset(),
    )


def _effect() -> LogicalEffect:
    return LogicalEffect(
        effect_id=EFFECT,
        binding=_binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=BOUND_DIGEST,
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def _preview() -> ApprovalPreview:
    return ApprovalPreview(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        resource_kind=RESOURCE.kind,
        resource=RESOURCE.identifier,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
        required_scopes=frozenset({SCOPE}),
        arguments=(ApprovalPreviewArgument(name="body", value="synthetic preview"),),
        consequences="Creates state outside this machine on the selected account.",
        execution_id=INVOCATION,
        arguments_sha256=DIGEST_A,
        proposal_digest=BOUND_DIGEST,
        expires_at=T_EXPIRES,
    )


def _approval_request() -> ApprovalRequest:
    candidate = _proposal()
    return ApprovalRequest(
        request_id=APPROVAL,
        run_id=RUN,
        session_id=SESSION,
        invocation_id=INVOCATION,
        tool_name=candidate.tool_name,
        definition_identity=1,
        required_scopes=candidate.required_scopes,
        risk_level=ToolRiskLevel.LOW,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256=DIGEST_A,
        authorization_sha256=DIGEST_B,
        exact_binding=ExactDispatchBinding(
            principal_id=OWNER,
            policy_version=POLICY,
            authority_epoch=3,
            proposal=candidate,
            decision=_decision(),
        ),
        expires_at=T_EXPIRES,
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        preview=_preview(),
    )


def _approval_decision() -> ApprovalDecision:
    return ApprovalDecision(
        request_id=APPROVAL,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=DIGEST_B,
        approver_principal_id=OWNER,
        approver_tenant_id=TENANT,
        approver_instance_id=INSTANCE,
        execution_id=INVOCATION,
        preview_sha256=approval_preview_digest(_preview()),
    )


def _authorize_request(lease: LeaseFence) -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_effect(),
        proposal=_proposal(),
        decision=_decision(),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=lease,
        expected_version=0,
        authorized_at=T0,
    )


class _VolumeProbe:
    def __init__(self, directory: Path, pool: int) -> None:
        self.directory = directory
        self.pool = pool

    def __call__(self, path: str) -> SpaceSample:
        del path
        from yantra.storage.disk_reserve import DEFAULT_RESERVE_FILENAME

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
            max_demand_bytes=4 * MIB,
        ),
        probe=_VolumeProbe(directory, pool=8 * MIB),
        ordinary_demand_bytes=MIB,
        critical_demand_bytes=MIB,
    )


class _FixedAuthority:
    def sample(self) -> TrustedAuthority:
        return TrustedAuthority(now=T0, policy_version=POLICY, authority_epoch=3)


@asynccontextmanager
async def _opened(path: Path) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=_principal(),
        emergency_reserve=_reserve_config(path.parent),
        effect_authority=_FixedAuthority(),
    )
    try:
        await storage.create_session(SessionRecord(session_id=SESSION))
        await storage.append_event(
            RunCreatedEvent(
                session_id=SESSION,
                run_id=RUN,
                sequence=1,
                agent_id="test.agent",
            )
        )
        yield storage
    finally:
        await storage.close()


async def _provision(journal: SQLiteEffectJournal) -> LeaseFence:
    lease = await journal.provision_lease_fence(
        LeaseProvisioningRequest(
            binding=_binding(),
            holder_id=HOLDER,
            expected_fence=0,
            expires_at=T_LATER,
        )
    )
    await journal.persist_trusted_approval(
        _approval_request(),
        _approval_decision(),
        binding=_binding(),
    )
    return lease


class _RecordingExecutor:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
    ) -> None:
        self.error = error
        self.gate = gate
        self.started = started
        self.calls: list[SealedDispatch] = []
        self.cancelled = False

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        del deadline
        self.calls.append(dispatch)
        if self.started is not None:
            self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        raise AssertionError("test executor must fail or be cancelled")


def _counts(path: Path) -> dict[str, int]:
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        tables = (
            "effect_journal_attempt",
            "effect_journal_outbound_intent",
            "effect_journal_settlement",
        )
        counts: dict[str, int] = {}
        for table in tables:
            row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = int(row[0]) if row is not None else 0
        return counts
    finally:
        connection.close()


async def test_executor_failure_after_redemption_records_unknown_once(tmp_path: Path) -> None:
    path = tmp_path / "unknown.db"
    executor = _RecordingExecutor(error=TimeoutError("provider timed out"))
    async with _opened(path) as storage:
        journal = storage.effect_journal
        lease = await _provision(journal)
        coordinator = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)
        deadline = asyncio.get_running_loop().time() + 10.0
        result = await coordinator.execute(
            _authorize_request(lease),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=deadline,
        )
        assert result.status is DurableEffectStatus.UNKNOWN
        assert result.uncertainty_recorded is True
        assert result.uncertainty_reason is UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN
        assert result.settlement is not None
        assert result.settlement.receipt.outcome is ReceiptOutcome.UNKNOWN
        assert result.settlement.receipt.evidence.kind is EvidenceKind.DISPATCH_UNCERTAIN
        assert len(executor.calls) == 1

        # A second invocation of the same exhausted claim is refused and never retried.
        with pytest.raises(EffectJournalConflict):
            await coordinator.execute(
                _authorize_request(lease),
                invocation_id=INVOCATION,
                claim_id=CLAIM_ID,
                deadline=asyncio.get_running_loop().time() + 10.0,
            )
        assert len(executor.calls) == 1
    counts = _counts(path)
    assert counts["effect_journal_attempt"] == 1
    assert counts["effect_journal_outbound_intent"] == 1
    assert counts["effect_journal_settlement"] == 1


async def test_caller_cancellation_during_dispatch_records_unknown_then_raises(
    tmp_path: Path,
) -> None:
    path = tmp_path / "cancel.db"
    gate = asyncio.Event()
    started = asyncio.Event()
    executor = _RecordingExecutor(gate=gate, started=started)
    async with _opened(path) as storage:
        journal = storage.effect_journal
        lease = await _provision(journal)
        coordinator = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)
        task = asyncio.create_task(
            coordinator.execute(
                _authorize_request(lease),
                invocation_id=INVOCATION,
                claim_id=CLAIM_ID,
                deadline=asyncio.get_running_loop().time() + 10.0,
            )
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert executor.cancelled is True
        assert len(executor.calls) == 1
    counts = _counts(path)
    assert counts["effect_journal_attempt"] == 1
    assert counts["effect_journal_outbound_intent"] == 1
    assert counts["effect_journal_settlement"] == 1
