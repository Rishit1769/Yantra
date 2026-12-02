"""Trusted binding of a verified journal snapshot to recovery admission.

Each test supplies a complete snapshot, the persisted checkpoint that carries
its metadata digest and the trusted current authority. Pure tests exercise the
refusal paths; two integration tests build a real SQLite effect journal, read it
through ``read_effect_recovery_evidence`` and feed that snapshot to the binder.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.runtime.admission import ResourceVector
from yantra.runtime.recovery import (
    ApprovalEvidence,
    ApprovalStatus,
    BudgetEnvelope,
    ObservationKind,
    ObservationRef,
    RecoveryApprovalError,
    RecoveryAuthority,
    RecoveryPolicyDriftError,
    RecoveryScopeDeniedError,
    RecoveryUnresolvedEffectError,
    RecoveryUserInputRequired,
    RetainedCheckpoint,
)
from yantra.runtime.recovery_journal import (
    JournalRecoveryRequest,
    RecoveryJournalEvidenceError,
    propose_journal_recovery,
)
from yantra.storage.effect_contract import (
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaimState,
    EffectBinding,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    OutboundIntent,
    ReceiptOutcome,
    RedeemClaimRequest,
    SettleAttemptRequest,
    SettlementReceipt,
    UncertaintyReason,
)
from yantra.storage.effect_sql import (
    RecoveryAttemptEvidence,
    RecoveryAttemptEvidenceClass,
    RecoveryEffectEvidence,
    RecoveryEffectScope,
    RecoveryGrantEvidence,
    RecoveryJournalSnapshot,
    RecoveryLeaseEvidence,
    TrustedAuthority,
    authorize_effect_attempt,
    ensure_effect_journal_schema,
    read_effect_recovery_evidence,
    redeem_effect_claim,
    settle_effect_attempt,
)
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

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
OWNER = UUID("11111111-1111-4111-8111-111111111111")
TENANT = UUID("22222222-2222-4222-8222-222222222222")
OTHER_OWNER = UUID("11111111-1111-4111-8111-111111111112")
OTHER_TENANT = UUID("22222222-2222-4222-8222-222222222223")
SESSION = UUID("33333333-3333-4333-8333-333333333333")
RUN = UUID("44444444-4444-4444-8444-444444444444")
OTHER_RUN = UUID("44444444-4444-4444-8444-444444444445")
TASK = UUID("55555555-5555-4555-8555-555555555555")
OTHER_TASK = UUID("55555555-5555-4555-8555-555555555556")
CHECKPOINT = UUID("66666666-6666-4666-8666-666666666666")
APPROVAL = UUID("77777777-7777-4777-8777-777777777777")
EFFECT = UUID("88888888-8888-4888-8888-888888888888")
INVOCATION = UUID("99999999-9999-4999-8999-999999999999")
HOLDER = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
NEW_RUN = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
SECOND_INVOCATION = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")

POLICY = "v1"
ACCOUNT = "synthetic-account"
DEFINITION_DIGEST = "b" * 64
POLICY_DIGEST = "c" * 64
PROPOSAL_DIGEST = "d" * 64
CLAIM_DIGEST = "e" * 64
EVIDENCE_DIGEST = "f" * 64
APPROVAL_SCOPE = "9" * 64
RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")


def _principal(*, owner_id: UUID = OWNER, tenant_id: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=tenant_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def _binding(**updates: object) -> EffectBinding:
    base = EffectBinding(
        owner_id=OWNER,
        tenant_id=TENANT,
        run_id=RUN,
        task_id=TASK,
        account=ACCOUNT,
        policy_version=POLICY,
        authority_epoch=3,
    )
    return base.model_copy(update=updates) if updates else base


def _retained(**updates: object) -> RetainedCheckpoint:
    base = RetainedCheckpoint(
        checkpoint_id=CHECKPOINT,
        owner_id=OWNER,
        tenant_id=TENANT,
        session_id=SESSION,
        run_id=RUN,
        task_id=TASK,
        state=RunState.WAITING_FOR_TOOL,
        state_version=1,
        event_cursor=2,
        definition_id="agent:demo",
        definition_digest=DEFINITION_DIGEST,
        policy_ref=POLICY,
        policy_digest=POLICY_DIGEST,
        authority_epoch=3,
        remaining_budget=BudgetEnvelope(
            resources=ResourceVector(execution=2, worker_slots=1),
            tokens=1000,
            cost_usd=Decimal("1.50"),
        ),
        committed_at=NOW - timedelta(minutes=5),
    )
    return base.model_copy(update=updates) if updates else base


def _checkpoint(retained: RetainedCheckpoint) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=retained.checkpoint_id,
        run_id=retained.run_id,
        state_version=retained.state_version,
        event_cursor=retained.event_cursor,
        digest=retained.metadata_digest,
    )


def _authority(**updates: object) -> RecoveryAuthority:
    base = RecoveryAuthority(
        definition_id="agent:demo",
        definition_digest=DEFINITION_DIGEST,
        policy_ref=POLICY,
        policy_digest=POLICY_DIGEST,
        authority_epoch=3,
    )
    return base.model_copy(update=updates) if updates else base


def _allocation() -> BudgetEnvelope:
    return BudgetEnvelope(
        resources=ResourceVector(execution=1),
        tokens=100,
        cost_usd=Decimal("0.10"),
    )


def _required_approval() -> ApprovalEvidence:
    return ApprovalEvidence(
        approval_id=APPROVAL,
        scope_digest=APPROVAL_SCOPE,
        status=ApprovalStatus.GRANTED,
        expires_at=NOW + timedelta(hours=1),
    )


def _fence() -> LeaseFence:
    return LeaseFence(holder_id=HOLDER, fence=7, expires_at=NOW + timedelta(minutes=5))


def _intent(invocation: UUID = INVOCATION) -> OutboundIntent:
    return OutboundIntent(
        effect_id=EFFECT,
        invocation_id=invocation,
        attempt_sequence=1,
        claim_digest=CLAIM_DIGEST,
        target=RESOURCE,
        operation="mail.create_draft",
        created_at=NOW,
    )


def _predispatch() -> EffectEvidence:
    return EffectEvidence(
        kind=EvidenceKind.PRE_DISPATCH_FAILED,
        evidence_digest=EVIDENCE_DIGEST,
        observed_at=NOW,
        trusted_executor=True,
    )


def _settlement(outcome: ReceiptOutcome) -> SettlementReceipt:
    kind = {
        ReceiptOutcome.ACCEPTED: EvidenceKind.PROVIDER_ACKNOWLEDGED,
        ReceiptOutcome.CONFIRMED: EvidenceKind.PROVIDER_CONFIRMED,
        ReceiptOutcome.PARTIAL: EvidenceKind.PROVIDER_ACKNOWLEDGED,
        ReceiptOutcome.FAILED: EvidenceKind.PROVIDER_REJECTED,
        ReceiptOutcome.UNKNOWN: EvidenceKind.DISPATCH_UNCERTAIN,
    }[outcome]
    return SettlementReceipt(
        effect_id=EFFECT,
        invocation_id=INVOCATION,
        attempt_sequence=1,
        claim_digest=CLAIM_DIGEST,
        outcome=outcome,
        evidence=EffectEvidence(
            kind=kind,
            evidence_digest=EVIDENCE_DIGEST,
            observed_at=NOW,
            provider_reference=(None if kind is EvidenceKind.DISPATCH_UNCERTAIN else "provider-1"),
            trusted_executor=False,
        ),
        uncertainty_reason=(
            UncertaintyReason.RECEIPT_NOT_RECORDED if outcome is ReceiptOutcome.UNKNOWN else None
        ),
        settled_at=NOW,
    )


def _attempt(
    classification: RecoveryAttemptEvidenceClass,
    *,
    sequence: int = 1,
    invocation: UUID = INVOCATION,
) -> RecoveryAttemptEvidence:
    proof: EffectEvidence | None = None
    intent: OutboundIntent | None = None
    settlement: SettlementReceipt | None = None
    if classification is RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST:
        state = AttemptState.PRE_DISPATCH_FAILED
        claim_state = DispatchClaimState.REVOKED
        proof = _predispatch()
    elif classification is RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED:
        state = AttemptState.CLAIMED
        claim_state = DispatchClaimState.ISSUED
    elif classification is RecoveryAttemptEvidenceClass.UNKNOWN:
        state = AttemptState.UNKNOWN
        claim_state = DispatchClaimState.REDEEMED
        intent = _intent(invocation)
    elif classification is RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED:
        state = AttemptState.REDEEMED
        claim_state = DispatchClaimState.REDEEMED
        intent = _intent(invocation)
    else:
        state = AttemptState.RECEIPT_RECORDED
        claim_state = DispatchClaimState.REDEEMED
        intent = _intent(invocation)
        settlement = _settlement(
            {
                RecoveryAttemptEvidenceClass.ACCEPTED: ReceiptOutcome.ACCEPTED,
                RecoveryAttemptEvidenceClass.CONFIRMED: ReceiptOutcome.CONFIRMED,
                RecoveryAttemptEvidenceClass.PARTIAL: ReceiptOutcome.PARTIAL,
                RecoveryAttemptEvidenceClass.FAILED: ReceiptOutcome.FAILED,
            }[classification]
        )
    return RecoveryAttemptEvidence(
        effect_id=EFFECT,
        attempt_sequence=sequence,
        invocation_id=invocation,
        attempt_state=state,
        claim_state=claim_state,
        claim_digest=CLAIM_DIGEST,
        proposal_digest=PROPOSAL_DIGEST,
        approval_id=APPROVAL,
        approval_version=1,
        issued_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        lease_fence=_fence(),
        classification=classification,
        outbound_intent=intent,
        predispatch_evidence=proof,
        settlement=settlement,
    )


def _effect(
    attempts: tuple[RecoveryAttemptEvidence, ...] = (),
    *,
    state: EffectState = EffectState.CONFIRMED,
    sequence: int | None = None,
    binding: EffectBinding | None = None,
) -> RecoveryEffectEvidence:
    return RecoveryEffectEvidence(
        effect_id=EFFECT,
        binding=binding or _binding(),
        effect_state=state,
        version=2,
        proposal_digest=PROPOSAL_DIGEST,
        effect_digest="8" * 64,
        current_attempt_sequence=len(attempts) if sequence is None else sequence,
        attempts=attempts,
    )


def _grant(**updates: object) -> RecoveryGrantEvidence:
    base = RecoveryGrantEvidence(
        approval_id=APPROVAL,
        state=ApprovalState.GRANTED,
        version=1,
        run_id=RUN,
        task_id=TASK,
        proposal_digest=PROPOSAL_DIGEST,
        policy_version=POLICY,
        authority_epoch=3,
        effect_id=None,
        invocation_id=None,
        expires_at=NOW + timedelta(hours=1),
        consumed_at=None,
        argument_sha256=None,
        authorization_sha256=None,
        preview_digest=None,
        provisioned_at=NOW,
    )
    return replace(base, **updates) if updates else base


def _snapshot(
    *,
    effects: tuple[RecoveryEffectEvidence, ...] = (),
    grants: tuple[RecoveryGrantEvidence, ...] = (),
    lease: RecoveryLeaseEvidence | None = None,
    scope: RecoveryEffectScope | None = None,
) -> RecoveryJournalSnapshot:
    return RecoveryJournalSnapshot(
        scope=scope or RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN),
        effects=effects,
        grants=grants,
        lease=lease,
    )


def _request(
    *,
    retained: RetainedCheckpoint | None = None,
    checkpoint: TransitionCheckpoint | None = None,
    authority: RecoveryAuthority | None = None,
    snapshot: RecoveryJournalSnapshot | None = None,
    approvals: tuple[ApprovalEvidence, ...] = (),
    retained_evidence: tuple[str, ...] = (),
    allocation: BudgetEnvelope | None = None,
) -> JournalRecoveryRequest:
    retained = retained or _retained()
    return JournalRecoveryRequest(
        principal=_principal(),
        checkpoint=checkpoint or _checkpoint(retained),
        retained=retained,
        authority=authority or _authority(),
        original_state=RunState.FAILED,
        snapshot=snapshot or _snapshot(),
        approvals=approvals,
        retained_evidence=retained_evidence,
        new_run_id=NEW_RUN,
        allocation=allocation or _allocation(),
        now=NOW,
    )


def test_confirmed_snapshot_builds_a_linked_new_run() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),), state=EffectState.CONFIRMED
    )
    request = _request(snapshot=_snapshot(effects=(effect,)))

    proposal = propose_journal_recovery(request)

    assert proposal.new_run_id == NEW_RUN
    assert proposal.new_run_id != RUN
    assert proposal.original_run_id == RUN
    assert proposal.reopens_original is False
    assert proposal.checkpoint_id == CHECKPOINT
    assert proposal.session_id == SESSION
    assert proposal.task_id == TASK
    assert proposal.source_state is RunState.WAITING_FOR_TOOL
    assert proposal.authority_epoch == 3


def test_proven_non_dispatch_is_recoverable() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST),),
        state=EffectState.AUTHORIZED,
    )

    proposal = propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))

    assert proposal.original_run_id == RUN


@pytest.mark.parametrize(
    "scope",
    [
        RecoveryEffectScope(owner_id=OTHER_OWNER, tenant_id=TENANT, run_id=RUN),
        RecoveryEffectScope(owner_id=OWNER, tenant_id=OTHER_TENANT, run_id=RUN),
        RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=OTHER_RUN),
    ],
)
def test_snapshot_scope_must_match_the_checkpoint(scope: RecoveryEffectScope) -> None:
    request = _request(snapshot=_snapshot(scope=scope))

    with pytest.raises(RecoveryScopeDeniedError):
        propose_journal_recovery(request)


def test_effect_binding_outside_the_checkpoint_task_is_denied() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),),
        binding=_binding(task_id=OTHER_TASK),
    )

    with pytest.raises(RecoveryScopeDeniedError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


def test_snapshot_authority_epoch_must_match_the_checkpoint() -> None:
    lease = RecoveryLeaseEvidence(
        tenant_id=TENANT,
        holder_id=HOLDER,
        fence=7,
        expires_at=NOW + timedelta(minutes=5),
        policy_version=POLICY,
        authority_epoch=4,
    )

    with pytest.raises(RecoveryPolicyDriftError):
        propose_journal_recovery(_request(snapshot=_snapshot(lease=lease)))


def test_effect_authority_epoch_must_match_the_checkpoint() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),),
        binding=_binding(authority_epoch=4),
    )

    with pytest.raises(RecoveryPolicyDriftError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


def test_grant_outside_the_checkpoint_task_is_denied() -> None:
    snapshot = _snapshot(grants=(_grant(task_id=OTHER_TASK),))

    with pytest.raises(RecoveryScopeDeniedError):
        propose_journal_recovery(_request(snapshot=snapshot))


def test_snapshot_class_cannot_upgrade_a_receipt() -> None:
    attempt = replace(
        _attempt(RecoveryAttemptEvidenceClass.ACCEPTED),
        classification=RecoveryAttemptEvidenceClass.CONFIRMED,
    )
    effect = _effect((attempt,), state=EffectState.ACCEPTED)

    with pytest.raises(RecoveryJournalEvidenceError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


def test_incomplete_attempt_series_is_refused() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED),),
        state=EffectState.IN_PROGRESS,
        sequence=2,
    )

    with pytest.raises(RecoveryJournalEvidenceError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


def test_over_bound_attempt_series_is_refused() -> None:
    attempts = tuple(
        _attempt(
            RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
            sequence=sequence,
            invocation=uuid4(),
        )
        for sequence in range(1, 10)
    )
    effect = _effect(attempts, state=EffectState.IN_PROGRESS, sequence=9)

    with pytest.raises(RecoveryJournalEvidenceError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


def test_duplicate_attempt_identity_is_refused() -> None:
    first = _attempt(RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED, sequence=1)
    second = replace(
        _attempt(RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED, sequence=2),
        invocation_id=INVOCATION,
    )
    effect = _effect((first, second), state=EffectState.IN_PROGRESS, sequence=2)

    with pytest.raises(RecoveryJournalEvidenceError):
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))


@pytest.mark.parametrize(
    "classification",
    [
        RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED,
        RecoveryAttemptEvidenceClass.ACCEPTED,
        RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
        RecoveryAttemptEvidenceClass.UNKNOWN,
    ],
)
def test_unresolved_attempt_outcomes_deny_recovery(
    classification: RecoveryAttemptEvidenceClass,
) -> None:
    effect = _effect((_attempt(classification),), state=EffectState.IN_PROGRESS)

    with pytest.raises(RecoveryUnresolvedEffectError) as raised:
        propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))

    assert raised.value.attempt_ids == (INVOCATION,)


def test_snapshot_grant_is_not_a_fresh_permit() -> None:
    retained = _retained(approvals=(_required_approval(),))
    snapshot = _snapshot(
        effects=(_effect((_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),)),),
        grants=(_grant(authority_epoch=2),),
    )
    request = _request(retained=retained, checkpoint=_checkpoint(retained), snapshot=snapshot)

    with pytest.raises(RecoveryUserInputRequired) as held:
        propose_journal_recovery(request)
    assert held.value.missing == (f"approval:{APPROVAL}",)

    denied = _required_approval().model_copy(update={"status": ApprovalStatus.DENIED})
    with pytest.raises(RecoveryApprovalError):
        propose_journal_recovery(
            _request(
                retained=retained,
                checkpoint=_checkpoint(retained),
                snapshot=snapshot,
                approvals=(denied,),
            )
        )

    proposal = propose_journal_recovery(
        _request(
            retained=retained,
            checkpoint=_checkpoint(retained),
            snapshot=snapshot,
            approvals=(_required_approval(),),
        )
    )
    assert proposal.approvals == (APPROVAL,)


def test_missing_required_evidence_holds_recovery() -> None:
    reference = "event:run-1/step-2"
    retained = _retained(
        observations=(ObservationRef(kind=ObservationKind.EVENT, ref=reference),),
        required_evidence=(reference,),
    )
    request = _request(retained=retained, checkpoint=_checkpoint(retained))

    with pytest.raises(RecoveryUserInputRequired) as held:
        propose_journal_recovery(request)

    assert held.value.missing == (f"evidence:{reference}",)


def test_caller_cannot_supply_attempt_classifications() -> None:
    request = _request()
    assert "effects" not in JournalRecoveryRequest.model_fields

    with pytest.raises(ValidationError):
        JournalRecoveryRequest.model_validate({**dict(request), "effects": []})


# ---------------------------------------------------------------------------
# Real SQLite journal integration
# ---------------------------------------------------------------------------

SQL_POLICY_DIGEST = "7" * 64
SQL_EVIDENCE_DIGEST = "6" * 64


def _sql_connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _sql_proposal() -> GrantProposal:
    return GrantProposal(
        tool_name="mail.create_draft",
        tool_version=1,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=frozenset({"mail.draft.create"}),
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256="1" * 64,
    )


def _sql_effect_model() -> LogicalEffect:
    return LogicalEffect(
        effect_id=EFFECT,
        binding=_binding(),
        effect_class=EffectClass.EXTERNAL_WRITE,
        target=RESOURCE,
        operation="mail.create_draft",
        proposal_digest=proposal_digest(_sql_proposal(), POLICY),
        idempotency_reference="2" * 64,
        state=EffectState.PROPOSED,
        current_attempt_sequence=0,
    )


def _sql_authorize_request() -> AuthorizeAttemptRequest:
    candidate = _sql_proposal()
    return AuthorizeAttemptRequest(
        principal_id=OWNER,
        effect=_sql_effect_model(),
        proposal=candidate,
        decision=ExactPolicyDecision(
            effect=PolicyEffect.ALLOW,
            reason=PolicyReason.ALLOWED,
            policy_version=POLICY,
            effective_scopes=frozenset({"mail.draft.create"}),
            proposal_digest=proposal_digest(candidate, POLICY),
            conditions=frozenset(),
        ),
        approval=ApprovalConsumption(
            approval_id=APPROVAL,
            version=1,
            expires_at=NOW + timedelta(minutes=5),
            state=ApprovalState.GRANTED,
        ),
        lease_fence=_fence(),
        expected_version=0,
        authorized_at=NOW,
        retry_authority=None,
    )


def _sql_seed(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO effect_journal_lease"
        " (owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
        " policy_version, authority_epoch) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(RUN),
            str(HOLDER),
            7,
            _fence().expires_at.isoformat(),
            POLICY,
            3,
        ),
    )
    connection.execute(
        "INSERT INTO effect_journal_approval"
        " (owner_id, tenant_id, approval_id, version, state, expires_at,"
        " run_id, task_id, proposal_digest, policy_version, authority_epoch,"
        " invocation_id, provisioned_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(OWNER),
            str(TENANT),
            str(APPROVAL),
            1,
            ApprovalState.GRANTED.value,
            (NOW + timedelta(minutes=5)).isoformat(),
            str(RUN),
            str(TASK),
            proposal_digest(_sql_proposal(), POLICY),
            POLICY,
            3,
            str(INVOCATION),
            NOW.isoformat(),
        ),
    )


def _sql_authorize(connection: sqlite3.Connection) -> AuthorizeAttemptReceipt:
    _sql_seed(connection)
    return authorize_effect_attempt(
        connection,
        principal=_principal(),
        request=_sql_authorize_request(),
        invocation_id=INVOCATION,
        claim_id=uuid4(),
        sample_authority=lambda: TrustedAuthority(
            now=NOW, policy_version=POLICY, authority_epoch=3
        ),
    )


def _sql_redeem(connection: sqlite3.Connection, authorized: AuthorizeAttemptReceipt) -> None:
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
            redeemed_at=NOW,
        ),
        sample_authority=lambda: TrustedAuthority(
            now=NOW, policy_version=POLICY, authority_epoch=3
        ),
    )


def _sql_settle(
    connection: sqlite3.Connection,
    authorized: AuthorizeAttemptReceipt,
    outcome: ReceiptOutcome,
) -> None:
    claim = authorized.claim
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
                outcome=outcome,
                evidence=EffectEvidence(
                    kind={
                        ReceiptOutcome.ACCEPTED: EvidenceKind.PROVIDER_ACKNOWLEDGED,
                        ReceiptOutcome.CONFIRMED: EvidenceKind.PROVIDER_CONFIRMED,
                    }[outcome],
                    evidence_digest=SQL_EVIDENCE_DIGEST,
                    observed_at=NOW,
                    provider_reference="provider-1",
                    trusted_executor=False,
                ),
                settled_at=NOW,
            ),
            expected_version=2,
            continuation=None,
        ),
        sample_authority=lambda: TrustedAuthority(
            now=NOW, policy_version=POLICY, authority_epoch=3
        ),
    )


def _sql_journal_request(
    connection: sqlite3.Connection, outcome: ReceiptOutcome
) -> JournalRecoveryRequest:
    authorized = _sql_authorize(connection)
    _sql_redeem(connection, authorized)
    _sql_settle(connection, authorized, outcome)
    snapshot = read_effect_recovery_evidence(
        connection,
        principal=_principal(),
        scope=RecoveryEffectScope(owner_id=OWNER, tenant_id=TENANT, run_id=RUN),
    )
    retained = _retained()
    return JournalRecoveryRequest(
        principal=_principal(),
        checkpoint=_checkpoint(retained),
        retained=retained,
        authority=_authority(),
        original_state=RunState.FAILED,
        snapshot=snapshot,
        new_run_id=NEW_RUN,
        allocation=_allocation(),
        now=NOW,
    )


@pytest.fixture()
def journal_connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = _sql_connect(tmp_path / "effect-journal.sqlite3")
    ensure_effect_journal_schema(connection)
    yield connection
    connection.close()


def test_real_sqlite_confirmed_receipt_admits_recovery(
    journal_connection: sqlite3.Connection,
) -> None:
    request = _sql_journal_request(journal_connection, ReceiptOutcome.CONFIRMED)

    proposal = propose_journal_recovery(request)

    assert proposal.original_run_id == RUN
    assert proposal.new_run_id == NEW_RUN
    assert proposal.reopens_original is False


def test_real_sqlite_accepted_receipt_still_denies_recovery(
    journal_connection: sqlite3.Connection,
) -> None:
    request = _sql_journal_request(journal_connection, ReceiptOutcome.ACCEPTED)

    with pytest.raises(RecoveryUnresolvedEffectError) as raised:
        propose_journal_recovery(request)

    assert raised.value.attempt_ids == (INVOCATION,)
