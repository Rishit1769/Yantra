"""Focused tests for safe-checkpoint recovery admission (§13.1-13.3).

Each test builds canonical retained metadata and the persisted transition
checkpoint that would carry its digest, then exercises one refusal path or the
linked proposal. No storage is opened: recovery admission is pure.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.runtime.admission import ResourceVector
from yantra.runtime.recovery import (
    ApprovalEvidence,
    ApprovalRejection,
    ApprovalStatus,
    BudgetEnvelope,
    EffectAttemptEvidence,
    EffectDisposition,
    ObservationKind,
    ObservationRef,
    RecoveryApprovalError,
    RecoveryAuthority,
    RecoveryBudgetError,
    RecoveryCheckpointIntegrityError,
    RecoveryCheckpointStateError,
    RecoveryDefinitionDriftError,
    RecoveryPolicyDriftError,
    RecoveryRequest,
    RecoveryScopeDeniedError,
    RecoveryUnresolvedEffectError,
    RecoveryUserInputRequired,
    RetainedCheckpoint,
    propose_recovery,
)
from yantra.storage.transitions import TransitionCheckpoint

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
OWNER_ID = UUID("11111111-1111-4111-8111-111111111111")
TENANT_ID = UUID("22222222-2222-4222-8222-222222222222")
SESSION_ID = UUID("33333333-3333-4333-8333-333333333333")
RUN_ID = UUID("44444444-4444-4444-8444-444444444444")
TASK_ID = UUID("55555555-5555-4555-8555-555555555555")
CHECKPOINT_ID = UUID("66666666-6666-4666-8666-666666666666")
APPROVAL_ID = UUID("77777777-7777-4777-8777-777777777777")
EVIDENCE_REF = "event:run-4/step-9"
APPROVAL_SCOPE = "a" * 64
DEFINITION_DIGEST = "b" * 64
POLICY_DIGEST = "c" * 64
OTHER_DEFINITION_DIGEST = "d" * 64
OTHER_POLICY_DIGEST = "e" * 64


def _principal(*, owner_id: UUID = OWNER_ID, tenant_id: UUID = TENANT_ID) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=tenant_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _retained(**updates: Any) -> RetainedCheckpoint:
    base = RetainedCheckpoint(
        checkpoint_id=CHECKPOINT_ID,
        owner_id=OWNER_ID,
        tenant_id=TENANT_ID,
        session_id=SESSION_ID,
        run_id=RUN_ID,
        task_id=TASK_ID,
        state=RunState.WAITING_FOR_TOOL,
        state_version=4,
        event_cursor=9,
        definition_id="agent:demo",
        definition_digest=DEFINITION_DIGEST,
        policy_ref="policy:default",
        policy_digest=POLICY_DIGEST,
        authority_epoch=7,
        state_ref="artifact:sha256:" + "f" * 64,
        observations=(ObservationRef(kind=ObservationKind.EVENT, ref=EVIDENCE_REF),),
        required_evidence=(EVIDENCE_REF,),
        remaining_budget=BudgetEnvelope(
            resources=ResourceVector(execution=2, worker_slots=1),
            tokens=1000,
            cost_usd=Decimal("1.50"),
        ),
        committed_at=NOW - timedelta(minutes=5),
    )
    return base.model_copy(update=updates) if updates else base


def _checkpoint(retained: RetainedCheckpoint, **updates: Any) -> TransitionCheckpoint:
    checkpoint = TransitionCheckpoint(
        checkpoint_id=retained.checkpoint_id,
        run_id=retained.run_id,
        state_version=retained.state_version,
        event_cursor=retained.event_cursor,
        digest=retained.metadata_digest,
        state_ref=retained.state_ref,
    )
    return checkpoint.model_copy(update=updates) if updates else checkpoint


def _approval(**updates: Any) -> ApprovalEvidence:
    base = ApprovalEvidence(
        approval_id=APPROVAL_ID,
        scope_digest=APPROVAL_SCOPE,
        status=ApprovalStatus.GRANTED,
        expires_at=NOW + timedelta(hours=1),
    )
    return base.model_copy(update=updates) if updates else base


def _attempt_evidence(**updates: Any) -> EffectAttemptEvidence:
    return EffectAttemptEvidence.model_validate(
        {"owner_id": OWNER_ID, "tenant_id": TENANT_ID, "run_id": RUN_ID, **updates}
    )


def _allocation(**updates: Any) -> BudgetEnvelope:
    base = BudgetEnvelope(
        resources=ResourceVector(execution=1),
        tokens=400,
        cost_usd=Decimal("0.50"),
    )
    return base.model_copy(update=updates) if updates else base


def _request(**updates: Any) -> RecoveryRequest:
    retained = updates.get("retained", _retained())
    base = RecoveryRequest(
        principal=_principal(),
        checkpoint=_checkpoint(retained),
        retained=retained,
        authority=RecoveryAuthority(
            definition_id="agent:demo",
            definition_digest=DEFINITION_DIGEST,
            policy_ref="policy:default",
            policy_digest=POLICY_DIGEST,
            authority_epoch=7,
        ),
        original_state=RunState.FAILED,
        approvals=(),
        effects=(),
        retained_evidence=(EVIDENCE_REF,),
        new_run_id=uuid4(),
        allocation=_allocation(),
        now=NOW,
    )
    return base.model_copy(update=updates) if updates else base


def test_admits_linked_recovery_proposal() -> None:
    retained = _retained()
    request = _request(retained=retained)

    proposal = propose_recovery(request)

    assert proposal.new_run_id == request.new_run_id
    assert proposal.new_run_id != RUN_ID
    assert proposal.original_run_id == RUN_ID
    assert proposal.reopens_original is False
    assert proposal.source_state is RunState.WAITING_FOR_TOOL
    assert proposal.source_state_version == 4
    assert proposal.event_cursor == 9
    assert proposal.checkpoint_id == CHECKPOINT_ID
    assert proposal.session_id == SESSION_ID
    assert proposal.task_id == TASK_ID
    assert proposal.observations == retained.observations
    assert proposal.unavailable_observations == ()
    assert proposal.remaining_after_allocation.tokens == 600
    assert proposal.remaining_after_allocation.cost_usd == Decimal("1.00")
    assert proposal.remaining_after_allocation.resources.execution == 1
    assert proposal.remaining_after_allocation.resources.worker_slots == 1


@pytest.mark.parametrize("state", [RunState.FAILED, RunState.CANCELLED, RunState.OUTCOME_UNKNOWN])
def test_stopped_run_recovers_from_committed_checkpoint(state: RunState) -> None:
    proposal = propose_recovery(_request(original_state=state))
    assert proposal.source_state is RunState.WAITING_FOR_TOOL


def test_proposal_is_deterministic_and_inputs_are_unchanged() -> None:
    request = _request()
    retained_before = request.retained.model_dump()
    checkpoint_before = request.checkpoint.model_dump()

    first = propose_recovery(request)
    second = propose_recovery(request)

    assert first == second
    assert first.proposal_digest == second.proposal_digest
    assert request.retained.model_dump() == retained_before
    assert request.checkpoint.model_dump() == checkpoint_before
    assert request.retained.run_id == RUN_ID
    assert request.checkpoint.run_id == RUN_ID


def test_owner_scope_mismatch_is_denied() -> None:
    request = _request(principal=_principal(owner_id=uuid4()))

    with pytest.raises(RecoveryScopeDeniedError) as caught:
        propose_recovery(request)

    assert caught.value.code == "recovery_scope_denied"
    assert caught.value.holds_for_user_input is False


def test_tenant_scope_mismatch_is_denied() -> None:
    request = _request(principal=_principal(tenant_id=uuid4()))

    with pytest.raises(RecoveryScopeDeniedError):
        propose_recovery(request)


def test_checkpoint_from_another_run_is_denied() -> None:
    retained = _retained()
    request = _request(
        retained=retained,
        checkpoint=_checkpoint(retained, run_id=uuid4()),
    )

    with pytest.raises(RecoveryScopeDeniedError):
        propose_recovery(request)


def test_checkpoint_digest_tampering_is_denied() -> None:
    retained = _retained()
    request = _request(retained=retained, checkpoint=_checkpoint(retained, digest="0" * 64))

    with pytest.raises(RecoveryCheckpointIntegrityError):
        propose_recovery(request)


def test_checkpoint_cursor_tampering_is_denied() -> None:
    retained = _retained()
    request = _request(
        retained=retained,
        checkpoint=_checkpoint(retained, event_cursor=retained.event_cursor + 1),
    )

    with pytest.raises(RecoveryCheckpointIntegrityError):
        propose_recovery(request)


def test_checkpoint_version_tampering_is_denied() -> None:
    retained = _retained()
    request = _request(
        retained=retained,
        checkpoint=_checkpoint(retained, state_version=retained.state_version + 1),
    )

    with pytest.raises(RecoveryCheckpointIntegrityError):
        propose_recovery(request)


def test_checkpoint_state_reference_tampering_is_denied() -> None:
    retained = _retained()
    request = _request(
        retained=retained,
        checkpoint=_checkpoint(retained, state_ref="artifact:sha256:" + "1" * 64),
    )

    with pytest.raises(RecoveryCheckpointIntegrityError):
        propose_recovery(request)


def test_retained_metadata_tampering_is_denied() -> None:
    original = _retained()
    tampered = original.model_copy(update={"event_cursor": original.event_cursor + 1})
    request = _request(retained=tampered, checkpoint=_checkpoint(original))

    with pytest.raises(RecoveryCheckpointIntegrityError):
        propose_recovery(request)


def test_checkpoint_rejects_stream_buffers_and_message_content() -> None:
    with pytest.raises(ValidationError):
        RetainedCheckpoint.model_validate(
            {**_retained().model_dump(), "partial_stream": "unfinished model output"}
        )
    with pytest.raises(ValidationError):
        RetainedCheckpoint.model_validate(
            {**_retained().model_dump(), "messages": [{"role": "assistant"}]}
        )


def test_observation_reference_rejects_raw_content() -> None:
    with pytest.raises(ValidationError):
        ObservationRef(kind=ObservationKind.EVENT, ref="the model said hello")


def test_required_evidence_must_be_a_permitted_observation() -> None:
    with pytest.raises(ValidationError):
        RetainedCheckpoint.model_validate(
            {
                **_retained().model_dump(),
                "required_evidence": ("receipt:never-permitted",),
            }
        )


def test_definition_drift_is_denied() -> None:
    request = _request(
        authority=RecoveryAuthority(
            definition_id="agent:demo",
            definition_digest=OTHER_DEFINITION_DIGEST,
            policy_ref="policy:default",
            policy_digest=POLICY_DIGEST,
            authority_epoch=7,
        )
    )

    with pytest.raises(RecoveryDefinitionDriftError):
        propose_recovery(request)


def test_policy_drift_is_denied() -> None:
    request = _request(
        authority=RecoveryAuthority(
            definition_id="agent:demo",
            definition_digest=DEFINITION_DIGEST,
            policy_ref="policy:default",
            policy_digest=OTHER_POLICY_DIGEST,
            authority_epoch=7,
        )
    )

    with pytest.raises(RecoveryPolicyDriftError):
        propose_recovery(request)


def test_expired_approval_is_denied() -> None:
    retained = _retained(approvals=(_approval(expires_at=NOW - timedelta(seconds=1)),))
    request = _request(
        retained=retained, approvals=(_approval(expires_at=NOW - timedelta(seconds=1)),)
    )

    with pytest.raises(RecoveryApprovalError) as caught:
        propose_recovery(request)

    assert caught.value.reason is ApprovalRejection.EXPIRED
    assert caught.value.approval_ids == (APPROVAL_ID,)


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (ApprovalStatus.DENIED, ApprovalRejection.DENIED),
        (ApprovalStatus.REVOKED, ApprovalRejection.REVOKED),
        (ApprovalStatus.CONSUMED, ApprovalRejection.CONSUMED),
        (ApprovalStatus.EXPIRED, ApprovalRejection.EXPIRED),
    ],
)
def test_stale_approval_states_are_denied(
    status: ApprovalStatus, reason: ApprovalRejection
) -> None:
    retained = _retained(approvals=(_approval(),))
    request = _request(retained=retained, approvals=(_approval(status=status),))

    with pytest.raises(RecoveryApprovalError) as caught:
        propose_recovery(request)

    assert caught.value.reason is reason


def test_approval_scope_mismatch_is_denied() -> None:
    retained = _retained(approvals=(_approval(),))
    request = _request(retained=retained, approvals=(_approval(scope_digest="9" * 64),))

    with pytest.raises(RecoveryApprovalError) as caught:
        propose_recovery(request)

    assert caught.value.reason is ApprovalRejection.SCOPE_MISMATCH


def test_pending_approval_is_a_user_input_hold_not_a_denial() -> None:
    retained = _retained(approvals=(_approval(),))
    request = _request(retained=retained, approvals=(_approval(status=ApprovalStatus.PENDING),))

    with pytest.raises(RecoveryUserInputRequired) as caught:
        propose_recovery(request)

    assert caught.value.holds_for_user_input is True
    assert caught.value.code == "recovery_user_input_required"
    assert caught.value.missing == (f"approval:{APPROVAL_ID}",)


def test_unresolved_effect_is_denied() -> None:
    attempt_id = uuid4()
    request = _request(
        effects=(_attempt_evidence(attempt_id=attempt_id, disposition=EffectDisposition.UNKNOWN),)
    )

    with pytest.raises(RecoveryUnresolvedEffectError) as caught:
        propose_recovery(request)

    assert caught.value.attempt_ids == (attempt_id,)


def test_unreconciled_effect_is_denied() -> None:
    request = _request(
        effects=(_attempt_evidence(attempt_id=uuid4(), disposition=EffectDisposition.UNRECONCILED),)
    )

    with pytest.raises(RecoveryUnresolvedEffectError):
        propose_recovery(request)


def test_terminal_effect_without_retained_receipt_is_a_hold() -> None:
    attempt_id = uuid4()
    request = _request(
        effects=(
            _attempt_evidence(
                attempt_id=attempt_id,
                disposition=EffectDisposition.CONFIRMED,
                evidence_ref="receipt:not-retained",
            ),
        )
    )

    with pytest.raises(RecoveryUserInputRequired) as caught:
        propose_recovery(request)

    assert caught.value.missing == (f"effect:{attempt_id}",)


def test_missing_required_evidence_is_a_typed_hold() -> None:
    request = _request(retained_evidence=())

    with pytest.raises(RecoveryUserInputRequired) as caught:
        propose_recovery(request)

    assert caught.value.missing == (f"evidence:{EVIDENCE_REF}",)
    assert caught.value.holds_for_user_input is True


def test_budget_over_allocation_is_denied() -> None:
    request = _request(allocation=_allocation(tokens=5000))

    with pytest.raises(RecoveryBudgetError) as caught:
        propose_recovery(request)

    assert caught.value.reason == "over_allocation"
    assert caught.value.dimensions == ("tokens",)


def test_budget_cost_over_allocation_is_denied() -> None:
    request = _request(allocation=_allocation(cost_usd=Decimal("9.99")))

    with pytest.raises(RecoveryBudgetError) as caught:
        propose_recovery(request)

    assert caught.value.dimensions == ("cost_usd",)


def test_unverified_remaining_budget_is_denied() -> None:
    retained = _retained(
        remaining_budget=BudgetEnvelope(
            resources=ResourceVector(execution=2), tokens=None, cost_usd=Decimal("1.50")
        )
    )
    request = _request(retained=retained)

    with pytest.raises(RecoveryBudgetError) as caught:
        propose_recovery(request)

    assert caught.value.reason == "unverified_budget"
    assert caught.value.dimensions == ("tokens",)


def test_empty_allocation_is_denied() -> None:
    request = _request(allocation=BudgetEnvelope(resources=ResourceVector()))

    with pytest.raises(RecoveryBudgetError) as caught:
        propose_recovery(request)

    assert caught.value.reason == "empty_allocation"


@pytest.mark.parametrize("state", [RunState.RUNNING, RunState.WAITING_FOR_TOOL])
def test_active_run_is_denied(state: RunState) -> None:
    with pytest.raises(RecoveryCheckpointStateError):
        propose_recovery(_request(original_state=state))


def test_completed_run_is_denied() -> None:
    with pytest.raises(RecoveryCheckpointStateError):
        propose_recovery(_request(original_state=RunState.COMPLETED))


def test_recovery_requires_a_new_run_identifier() -> None:
    with pytest.raises(ValidationError):
        RecoveryRequest(
            principal=_principal(),
            checkpoint=_checkpoint(_retained()),
            retained=_retained(),
            authority=RecoveryAuthority(
                definition_id="agent:demo",
                definition_digest=DEFINITION_DIGEST,
                policy_ref="policy:default",
                policy_digest=POLICY_DIGEST,
                authority_epoch=7,
            ),
            original_state=RunState.FAILED,
            effects=(),
            new_run_id=RUN_ID,
            allocation=_allocation(),
            now=NOW,
        )


def test_retained_checkpoint_rejects_terminal_state() -> None:
    with pytest.raises(ValidationError):
        RetainedCheckpoint.model_validate(
            {**_retained().model_dump(), "state": RunState.FAILED.value}
        )


def test_retained_digest_normalizes_timestamp_spelling() -> None:
    plus_two = timezone(timedelta(hours=2))
    retained = _retained()
    other_offset = retained.model_copy(
        update={"committed_at": retained.committed_at.astimezone(plus_two)}
    )

    assert other_offset.committed_at == retained.committed_at
    assert other_offset.metadata_digest == retained.metadata_digest


def test_revoked_authority_epoch_denies_recovery_without_policy_text_change() -> None:
    request = _request()
    request = request.model_copy(
        update={"authority": request.authority.model_copy(update={"authority_epoch": 8})}
    )
    with pytest.raises(RecoveryPolicyDriftError):
        propose_recovery(request)


def test_effect_evidence_from_another_run_cannot_clear_recovery() -> None:
    request = _request(
        effects=(
            _attempt_evidence(
                attempt_id=uuid4(),
                run_id=uuid4(),
                disposition=EffectDisposition.NO_EXTERNAL_REQUEST,
                evidence_ref=EVIDENCE_REF,
            ),
        )
    )
    with pytest.raises(RecoveryScopeDeniedError):
        propose_recovery(request)


def test_recovery_budget_digest_and_subtraction_ignore_ambient_decimal_precision() -> None:
    budget = BudgetEnvelope(cost_usd=Decimal("13.456789"))
    expected = budget.canonical_document()
    with localcontext() as context:
        context.prec = 2
        assert budget.canonical_document() == expected
        result = budget.remaining_after(BudgetEnvelope(cost_usd=Decimal("0.012345")))
    assert result.cost_usd == Decimal("13.444444")
