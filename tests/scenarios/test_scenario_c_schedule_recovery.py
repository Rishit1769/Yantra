"""Scenario C: scheduled workflow, durable claims and crash reconciliation.

Real SQLite schedule admission, pinned workflow execution and the SQLite effect
journal recovery evidence are composed offline with a fixed clock. No scheduler
daemon, network or provider is used.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.runtime.admission import ResourceVector
from yantra.runtime.recovery import (
    BudgetEnvelope,
    EffectDisposition,
    EffectReconciliation,
    ReconciliationSource,
    RecoveryAuthority,
    RecoveryUnresolvedEffectError,
    RetainedCheckpoint,
)
from yantra.runtime.recovery_journal import (
    JournalRecoveryRequest,
    RecoveryReconciliationAttestation,
    RecoveryReconciliationScope,
    propose_journal_recovery,
    recovery_journal_snapshot_digest,
)
from yantra.storage.base import SessionRecord
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptRequest,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    ReceiptOutcome,
    RedeemClaimRequest,
    SettleAttemptRequest,
    SettlementReceipt,
)
from yantra.storage.effect_sql import (
    RecoveryEffectScope,
    RecoveryJournalSnapshot,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    read_effect_recovery_evidence,
    redeem_effect_claim,
    settle_effect_attempt,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.transitions import TransitionCheckpoint
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactPolicyDecision,
    GrantProposal,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    proposal_digest,
)
from yantra.workflows import (
    NodeState,
    TaskOutcome,
    TaskRunRequest,
    WorkflowDefinition,
    WorkflowStatus,
    execute_workflow,
)
from yantra.workflows.schedule import Daily, OverlapPolicy, ScheduleDefinition

OWNER = UUID("11111111-1111-4111-8111-111111111111")
TENANT = UUID("22222222-2222-4222-8222-222222222222")
SCHEDULE_ID = UUID("33333333-3333-4333-8333-333333333333")
TASK = UUID("44444444-4444-4444-8444-444444444444")
EFFECT = UUID("55555555-5555-4555-8555-555555555555")
INVOCATION = UUID("66666666-6666-4666-8666-666666666666")
CLAIM_ID = UUID("77777777-7777-4777-8777-777777777777")
HOLDER = UUID("88888888-8888-4888-8888-888888888888")
APPROVAL = UUID("99999999-9999-4999-8999-999999999999")
SESSION = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
CHECKPOINT = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
NEW_RUN = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "notification.send"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
DIGEST_C = "c" * 64
DEFINITION_DIGEST = "d" * 64
POLICY_DIGEST = "e" * 64

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
T_NOW = T0 + timedelta(minutes=1)
T_EXPIRES = T0 + timedelta(minutes=5)
T_LATER = T0 + timedelta(minutes=10)
RESOURCE = CanonicalResource(kind=ResourceKind.MAILBOX, identifier="notification-destination")


def _principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def _definition(
    *,
    version: int = 1,
    schedule_id: UUID = SCHEDULE_ID,
    catch_up_cap: int = 3,
    catch_up_window_seconds: int = 7 * 24 * 60 * 60,
    enabled: bool = True,
    hour: int = 9,
) -> ScheduleDefinition:
    return ScheduleDefinition(
        schedule_id=schedule_id,
        version=version,
        owner_id=OWNER,
        tenant_id=TENANT,
        timezone="UTC",
        recurrence=Daily(times=(time(hour, 0),)),
        enabled=enabled,
        overlap=OverlapPolicy.NO_OVERLAP,
        catch_up_cap=catch_up_cap,
        catch_up_window_seconds=catch_up_window_seconds,
        target="mail-summary@1",
    )


def _pinned_workflow() -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "workflow_id": "mail-summary",
            "version": 1,
            "budget": {"max_steps": 4, "max_parallel": 1, "max_depth": 1},
            "tasks": [
                {
                    "id": "summarize",
                    "agent": "summarizer@1",
                    "inputs": {"scope": {"kind": "literal", "value": "selected-mailbox"}},
                }
            ],
        }
    )


class _Runner:
    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        return TaskOutcome(output={"task": request.task_id, "run": request.run_id})


class _Authority:
    async def authorize(self, request: TaskRunRequest) -> bool:
        del request
        return True


class _Classifier:
    async def mail_operation(self, target: Any) -> None:
        del target
        return None


async def test_pinned_workflow_occurrence_claim_once_disable_and_bounded_catch_up(
    tmp_path: Path,
) -> None:
    path = tmp_path / "schedule.db"
    principal = _principal()
    due = datetime(2024, 5, 1, 9, 0, tzinfo=UTC)

    async def _open() -> SQLiteStorage:
        return await SQLiteStorage.open(path, principal=principal)

    storage = await SQLiteStorage.open(path, principal=principal)
    try:
        await storage.create_session(SessionRecord(session_id=uuid4()))
        definition = _definition()
        await storage.schedules.upsert(definition, now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC))
        assert await storage.schedules.claim_due(datetime(2024, 5, 1, 8, 30, tzinfo=UTC)) == ()
        claimed = await storage.schedules.claim_due(due)
        assert len(claimed) == 1
        run_id = claimed[0].run_id
        assert await storage.schedules.claim_due(due) == ()
        assert await storage.schedules.claim_due(due + timedelta(minutes=5)) == ()

        # The claimed occurrence runs the pinned workflow version.
        result = await execute_workflow(
            _pinned_workflow(),
            runner=_Runner(),
            authority=_Authority(),
            classifier=_Classifier(),
            run_id=str(run_id),
        )
        assert result.workflow_id == "mail-summary"
        assert result.version == 1
        assert result.run_id == str(run_id)
        assert result.status is WorkflowStatus.SUCCEEDED
        assert result.nodes[0].state is NodeState.SUCCEEDED
    finally:
        await storage.close()

    # Reopen proves the unique occurrence claim is durable across restarts.
    storage = await _open()
    try:
        assert await storage.schedules.claim_due(due) == ()
        assert await storage.schedules.claim_due(due + timedelta(minutes=1)) == ()
        await storage.schedules.disable(SCHEDULE_ID, now_utc=datetime(2024, 5, 2, 8, 0, tzinfo=UTC))
        assert await storage.schedules.earliest_due() is None
        assert (await storage.schedules.claim_due(datetime(2024, 5, 10, 9, 30, tzinfo=UTC))) == ()
    finally:
        await storage.close()

    # Bounded catch-up after a restart: at most catch_up_cap occurrences run,
    # the rest are recorded as missed and never imply success.
    catchup_path = tmp_path / "catchup.db"
    catchup_definition = _definition(schedule_id=uuid4(), catch_up_cap=3)
    storage = await SQLiteStorage.open(catchup_path, principal=principal)
    try:
        await storage.create_session(SessionRecord(session_id=uuid4()))
        await storage.schedules.upsert(
            catchup_definition,
            now_utc=datetime(2024, 5, 1, 8, 59, tzinfo=UTC),
        )
    finally:
        await storage.close()
    storage = await SQLiteStorage.open(catchup_path, principal=principal)
    try:
        catchup = await storage.schedules.claim_due(datetime(2024, 5, 10, 9, 30, tzinfo=UTC))
        assert len(catchup) == 3
        assert [item.occurrence.local_time.day for item in catchup] == [8, 9, 10]
    finally:
        await storage.close()

    connection = sqlite3.connect(catchup_path)
    try:
        rows = connection.execute(
            "SELECT state, COUNT(*) FROM schedule_occurrence GROUP BY state ORDER BY state"
        ).fetchall()
    finally:
        connection.close()
    assert {str(state): int(count) for state, count in rows} == {"claimed": 3, "missed": 7}


def _binding(run_id: UUID) -> EffectBinding:
    return EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=run_id,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )


def _proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="notification.send",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({SCOPE}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=DIGEST_A,
    )


def _decision(candidate: GrantProposal) -> ExactPolicyDecision:
    return ExactPolicyDecision(
        effect=PolicyEffect.ALLOW,
        reason=PolicyReason.ALLOWED,
        policy_version=POLICY,
        effective_scopes=frozenset({SCOPE}),
        proposal_digest=proposal_digest(candidate, POLICY),
        conditions=frozenset(),
    )


def _trusted(now: datetime = T0) -> TrustedAuthority:
    return TrustedAuthority(now=now, policy_version=POLICY, authority_epoch=3)


def _seed_and_accept_notification(connection: sqlite3.Connection, run_id: UUID) -> tuple[UUID, str]:
    """Simulate a crash right after the provider accepted the notification."""

    ensure_effect_journal_schema(connection)
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (str(OWNER), str(TENANT), str(run_id), str(HOLDER), 7, T_LATER.isoformat(), POLICY, 3),
    )
    connection.execute(
        "INSERT INTO effect_journal_approval"
        " (owner_id, tenant_id, approval_id, version, state, expires_at,"
        " run_id, task_id, proposal_digest, policy_version, authority_epoch,"
        " invocation_id, provisioned_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(APPROVAL),
            1,
            "granted",
            T_EXPIRES.isoformat(),
            str(run_id),
            str(TASK),
            proposal_digest(_proposal(), POLICY),
            POLICY,
            3,
            str(INVOCATION),
            T0.isoformat(),
        ),
    )
    proposal = _proposal()
    authorized = authorize_effect_attempt(
        connection,
        principal=_principal(),
        request=AuthorizeAttemptRequest(
            principal_id=OWNER,
            effect=LogicalEffect(
                effect_id=EFFECT,
                binding=_binding(run_id),
                effect_class=EffectClass.EXTERNAL_WRITE,
                target=RESOURCE,
                operation="notification.send",
                proposal_digest=proposal_digest(proposal, POLICY),
                idempotency_reference=DIGEST_B,
                state=EffectState.PROPOSED,
                current_attempt_sequence=0,
            ),
            proposal=proposal,
            decision=_decision(proposal),
            approval=ApprovalConsumption(
                approval_id=APPROVAL,
                version=1,
                expires_at=T_EXPIRES,
                state=ApprovalState.GRANTED,
            ),
            lease_fence=LeaseFence(holder_id=HOLDER, fence=7, expires_at=T_LATER),
            expected_version=0,
            authorized_at=T0,
            retry_authority=None,
        ),
        invocation_id=INVOCATION,
        claim_id=CLAIM_ID,
        sample_authority=_trusted,
    )
    claim = authorized.claim
    redeem_effect_claim(
        connection,
        principal=_principal(),
        request=RedeemClaimRequest(
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim=claim,
            lease_fence=claim.lease_fence,
            expected_policy_version=POLICY,
            redeemed_at=T0,
        ),
        sample_authority=_trusted,
    )
    settle_effect_attempt(
        connection,
        principal=_principal(),
        request=SettleAttemptRequest(
            binding=claim.binding,
            effect_id=claim.effect_id,
            invocation_id=claim.invocation_id,
            attempt_sequence=claim.attempt_sequence,
            claim_digest=claim.digest(),
            expected_attempt_state=AttemptState.REDEEMED,
            receipt=SettlementReceipt(
                effect_id=claim.effect_id,
                invocation_id=claim.invocation_id,
                attempt_sequence=claim.attempt_sequence,
                claim_digest=claim.digest(),
                outcome=ReceiptOutcome.ACCEPTED,
                evidence=EffectEvidence(
                    kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
                    evidence_digest=DIGEST_C,
                    observed_at=T0,
                    provider_reference="notification-1",
                    trusted_executor=False,
                ),
                uncertainty_reason=None,
                settled_at=T0,
            ),
            expected_version=2,
            continuation=None,
        ),
        sample_authority=_trusted,
    )
    return claim.digest(), "notification-1"


def _retained(run_id: UUID) -> RetainedCheckpoint:
    return RetainedCheckpoint(
        checkpoint_id=CHECKPOINT,
        owner_id=OWNER,
        tenant_id=TENANT,
        session_id=SESSION,
        run_id=run_id,
        task_id=TASK,
        state=RunState.WAITING_FOR_TOOL,
        state_version=1,
        event_cursor=2,
        definition_id="workflow:mail-summary-v1",
        definition_digest=DEFINITION_DIGEST,
        policy_ref=POLICY,
        policy_digest=POLICY_DIGEST,
        authority_epoch=3,
        remaining_budget=BudgetEnvelope(
            resources=ResourceVector(execution=2, worker_slots=1),
            tokens=1000,
            cost_usd=Decimal("1.50"),
        ),
        committed_at=T0 - timedelta(minutes=5),
    )


def _checkpoint(retained: RetainedCheckpoint) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=retained.checkpoint_id,
        run_id=retained.run_id,
        state_version=retained.state_version,
        event_cursor=retained.event_cursor,
        digest=retained.metadata_digest,
    )


def _request(
    snapshot: RecoveryJournalSnapshot,
    retained: RetainedCheckpoint,
    *,
    reconciliations: tuple[EffectReconciliation, ...] = (),
) -> JournalRecoveryRequest:
    return JournalRecoveryRequest(
        principal=_principal(),
        checkpoint=_checkpoint(retained),
        retained=retained,
        authority=RecoveryAuthority(
            definition_id=retained.definition_id,
            definition_digest=retained.definition_digest,
            policy_ref=retained.policy_ref,
            policy_digest=retained.policy_digest,
            authority_epoch=3,
        ),
        original_state=RunState.FAILED,
        snapshot=snapshot,
        reconciliations=reconciliations,
        new_run_id=NEW_RUN,
        allocation=BudgetEnvelope(
            resources=ResourceVector(execution=1),
            tokens=100,
            cost_usd=Decimal("0.10"),
        ),
        now=T_NOW,
    )


class _ReconciliationAuthority:
    """Host-owned verifier attesting one exact snapshot and reconciliation set."""

    def __init__(
        self,
        snapshot: RecoveryJournalSnapshot,
        reconciliations: tuple[EffectReconciliation, ...],
        *,
        run_id: UUID,
    ) -> None:
        self._snapshot_digest = recovery_journal_snapshot_digest(snapshot)
        self._digests = tuple(item.digest for item in reconciliations)
        self._scope = RecoveryReconciliationScope(
            owner_id=OWNER, tenant_id=TENANT, run_id=run_id, task_id=TASK
        )

    def attest(
        self,
        *,
        snapshot: RecoveryJournalSnapshot,
        snapshot_digest: str,
        scope: RecoveryReconciliationScope,
        reconciliations: tuple[EffectReconciliation, ...],
        reconciliation_digests: tuple[str, ...],
        authority_epoch: int,
    ) -> RecoveryReconciliationAttestation | None:
        del snapshot, reconciliations
        if (
            snapshot_digest != self._snapshot_digest
            or scope != self._scope
            or authority_epoch != 3
            or reconciliation_digests != self._digests
        ):
            return None
        return RecoveryReconciliationAttestation(
            snapshot_digest=snapshot_digest,
            owner_id=scope.owner_id,
            tenant_id=scope.tenant_id,
            run_id=scope.run_id,
            task_id=scope.task_id,
            authority_epoch=authority_epoch,
            reconciliation_digests=reconciliation_digests,
        )


async def test_accepted_notification_is_reconciled_before_any_repeat(tmp_path: Path) -> None:
    schedule_path = tmp_path / "schedule.db"
    principal = _principal()
    due = datetime(2024, 5, 1, 9, 0, tzinfo=UTC)
    storage = await SQLiteStorage.open(schedule_path, principal=principal)
    try:
        await storage.create_session(SessionRecord(session_id=uuid4()))
        await storage.schedules.upsert(
            _definition(),
            now_utc=datetime(2024, 5, 1, 8, 0, tzinfo=UTC),
        )
        first = await storage.schedules.claim_due(due)
        assert len(first) == 1
        run_id = first[0].run_id
        occurrence_id = first[0].occurrence.occurrence_id

        journal_path = tmp_path / "journal.sqlite3"
        connection = sqlite3.connect(journal_path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            claim_digest, provider_reference = _seed_and_accept_notification(connection, run_id)
            snapshot = read_effect_recovery_evidence(
                connection,
                principal=principal,
                scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=run_id),
            )
        finally:
            connection.close()

        effect = snapshot.effects[0]
        attempt = effect.attempts[0]
        assert effect.effect_state is EffectState.ACCEPTED
        assert attempt.settlement is not None
        assert attempt.settlement.evidence.provider_reference == provider_reference
        assert attempt.settlement.outcome is ReceiptOutcome.ACCEPTED
        assert attempt.classification.requires_reconciliation is True
        assert snapshot.requires_reconciliation is True
        assert snapshot.unresolved_attempts == (attempt,)

        retained = _retained(run_id)
        unresolved_request = _request(snapshot, retained)
        with pytest.raises(RecoveryUnresolvedEffectError):
            propose_journal_recovery(unresolved_request)

        # While the prior occurrence is still in flight and its notification is
        # uncertain, the next occurrence is not repeated: it is recorded missed.
        while_claimed = await storage.schedules.claim_due(due + timedelta(days=1))
        assert while_claimed == ()
        connection = sqlite3.connect(schedule_path)
        try:
            states = connection.execute(
                "SELECT state, COUNT(*) FROM schedule_occurrence GROUP BY state ORDER BY state"
            ).fetchall()
        finally:
            connection.close()
        assert {str(state): int(count) for state, count in states} == {
            "claimed": 1,
            "missed": 1,
        }

        reconciliation = EffectReconciliation(
            owner_id=OWNER,
            tenant_id=TENANT,
            run_id=run_id,
            task_id=TASK,
            effect_id=EFFECT,
            attempt_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=claim_digest,
            source=ReconciliationSource.PROVIDER_RECEIPT,
            disposition=EffectDisposition.CONFIRMED,
            evidence_digest="f" * 64,
            observed_at=T0,
            expires_at=T0 + timedelta(hours=1),
        )
        reconciled_request = _request(snapshot, retained, reconciliations=(reconciliation,))
        authority = _ReconciliationAuthority(snapshot, (reconciliation,), run_id=run_id)
        proposal = propose_journal_recovery(reconciled_request, reconciliation_authority=authority)
        assert proposal.new_run_id == NEW_RUN
        assert proposal.original_run_id == run_id
        assert proposal.reopens_original is False

        # The occurrence can be settled after reconciliation, and only then does
        # a later due occurrence claim a fresh run.
        await storage.schedules.settle(
            occurrence_id, "completed", now_utc=due + timedelta(minutes=10)
        )
        third = await storage.schedules.claim_due(due + timedelta(days=2))
        assert len(third) == 1
        assert third[0].run_id != run_id
    finally:
        await storage.close()
