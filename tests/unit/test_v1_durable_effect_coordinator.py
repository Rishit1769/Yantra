"""Red-first fixtures for the host-only durable effect coordinator.

These tests join transactions A, B and C for one exact approved effect through
the real SQLite journal and a controlled in-process executor. Nothing here
contacts a provider, mints a claim twice, retries automatically or runs a SQL
transaction while the executor is invoked.
"""

from __future__ import annotations

import asyncio
import gc
import os
import sqlite3
import warnings
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest

from yantra.core.events import RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.runtime.durable_effects import (
    MAX_SETTLEMENT_ALLOWANCE_SECONDS,
    DurableEffectCancelled,
    DurableEffectCoordinator,
    DurableEffectDeadlineExceeded,
    DurableEffectIntegrityError,
    DurableEffectResult,
    DurableEffectStatus,
    ExecutorReceipt,
    SealedDispatch,
)
from yantra.storage.base import SessionRecord
from yantra.storage.disk_reserve import DiskReservePolicy, SpaceSample
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaim,
    DispatchClaimState,
    EffectAttempt,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    OutboundIntent,
    ReceiptOutcome,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    RetryAuthority,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    UncertaintyReason,
)
from yantra.storage.effect_sql import (
    EffectJournalConflict,
    EffectJournalDenied,
    EffectJournalError,
    LeaseProvisioningRequest,
    OriginalRetryGrant,
    PreDispatchFailureReceipt,
    PreDispatchFailureRequest,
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
DIGEST_C = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")
OTHER_RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0002")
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
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB


# ---------------------------------------------------------------------------
# Contract builders
# ---------------------------------------------------------------------------


def principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def binding() -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def decision() -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=BOUND_DIGEST,
        conditions=frozenset(),
    )


def fence() -> LeaseFence:
    return LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER)


def effect() -> LogicalEffect:
    return LogicalEffect(
        effect_id=EFFECT,
        binding=binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=BOUND_DIGEST,
        idempotency_reference=DIGEST_B,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def authorize_request() -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect(),
        proposal=proposal(),
        decision=decision(),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=T_EXPIRES,
            state=ApprovalState.GRANTED,
        ),
        lease_fence=fence(),
        expected_version=0,
        authorized_at=T0,
    )


def claim(
    *,
    expires_at: datetime = T_EXPIRES,
    invocation_id: UUID = INVOCATION,
    claim_id: UUID = CLAIM_ID,
) -> DispatchClaim:
    return DispatchClaim(
        claim_id=claim_id,
        effect_id=EFFECT,
        invocation_id=invocation_id,
        attempt_sequence=1,
        binding=binding(),
        proposal_digest=BOUND_DIGEST,
        lease_fence=fence(),
        issued_at=T0,
        expires_at=expires_at,
    )


def authorization(dispatch_claim: DispatchClaim) -> AuthorizeAttemptReceipt:
    return AuthorizeAttemptReceipt(
        committed_version=1,
        effect_state=EffectState.AUTHORIZED,
        attempt=EffectAttempt(
            invocation_id=dispatch_claim.invocation_id,
            effect_id=EFFECT,
            sequence=dispatch_claim.attempt_sequence,
            state=AttemptState.CLAIMED,
            claim_digest=dispatch_claim.digest(),
            recorded_at=T0,
            updated_at=T0,
        ),
        claim=dispatch_claim,
        event_sequence=1,
    )


def redemption(
    dispatch_claim: DispatchClaim,
    *,
    target: CanonicalResource = RESOURCE,
    operation: str = "mail.create_draft",
) -> RedeemClaimReceipt:
    return RedeemClaimReceipt(
        committed_version=2,
        effect_state=EffectState.IN_PROGRESS,
        claim_digest=dispatch_claim.digest(),
        claim_state=DispatchClaimState.REDEEMED,
        attempt_state=AttemptState.REDEEMED,
        outbound_intent=OutboundIntent(
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=dispatch_claim.digest(),
            target=target,
            operation=operation,
            idempotency_reference=DIGEST_B,
            created_at=T0,
        ),
    )


def accepted_receipt() -> ExecutorReceipt:
    return ExecutorReceipt(
        outcome=ReceiptOutcome.ACCEPTED,
        evidence=EffectEvidence(
            kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
            evidence_digest=DIGEST_C,
            observed_at=T0,
            provider_reference="provider-message-1",
        ),
    )


def _retry_authority() -> RetryAuthority:
    return RetryAuthority(
        proposal_digest=BOUND_DIGEST,
        policy_version=POLICY,
        max_attempts=4,
        expires_at=T_EXPIRES,
    )


# ---------------------------------------------------------------------------
# Scripted journal and executor (no SQL, deterministic ordering)
# ---------------------------------------------------------------------------


class ScriptedJournal:
    """Deterministic in-process journal that records call order."""

    def __init__(
        self,
        *,
        dispatch_claim: DispatchClaim | None = None,
        redeemed: RedeemClaimReceipt | None = None,
        authorize_error: Exception | None = None,
        redeem_error: Exception | None = None,
        settle_error: Exception | None = None,
        proof_error: Exception | None = None,
        after_authorize: Callable[[], None] | None = None,
        after_redeem: Callable[[], None] | None = None,
        settle_result: Callable[[SettleAttemptRequest], SettleAttemptReceipt] | None = None,
    ) -> None:
        self._claim = dispatch_claim or claim()
        self._redeemed = redeemed or redemption(self._claim)
        self._authorize_error = authorize_error
        self._redeem_error = redeem_error
        self._settle_error = settle_error
        self._proof_error = proof_error
        self._after_authorize = after_authorize
        self._after_redeem = after_redeem
        self._settle_result = settle_result
        self.calls: list[str] = []
        self.settle_requests: list[SettleAttemptRequest] = []
        self.proof_requests: list[PreDispatchFailureRequest] = []

    async def authorize_effect_attempt(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        original_retry_grant: OriginalRetryGrant | None = None,
    ) -> AuthorizeAttemptReceipt:
        del request, invocation_id, claim_id, original_retry_grant
        self.calls.append("authorize")
        if self._authorize_error is not None:
            raise self._authorize_error
        if self._after_authorize is not None:
            self._after_authorize()
        return authorization(self._claim)

    async def redeem_effect_claim(self, request: RedeemClaimRequest) -> RedeemClaimReceipt:
        del request
        self.calls.append("redeem")
        if self._redeem_error is not None:
            raise self._redeem_error
        if self._after_redeem is not None:
            self._after_redeem()
        return self._redeemed

    async def settle_effect_attempt(self, request: SettleAttemptRequest) -> SettleAttemptReceipt:
        self.calls.append("settle")
        self.settle_requests.append(request)
        if self._settle_error is not None:
            raise self._settle_error
        if self._settle_result is not None:
            return self._settle_result(request)
        return SettleAttemptReceipt(
            committed_version=request.expected_version + 1,
            receipt=request.receipt,
            event_sequence=3,
            cursor=0,
        )

    async def record_pre_dispatch_failure(
        self, request: PreDispatchFailureRequest
    ) -> PreDispatchFailureReceipt:
        self.calls.append("pre_dispatch")
        self.proof_requests.append(request)
        if self._proof_error is not None:
            raise self._proof_error
        return PreDispatchFailureReceipt(
            committed_version=request.expected_version + 1,
            claim_digest=request.claim_digest,
            event_sequence=3,
            evidence=request.evidence,
            effect_state=EffectState.AUTHORIZED,
            attempt_state=AttemptState.PRE_DISPATCH_FAILED,
            claim_state=DispatchClaimState.REVOKED,
        )


class RecordingExecutor:
    """Controlled async executor that records the exact sealed dispatch it received."""

    def __init__(
        self,
        receipt: object | None = None,
        error: Exception | None = None,
        on_execute: Callable[[SealedDispatch], None] | None = None,
        *,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        ignore_cancellation_for: float = 0.0,
    ) -> None:
        self._receipt: object = accepted_receipt() if receipt is None else receipt
        self._error = error
        self._on_execute = on_execute
        self._gate = gate
        self._started = started
        self._ignore_cancellation_for = ignore_cancellation_for
        self.calls: list[SealedDispatch] = []
        self.deadlines: list[float] = []
        self.cancelled = False

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        self.calls.append(dispatch)
        self.deadlines.append(deadline)
        if self._on_execute is not None:
            self._on_execute(dispatch)
        if self._started is not None:
            self._started.set()
        try:
            if self._gate is not None:
                await self._gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            if self._ignore_cancellation_for > 0.0:
                # Simulates a provider client that needs a moment to unwind.
                await asyncio.sleep(self._ignore_cancellation_for)
            raise
        if self._error is not None:
            raise self._error
        return cast(ExecutorReceipt, self._receipt)


def coordinator(
    journal: ScriptedJournal,
    executor: RecordingExecutor,
    *,
    cancellation: Callable[[], bool] | None = None,
) -> DurableEffectCoordinator:
    return DurableEffectCoordinator(
        journal,
        executor,
        cancellation=cancellation,
        utcnow=lambda: T0,
    )


async def run(
    coordinator_instance: DurableEffectCoordinator,
    *,
    deadline_offset: float = 10.0,
) -> DurableEffectResult:
    return await coordinator_instance.execute(
        authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        deadline=asyncio.get_running_loop().time() + deadline_offset,
    )


class SequenceClock:
    """Deterministic monotone source that yields scripted values, then holds."""

    def __init__(self, values: list[float]) -> None:
        self._values = values
        self._index = 0

    def __call__(self) -> float:
        value = self._values[min(self._index, len(self._values) - 1)]
        self._index += 1
        return value


# ---------------------------------------------------------------------------
# Commit order, exact dispatch and fail-closed paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_path_commits_a_then_b_then_dispatches_then_settles() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor()

    result = await run(coordinator(journal, executor))

    assert journal.calls == ["authorize", "redeem", "settle"]
    assert len(executor.calls) == 1
    assert result.status is DurableEffectStatus.SETTLED
    assert result.uncertainty_recorded is False
    assert result.settlement is not None
    assert result.settlement.receipt.outcome is ReceiptOutcome.ACCEPTED
    assert result.settlement.committed_version == 3

    dispatched = executor.calls[0]
    assert dispatched.effect_id == EFFECT
    assert dispatched.invocation_id == INVOCATION
    assert dispatched.attempt_sequence == 1
    assert dispatched.claim_digest == claim().digest()
    assert dispatched.proposal_digest == BOUND_DIGEST
    assert dispatched.target == RESOURCE
    assert dispatched.operation == "mail.create_draft"
    assert dispatched.arguments_sha256 == DIGEST_A
    assert dispatched.idempotency_reference == DIGEST_B
    assert dispatched.effect_version == 2
    assert dispatched.digest() == dispatched.digest()


@pytest.mark.asyncio
async def test_deadline_expiry_before_authorization_writes_nothing() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectDeadlineExceeded):
        await coordinator(journal, executor).execute(
            authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() - 1.0,
        )

    assert journal.calls == []
    assert executor.calls == []


@pytest.mark.asyncio
async def test_cancellation_before_authorization_writes_nothing() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectCancelled):
        await run(coordinator(journal, executor, cancellation=lambda: True))

    assert journal.calls == []
    assert executor.calls == []


@pytest.mark.asyncio
async def test_authorization_failure_never_redeems_or_dispatches() -> None:
    journal = ScriptedJournal(authorize_error=EffectJournalDenied("denied"))
    executor = RecordingExecutor()

    with pytest.raises(EffectJournalDenied):
        await run(coordinator(journal, executor))

    assert journal.calls == ["authorize"]
    assert executor.calls == []


@pytest.mark.asyncio
async def test_redemption_failure_never_invokes_the_executor() -> None:
    journal = ScriptedJournal(redeem_error=EffectJournalConflict("claim already redeemed"))
    executor = RecordingExecutor()

    with pytest.raises(EffectJournalConflict):
        await run(coordinator(journal, executor))

    assert journal.calls == ["authorize", "redeem"]
    assert executor.calls == []
    assert journal.settle_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["target", "idempotency_reference"])
async def test_committed_intent_mismatch_is_refused_before_dispatch(mismatch: str) -> None:
    if mismatch == "target":
        mismatched = redemption(claim(), target=OTHER_RESOURCE)
    else:
        exact = redemption(claim())
        mismatched = exact.model_copy(
            update={
                "outbound_intent": exact.outbound_intent.model_copy(
                    update={"idempotency_reference": None}
                )
            }
        )
    journal = ScriptedJournal(redeemed=mismatched)
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectIntegrityError):
        await run(coordinator(journal, executor))

    assert journal.calls == ["authorize", "redeem"]
    assert executor.calls == []
    assert journal.settle_requests == []


@pytest.mark.asyncio
async def test_committed_claim_for_a_different_proposal_is_refused() -> None:
    other = DispatchClaim(
        claim_id=CLAIM_ID,
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        binding=binding(),
        proposal_digest=DIGEST_C,
        lease_fence=fence(),
        issued_at=T0,
        expires_at=T_EXPIRES,
    )
    journal = ScriptedJournal(dispatch_claim=other, redeemed=redemption(other))
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectIntegrityError, match="approved proposal"):
        await run(coordinator(journal, executor))

    assert executor.calls == []
    assert journal.settle_requests == []


@pytest.mark.asyncio
async def test_cancellation_after_authorization_records_pre_dispatch_proof() -> None:
    cancelled: list[bool] = [False]
    journal = ScriptedJournal(after_authorize=lambda: cancelled.__setitem__(0, True))
    executor = RecordingExecutor()

    result = await run(coordinator(journal, executor, cancellation=lambda: cancelled[0]))

    assert journal.calls == ["authorize", "pre_dispatch"]
    assert executor.calls == []
    assert journal.settle_requests == []
    assert result.status is DurableEffectStatus.NOT_DISPATCHED
    assert result.pre_dispatch is not None
    proof = journal.proof_requests[0]
    assert proof.claim_digest == claim().digest()
    assert proof.expected_version == 1
    assert proof.evidence.kind is EvidenceKind.PRE_DISPATCH_FAILED
    assert proof.evidence.trusted_executor is True
    assert proof.evidence.provider_reference is None


@pytest.mark.asyncio
async def test_uncommitted_pre_dispatch_proof_still_reports_not_dispatched() -> None:
    cancelled: list[bool] = [False]
    journal = ScriptedJournal(
        after_authorize=lambda: cancelled.__setitem__(0, True),
        proof_error=EffectJournalError("writer unavailable"),
    )
    executor = RecordingExecutor()

    result = await run(coordinator(journal, executor, cancellation=lambda: cancelled[0]))

    assert result.status is DurableEffectStatus.NOT_DISPATCHED
    assert result.pre_dispatch is None
    assert executor.calls == []


@pytest.mark.asyncio
async def test_cancellation_after_redemption_records_unknown_without_dispatch() -> None:
    cancelled: list[bool] = [False]
    journal = ScriptedJournal(after_redeem=lambda: cancelled.__setitem__(0, True))
    executor = RecordingExecutor()

    result = await run(coordinator(journal, executor, cancellation=lambda: cancelled[0]))

    assert journal.calls == ["authorize", "redeem", "settle"]
    assert executor.calls == []
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert result.uncertainty_reason is UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN
    settlement = journal.settle_requests[0]
    assert settlement.receipt.outcome is ReceiptOutcome.UNKNOWN
    assert settlement.receipt.evidence.kind is EvidenceKind.DISPATCH_UNCERTAIN
    assert settlement.expected_version == 2


@pytest.mark.asyncio
async def test_executor_failure_after_redemption_records_unknown() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor(error=TimeoutError("provider timed out"))

    result = await run(coordinator(journal, executor))

    assert len(executor.calls) == 1
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert journal.settle_requests[0].receipt.outcome is ReceiptOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_executor_cannot_claim_pre_dispatch_failure_after_redemption() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor(
        receipt=ExecutorReceipt(
            outcome=ReceiptOutcome.FAILED,
            evidence=EffectEvidence(
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                evidence_digest=DIGEST_C,
                observed_at=T0,
                trusted_executor=True,
            ),
        )
    )

    result = await run(coordinator(journal, executor))

    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert journal.settle_requests[0].receipt.outcome is ReceiptOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_settlement_failure_returns_typed_unknown_not_success() -> None:
    journal = ScriptedJournal(settle_error=EffectJournalError("settlement failed"))
    executor = RecordingExecutor()

    result = await run(coordinator(journal, executor))

    assert len(executor.calls) == 1
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is False
    assert result.uncertainty_reason is UncertaintyReason.RECEIPT_NOT_RECORDED


def test_settlement_allowance_is_finite_and_bounded() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor()
    for value in (0.0, -1.0, MAX_SETTLEMENT_ALLOWANCE_SECONDS + 0.5):
        with pytest.raises(ValueError):
            DurableEffectCoordinator(journal, executor, settlement_allowance_seconds=value)


# ---------------------------------------------------------------------------
# Async executor bounding, cancellation and evidence validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hanging_async_executor_is_bounded_and_records_unknown() -> None:
    journal = ScriptedJournal()
    gate = asyncio.Event()
    started = asyncio.Event()
    executor = RecordingExecutor(gate=gate, started=started)

    deadline = asyncio.get_running_loop().time() + 0.05
    result = await DurableEffectCoordinator(journal, executor, utcnow=lambda: T0).execute(
        authorize_request(),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        deadline=deadline,
    )

    # The executor ran exactly once with the same absolute deadline, then was
    # cancelled rather than allowed to hold the run past the deadline.
    assert len(executor.calls) == 1
    assert executor.deadlines[0] == deadline
    assert executor.cancelled is True
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert journal.settle_requests[-1].receipt.outcome is ReceiptOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_caller_cancellation_during_dispatch_records_unknown_then_propagates() -> None:
    journal = ScriptedJournal()
    gate = asyncio.Event()
    started = asyncio.Event()
    executor = RecordingExecutor(gate=gate, started=started)
    coordinator_instance = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)

    task = asyncio.create_task(
        coordinator_instance.execute(
            authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
        )
    )
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # The conservative unknown is committed before the cancellation propagates.
    assert journal.calls == ["authorize", "redeem", "settle"]
    assert journal.settle_requests[-1].receipt.outcome is ReceiptOutcome.UNKNOWN
    assert executor.cancelled is True


@pytest.mark.asyncio
async def test_authorization_with_wrong_invocation_id_is_refused() -> None:
    other = claim(invocation_id=UUID("00000000-0000-4000-8000-0000000000b1"))
    journal = ScriptedJournal(dispatch_claim=other, redeemed=redemption(other))
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectIntegrityError, match="invocation id"):
        await run(coordinator(journal, executor))

    assert executor.calls == []
    assert journal.settle_requests == []


@pytest.mark.asyncio
async def test_authorization_with_wrong_claim_id_is_refused() -> None:
    other = claim(claim_id=UUID("00000000-0000-4000-8000-0000000000b2"))
    journal = ScriptedJournal(dispatch_claim=other, redeemed=redemption(other))
    executor = RecordingExecutor()

    with pytest.raises(DurableEffectIntegrityError, match="claim id"):
        await run(coordinator(journal, executor))

    assert executor.calls == []
    assert journal.settle_requests == []


@pytest.mark.asyncio
async def test_malformed_executor_return_is_not_attributed_as_a_result() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor(receipt="not a receipt")

    result = await run(coordinator(journal, executor))

    assert executor.calls  # the executor did run
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert journal.settle_requests[-1].receipt.outcome is ReceiptOutcome.UNKNOWN


@pytest.mark.asyncio
async def test_valid_unknown_executor_evidence_is_reported_as_unknown() -> None:
    journal = ScriptedJournal()
    unknown = ExecutorReceipt(
        outcome=ReceiptOutcome.UNKNOWN,
        evidence=EffectEvidence(
            kind=EvidenceKind.DISPATCH_UNCERTAIN,
            evidence_digest=DIGEST_C,
            observed_at=T0,
            trusted_executor=True,
        ),
        uncertainty_reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
    )
    executor = RecordingExecutor(receipt=unknown)

    result = await run(coordinator(journal, executor))

    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert result.settlement is not None
    assert result.settlement.receipt.outcome is ReceiptOutcome.UNKNOWN
    assert journal.settle_requests[-1].receipt.outcome is ReceiptOutcome.UNKNOWN
    # An UNKNOWN receipt is never reported as SETTLED.
    assert result.status is not DurableEffectStatus.SETTLED


@pytest.mark.asyncio
async def test_expired_deadline_after_redemption_never_builds_executor_coroutine() -> None:
    journal = ScriptedJournal()
    executor = RecordingExecutor()
    # Call order: liveness, A bound, after-A check, B bound, after-B check, then
    # the dispatch remaining call jumps past the deadline.
    clock = SequenceClock([0.0, 0.0, 0.0, 0.0, 0.0, 5.0])
    coordinator_instance = DurableEffectCoordinator(
        journal, executor, utcnow=lambda: T0, monotone=clock
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = await coordinator_instance.execute(
            authorize_request(),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=1.0,
        )
        gc.collect()

    # The expired deadline is detected before the executor callable is built, so
    # it never runs and no coroutine is left unawaited.
    assert executor.calls == []
    assert result.status is DurableEffectStatus.UNKNOWN
    assert result.uncertainty_recorded is True
    assert not any("never awaited" in str(w.message) for w in caught)


# ---------------------------------------------------------------------------
# Real single-writer SQLite fixture
# ---------------------------------------------------------------------------


class VolumeModelProbe:
    def __init__(self, directory: Path, *, pool: int) -> None:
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


def reserve_config(directory: Path) -> SQLiteReserveConfig:
    probe = VolumeModelProbe(directory, pool=8 * MIB)
    return SQLiteReserveConfig(
        directory=directory,
        policy=DiskReservePolicy(
            reserve_bytes=RESERVE,
            safety_margin_bytes=MARGIN,
            write_chunk_bytes=CHUNK,
            max_demand_bytes=MAX_DEMAND,
        ),
        probe=probe,
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


class FixedAuthority:
    def __init__(self) -> None:
        self.now = T0

    def sample(self) -> TrustedAuthority:
        return TrustedAuthority(now=self.now, policy_version=POLICY, authority_epoch=3)


@asynccontextmanager
async def opened(path: Path) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=principal(),
        emergency_reserve=reserve_config(path.parent),
        effect_authority=FixedAuthority(),
    )
    try:
        await storage.create_session(SessionRecord(session_id=SESSION))
        await storage.append_event(
            RunCreatedEvent(session_id=SESSION, run_id=RUN, sequence=1, agent_id="test.agent")
        )
        yield storage
    finally:
        await storage.close()


def preview() -> ApprovalPreview:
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


def approval_request() -> ApprovalRequest:
    candidate = proposal()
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
            decision=decision(),
        ),
        expires_at=T_EXPIRES,
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        preview=preview(),
    )


def approval_decision() -> ApprovalDecision:
    return ApprovalDecision(
        request_id=APPROVAL,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=DIGEST_B,
        approver_principal_id=OWNER,
        approver_tenant_id=TENANT,
        approver_instance_id=INSTANCE,
        execution_id=INVOCATION,
        preview_sha256=approval_preview_digest(preview()),
    )


async def provision(journal: SQLiteEffectJournal) -> LeaseFence:
    lease = await journal.provision_lease_fence(
        LeaseProvisioningRequest(
            binding=binding(),
            holder_id=HOLDER,
            expected_fence=0,
            expires_at=T_LATER,
        )
    )
    await journal.persist_trusted_approval(
        approval_request(), approval_decision(), binding=binding()
    )
    return lease


def real_writer_request(lease: LeaseFence) -> AuthorizeAttemptRequest:
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=effect(),
        proposal=proposal(),
        decision=decision(),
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


def count_rows(path: Path, table: str) -> int:
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row is not None else 0
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_full_abc_runs_through_the_real_writer(tmp_path: Path) -> None:
    path = tmp_path / "coordinator.db"
    observed: list[tuple[str, int]] = []

    def inspect_from_executor(dispatch: SealedDispatch) -> None:
        # A second, independent connection proves transactions A and B are
        # committed before the executor runs, so no write transaction is open.
        connection = sqlite3.connect(path)
        try:
            attempt_state = connection.execute(
                "SELECT state FROM effect_journal_attempt WHERE effect_id = ? AND sequence = ?",
                (str(dispatch.effect_id), dispatch.attempt_sequence),
            ).fetchone()
            intent_count = connection.execute(
                "SELECT COUNT(*) FROM effect_journal_outbound_intent WHERE effect_id = ?",
                (str(dispatch.effect_id),),
            ).fetchone()
        finally:
            connection.close()
        assert attempt_state is not None and attempt_state[0] == "redeemed"
        assert intent_count is not None and int(intent_count[0]) == 1
        observed.append((str(attempt_state[0]), int(intent_count[0])))

    executor = RecordingExecutor(on_execute=inspect_from_executor)
    async with opened(path) as storage:
        journal = storage.effect_journal
        lease = await provision(journal)
        coordinator_instance = DurableEffectCoordinator(journal, executor, utcnow=lambda: T0)

        result = await coordinator_instance.execute(
            real_writer_request(lease),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
        )

        assert result.status is DurableEffectStatus.SETTLED
        assert result.settlement is not None
        assert result.settlement.effect_state is EffectState.ACCEPTED
        assert len(executor.calls) == 1
        assert observed == [("redeemed", 1)]

        # Duplicate claim: the consumed approval and attempt id conflict before
        # any second dispatch, so the executor still saw exactly one call.
        with pytest.raises(EffectJournalConflict):
            await coordinator_instance.execute(
                real_writer_request(lease),
                invocation_id=INVOCATION,
                claim_id=CLAIM_ID,
                deadline=asyncio.get_running_loop().time() + 10.0,
            )
        assert len(executor.calls) == 1

    assert count_rows(path, "effect_journal_attempt") == 1
    assert count_rows(path, "effect_journal_outbound_intent") == 1
    assert count_rows(path, "effect_journal_settlement") == 1
    assert count_rows(path, "effect_journal_event") == 3


@pytest.mark.asyncio
async def test_original_retry_grant_is_forwarded_through_the_real_writer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "grant.db"
    async with opened(path) as storage:
        journal = storage.effect_journal
        lease = await provision(journal)
        coordinator_instance = DurableEffectCoordinator(
            journal, RecordingExecutor(), utcnow=lambda: T0
        )
        grant = OriginalRetryGrant(
            owner_id=OWNER,
            tenant_id=TENANT,
            effect_id=EFFECT,
            authority=_retry_authority(),
        )

        result = await coordinator_instance.execute(
            real_writer_request(lease),
            invocation_id=INVOCATION,
            claim_id=CLAIM_ID,
            deadline=asyncio.get_running_loop().time() + 10.0,
            original_retry_grant=grant,
        )

        assert result.status is DurableEffectStatus.SETTLED
    assert count_rows(path, "effect_journal_retry_authority") == 1
