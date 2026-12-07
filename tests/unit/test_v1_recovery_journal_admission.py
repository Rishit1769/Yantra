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
    EffectDisposition,
    EffectReconciliation,
    ObservationKind,
    ObservationRef,
    ReconciliationSource,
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
    RecoveryAttestationError,
    RecoveryJournalEvidenceError,
    RecoveryReconciliationAttestation,
    RecoveryReconciliationError,
    RecoveryReconciliationScope,
    propose_journal_recovery,
    recovery_journal_snapshot_digest,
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


def _reconciliation(**updates: object) -> EffectReconciliation:
    fields: dict[str, object] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "run_id": RUN,
        "task_id": TASK,
        "effect_id": EFFECT,
        "attempt_id": INVOCATION,
        "attempt_sequence": 1,
        "claim_digest": CLAIM_DIGEST,
        "source": ReconciliationSource.PROVIDER_RECEIPT,
        "disposition": EffectDisposition.CONFIRMED,
        "evidence_digest": "5" * 64,
        "observed_at": NOW,
        "expires_at": NOW + timedelta(hours=1),
    }
    fields.update(updates)
    return EffectReconciliation.model_validate(fields)


def _request(
    *,
    retained: RetainedCheckpoint | None = None,
    checkpoint: TransitionCheckpoint | None = None,
    authority: RecoveryAuthority | None = None,
    snapshot: RecoveryJournalSnapshot | None = None,
    approvals: tuple[ApprovalEvidence, ...] = (),
    retained_evidence: tuple[str, ...] = (),
    reconciliations: tuple[EffectReconciliation, ...] = (),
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
        reconciliations=reconciliations,
        new_run_id=NEW_RUN,
        allocation=allocation or _allocation(),
        now=NOW,
    )


class ReconciliationAuthority:
    """Host-owned verifier attesting one exact snapshot and reconciliation set.

    It vouches only for the snapshot and reconciliation models it was built
    from, for the exact scope and authority epoch it kept. A foreign snapshot,
    another reconciliation set, a different scope or a negative verdict is a
    ``None`` result, as it would be for a real host that never verified those
    claims.
    """

    def __init__(
        self,
        snapshot: RecoveryJournalSnapshot,
        reconciliations: tuple[EffectReconciliation, ...],
        *,
        scope: RecoveryReconciliationScope | None = None,
        authority_epoch: int = 3,
        trusted: bool = True,
    ) -> None:
        self._snapshot_digest = recovery_journal_snapshot_digest(snapshot)
        self._digests = tuple(item.digest for item in reconciliations)
        self._scope = scope or RecoveryReconciliationScope(
            owner_id=OWNER, tenant_id=TENANT, run_id=RUN, task_id=TASK
        )
        self._authority_epoch = authority_epoch
        self._trusted = trusted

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
        if not self._trusted:
            return None
        if (
            snapshot_digest != self._snapshot_digest
            or scope != self._scope
            or authority_epoch != self._authority_epoch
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


class DigestOnlyReconciliationAuthority:
    """A verifier that answers with a well-formed but unrelated attestation."""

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
        del snapshot, snapshot_digest, reconciliations, reconciliation_digests
        return RecoveryReconciliationAttestation(
            snapshot_digest="0" * 64,
            owner_id=scope.owner_id,
            tenant_id=scope.tenant_id,
            run_id=scope.run_id,
            task_id=scope.task_id,
            authority_epoch=authority_epoch,
            reconciliation_digests=(),
        )


def _host(
    request: JournalRecoveryRequest,
    *,
    trusted: bool = True,
    scope: RecoveryReconciliationScope | None = None,
    authority_epoch: int | None = None,
) -> ReconciliationAuthority:
    return ReconciliationAuthority(
        request.snapshot,
        request.reconciliations,
        trusted=trusted,
        scope=scope,
        authority_epoch=(
            request.authority.authority_epoch if authority_epoch is None else authority_epoch
        ),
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


def test_reconciliation_settles_an_accepted_receipt_into_a_linked_run() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.ACCEPTED),), state=EffectState.ACCEPTED)
    reconciliation = _reconciliation()
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(reconciliation,))

    proposal = propose_journal_recovery(request, reconciliation_authority=_host(request))

    assert proposal.new_run_id == NEW_RUN
    assert proposal.original_run_id == RUN
    assert proposal.reopens_original is False


def test_human_review_settles_an_unknown_attempt_without_authorizing_replay() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    reconciliation = _reconciliation(
        source=ReconciliationSource.HUMAN_REVIEW, disposition=EffectDisposition.FAILED
    )
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(reconciliation,))

    proposal = propose_journal_recovery(request, reconciliation_authority=_host(request))

    assert proposal.reopens_original is False
    assert "reconciliations" not in type(proposal).model_fields
    assert not hasattr(proposal, "retry_authority")


def test_reconciliation_reference_satisfies_required_evidence() -> None:
    reference = f"effect-reconciliation:sha256:{_reconciliation().digest}"
    retained = _retained(
        observations=(ObservationRef(kind=ObservationKind.RECEIPT, ref=reference),),
        required_evidence=(reference,),
    )
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.ACCEPTED),), state=EffectState.ACCEPTED)
    request = _request(
        retained=retained,
        checkpoint=_checkpoint(retained),
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(),),
    )

    proposal = propose_journal_recovery(request, reconciliation_authority=_host(request))

    assert reference not in proposal.unavailable_observations
    assert [item.ref for item in proposal.observations] == [reference]


def test_reconciliation_has_no_caller_trust_flag() -> None:
    assert "trusted" not in EffectReconciliation.model_fields

    with pytest.raises(ValidationError):
        EffectReconciliation.model_validate({**dict(_reconciliation()), "trusted": True})


def test_forged_reconciliation_without_host_attestation_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    forged = _reconciliation(
        source=ReconciliationSource.HUMAN_REVIEW,
        disposition=EffectDisposition.CONFIRMED,
        evidence_digest="5" * 64,
    )
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(forged,))

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(request)


def test_negative_host_attestation_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request, trusted=False))


def test_attestation_for_another_scope_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))
    foreign = RecoveryReconciliationScope(
        owner_id=OWNER, tenant_id=TENANT, run_id=RUN, task_id=OTHER_TASK
    )

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request, scope=foreign))


def test_attestation_for_another_authority_epoch_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(
            request, reconciliation_authority=_host(request, authority_epoch=2)
        )


def test_attestation_for_another_reconciliation_set_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))
    stale = ReconciliationAuthority(request.snapshot, ())

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(request, reconciliation_authority=stale)


def test_digest_shaped_verdict_is_not_proof() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(
            request, reconciliation_authority=DigestOnlyReconciliationAuthority()
        )


def test_attestation_authority_is_not_a_request_field() -> None:
    assert "reconciliation_authority" not in JournalRecoveryRequest.model_fields
    request = _request()
    with pytest.raises(ValidationError):
        JournalRecoveryRequest.model_validate(
            {
                **dict(request),
                "reconciliation_authority": ReconciliationAuthority(request.snapshot, ()),
            }
        )


def test_no_reconciliation_request_needs_no_attestation() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),), state=EffectState.CONFIRMED
    )

    proposal = propose_journal_recovery(_request(snapshot=_snapshot(effects=(effect,))))

    assert proposal.original_run_id == RUN


@pytest.mark.parametrize(
    "disposition",
    [
        EffectDisposition.NO_EXTERNAL_REQUEST,
        EffectDisposition.UNKNOWN,
        EffectDisposition.ACCEPTED,
    ],
)
def test_reconciliation_cannot_assert_a_nonterminal_or_nondispatch_outcome(
    disposition: EffectDisposition,
) -> None:
    with pytest.raises(ValidationError):
        _reconciliation(disposition=disposition)


def test_reconciliation_for_a_foreign_owner_is_denied() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(owner_id=OTHER_OWNER),),
    )

    with pytest.raises(RecoveryScopeDeniedError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_for_an_unheld_attempt_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(attempt_id=SECOND_INVOCATION),),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_must_match_the_persisted_claim_digest() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(claim_digest="0" * 64),),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_must_match_the_persisted_attempt_sequence() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(attempt_sequence=2),),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_cannot_relabel_a_settled_attempt() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CONFIRMED),), state=EffectState.CONFIRMED
    )
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(_reconciliation(disposition=EffectDisposition.FAILED),),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_cannot_settle_a_claim_that_never_persisted_intent() -> None:
    effect = _effect(
        (_attempt(RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED),), state=EffectState.AUTHORIZED
    )
    request = _request(snapshot=_snapshot(effects=(effect,)), reconciliations=(_reconciliation(),))

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_observed_before_the_attempt_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(
            _reconciliation(
                observed_at=NOW - timedelta(seconds=1),
                expires_at=NOW + timedelta(hours=1),
            ),
        ),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_reconciliation_observed_after_the_trusted_clock_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(
            _reconciliation(
                observed_at=NOW + timedelta(seconds=1),
                expires_at=NOW + timedelta(hours=1),
            ),
        ),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_expired_reconciliation_is_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)
    request = _request(
        snapshot=_snapshot(effects=(effect,)),
        reconciliations=(
            _reconciliation(
                observed_at=NOW - timedelta(hours=2),
                expires_at=NOW,
            ),
        ),
    )

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))


def test_duplicate_reconciliations_for_one_attempt_are_refused() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)

    with pytest.raises(ValidationError):
        _request(
            snapshot=_snapshot(effects=(effect,)),
            reconciliations=(
                _reconciliation(),
                _reconciliation(source=ReconciliationSource.HUMAN_REVIEW),
            ),
        )


def test_unresolved_attempt_without_reconciliation_still_denies_recovery() -> None:
    effect = _effect((_attempt(RecoveryAttemptEvidenceClass.UNKNOWN),), state=EffectState.UNKNOWN)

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
    connection: sqlite3.Connection,
    outcome: ReceiptOutcome,
    *,
    reconciling: bool = False,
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
    attempt = snapshot.effects[0].attempts[0]
    reconciliations: tuple[EffectReconciliation, ...] = ()
    if reconciling:
        reconciliations = (
            _reconciliation(
                attempt_id=attempt.invocation_id,
                attempt_sequence=attempt.attempt_sequence,
                claim_digest=attempt.claim_digest,
                observed_at=attempt.issued_at,
                expires_at=NOW + timedelta(hours=1),
            ),
        )
    return JournalRecoveryRequest(
        principal=_principal(),
        checkpoint=_checkpoint(retained),
        retained=retained,
        authority=_authority(),
        original_state=RunState.FAILED,
        snapshot=snapshot,
        reconciliations=reconciliations,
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


def test_real_sqlite_accepted_receipt_admits_recovery_with_reconciliation(
    journal_connection: sqlite3.Connection,
) -> None:
    request = _sql_journal_request(journal_connection, ReceiptOutcome.ACCEPTED, reconciling=True)

    proposal = propose_journal_recovery(request, reconciliation_authority=_host(request))

    assert proposal.original_run_id == RUN
    assert proposal.new_run_id == NEW_RUN
    assert proposal.reopens_original is False


def test_real_sqlite_accepted_receipt_denies_recovery_without_attestation(
    journal_connection: sqlite3.Connection,
) -> None:
    request = _sql_journal_request(journal_connection, ReceiptOutcome.ACCEPTED, reconciling=True)

    with pytest.raises(RecoveryAttestationError):
        propose_journal_recovery(request)


def test_real_sqlite_confirmed_receipt_is_not_relabelled_by_reconciliation(
    journal_connection: sqlite3.Connection,
) -> None:
    request = _sql_journal_request(journal_connection, ReceiptOutcome.CONFIRMED, reconciling=True)

    with pytest.raises(RecoveryReconciliationError):
        propose_journal_recovery(request, reconciliation_authority=_host(request))
