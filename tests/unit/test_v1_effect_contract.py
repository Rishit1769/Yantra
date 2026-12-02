"""Red-first contracts for the durable effect journal (spec 12.5 / 13.4)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from yantra.core.serialization import CanonicalJSONLimitError
from yantra.storage.effect_contract import (
    MAX_EFFECT_ATTEMPTS,
    ApprovalConsumption,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    BatchContinuation,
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
    SettlementConflict,
    SettlementReceipt,
    TransactionKind,
    UncertaintyReason,
    approval_transition_allowed,
    attempt_transition_allowed,
    canonical_operation,
    claim_transition_allowed,
    effect_contract_digest,
    effect_transition_allowed,
    require_effect_transition,
    settlement_is_exact_replay,
)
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

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
RUN = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
EFFECT = UUID("00000000-0000-4000-8000-0000000000a5")
INVOCATION = UUID("00000000-0000-4000-8000-0000000000a6")
CLAIM = UUID("00000000-0000-4000-8000-0000000000a7")
CLAIM_HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
APPROVAL = UUID("00000000-0000-4000-8000-0000000000a9")
OTHER_ID = UUID("00000000-0000-4000-8000-0000000000b1")

POLICY = "v1"
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
EVIDENCE = "c" * 64
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)
T_LATER = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)

RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")


def binding(**overrides: object) -> EffectBinding:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "run_id": RUN,
        "task_id": TASK,
        "account": ACCOUNT,
        "policy_version": POLICY,
        "authority_epoch": 3,
    }
    values.update(overrides)
    return EffectBinding.model_validate(values)


def proposal(**overrides: object) -> GrantProposal:
    values: dict[str, object] = {
        "tool_name": "mail.create_draft",
        "tool_version": 1,
        "effect_class": EffectClass.EXTERNAL_WRITE,
        "required_scopes": frozenset({SCOPE}),
        "resource": RESOURCE,
        "account": ACCOUNT,
        "arguments_sha256": DIGEST_A,
    }
    values.update(overrides)
    return GrantProposal.model_validate(values)


def decision(candidate: GrantProposal | None = None, **overrides: object) -> ExactPolicyDecision:
    candidate = proposal() if candidate is None else candidate
    values: dict[str, object] = {
        "effect": PolicyEffect.ALLOW,
        "reason": PolicyReason.ALLOWED,
        "policy_version": POLICY,
        "effective_scopes": frozenset({SCOPE}),
        "proposal_digest": proposal_digest(candidate, POLICY),
        "conditions": frozenset(),
    }
    values.update(overrides)
    return ExactPolicyDecision.model_validate(values)


def fence(**overrides: object) -> LeaseFence:
    values: dict[str, object] = {
        "holder_id": CLAIM_HOLDER,
        "fence": 7,
        "expires_at": T_LATER,
    }
    values.update(overrides)
    return LeaseFence.model_validate(values)


def logical_effect(**overrides: object) -> LogicalEffect:
    candidate = overrides.pop("proposal", proposal())
    values: dict[str, object] = {
        "effect_id": EFFECT,
        "binding": binding(),
        "effect_class": EffectClass.EXTERNAL_WRITE,
        "target": RESOURCE,
        "operation": "mail.create_draft",
        "proposal_digest": proposal_digest(candidate, POLICY),
        "idempotency_reference": None,
        "state": EffectState.PROPOSED,
        "current_attempt_sequence": 0,
    }
    values.update(overrides)
    return LogicalEffect.model_validate(values)


def approval(**overrides: object) -> ApprovalConsumption:
    values: dict[str, object] = {
        "approval_id": APPROVAL,
        "version": 2,
        "expires_at": T_EXPIRES,
        "state": ApprovalState.GRANTED,
    }
    values.update(overrides)
    return ApprovalConsumption.model_validate(values)


def authorize_request(**overrides: object) -> AuthorizeAttemptRequest:
    values: dict[str, object] = {
        "principal_id": OWNER,
        "effect": logical_effect(),
        "proposal": proposal(),
        "decision": decision(),
        "approval": approval(),
        "lease_fence": fence(),
        "expected_version": 4,
        "authorized_at": T0,
        "retry_authority": None,
    }
    values.update(overrides)
    return AuthorizeAttemptRequest.model_validate(values)


def claim(**overrides: object) -> DispatchClaim:
    values: dict[str, object] = {
        "claim_id": CLAIM,
        "effect_id": EFFECT,
        "invocation_id": INVOCATION,
        "attempt_sequence": 1,
        "binding": binding(),
        "proposal_digest": proposal_digest(proposal(), POLICY),
        "lease_fence": fence(),
        "issued_at": T0,
        "expires_at": T_EXPIRES,
        "state": DispatchClaimState.ISSUED,
    }
    values.update(overrides)
    return DispatchClaim.model_validate(values)


def attempt(**overrides: object) -> EffectAttempt:
    values: dict[str, object] = {
        "invocation_id": INVOCATION,
        "effect_id": EFFECT,
        "sequence": 1,
        "state": AttemptState.CLAIMED,
        "claim_digest": claim().digest(),
        "recorded_at": T0,
        "updated_at": T0,
    }
    values.update(overrides)
    return EffectAttempt.model_validate(values)


def redeem_request(**overrides: object) -> RedeemClaimRequest:
    values: dict[str, object] = {
        "effect_id": EFFECT,
        "invocation_id": INVOCATION,
        "attempt_sequence": 1,
        "claim": claim(),
        "lease_fence": fence(),
        "expected_policy_version": POLICY,
        "redeemed_at": T0,
    }
    values.update(overrides)
    return RedeemClaimRequest.model_validate(values)


def evidence(**overrides: object) -> EffectEvidence:
    values: dict[str, object] = {
        "kind": EvidenceKind.PROVIDER_ACKNOWLEDGED,
        "evidence_digest": EVIDENCE,
        "observed_at": T0,
        "provider_reference": "provider-message-0001",
        "trusted_executor": False,
    }
    values.update(overrides)
    return EffectEvidence.model_validate(values)


def receipt(outcome: ReceiptOutcome, **overrides: object) -> SettlementReceipt:
    defaults: dict[str, object] = {
        ReceiptOutcome.ACCEPTED: {"evidence": evidence()},
        ReceiptOutcome.CONFIRMED: {"evidence": evidence(kind=EvidenceKind.PROVIDER_CONFIRMED)},
        ReceiptOutcome.PARTIAL: {"evidence": evidence()},
        ReceiptOutcome.FAILED: {
            "evidence": evidence(
                kind=EvidenceKind.PRE_DISPATCH_FAILED,
                provider_reference=None,
                trusted_executor=True,
            )
        },
        ReceiptOutcome.UNKNOWN: {
            "evidence": evidence(kind=EvidenceKind.DISPATCH_UNCERTAIN, provider_reference=None),
            "uncertainty_reason": UncertaintyReason.RECEIPT_NOT_RECORDED,
        },
    }
    values: dict[str, object] = {
        "effect_id": EFFECT,
        "invocation_id": INVOCATION,
        "attempt_sequence": 1,
        "claim_digest": claim().digest(),
        "outcome": outcome,
        "settled_at": T0,
    }
    values.update(defaults[outcome])
    values.update(overrides)
    return SettlementReceipt.model_validate(values)


def settle_request(**overrides: object) -> SettleAttemptRequest:
    values: dict[str, object] = {
        "binding": binding(),
        "effect_id": EFFECT,
        "invocation_id": INVOCATION,
        "attempt_sequence": 1,
        "claim_digest": claim().digest(),
        "expected_attempt_state": AttemptState.REDEEMED,
        "receipt": receipt(ReceiptOutcome.ACCEPTED),
        "expected_version": 5,
        "continuation": None,
    }
    values.update(overrides)
    return SettleAttemptRequest.model_validate(values)


# --- invalid enums -----------------------------------------------------------


def test_invalid_effect_state_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        logical_effect(state="dispatched")


def test_invalid_transaction_kind_is_rejected_for_redeem() -> None:
    with pytest.raises(ValidationError):
        redeem_request(transaction=TransactionKind.SETTLE_ATTEMPT)


def test_invalid_receipt_outcome_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        SettlementReceipt.model_validate(
            {**receipt(ReceiptOutcome.ACCEPTED).model_dump(), "outcome": "delivered"}
        )


# --- owner and version bindings ---------------------------------------------


def test_principal_must_own_the_effect_binding() -> None:
    with pytest.raises(ValidationError, match="principal does not own"):
        authorize_request(principal_id=OTHER_ID)


def test_decision_policy_version_must_match_binding() -> None:
    with pytest.raises(ValidationError, match="policy version"):
        authorize_request(decision=decision(policy_version="v2"))


def test_logical_effect_digest_must_bind_the_proposal() -> None:
    with pytest.raises(ValidationError, match="logical effect digest"):
        authorize_request(effect=logical_effect(proposal_digest=DIGEST_B))


def test_proposal_account_must_match_binding() -> None:
    candidate = proposal(account="other-account")
    with pytest.raises(ValidationError, match="account"):
        authorize_request(
            proposal=candidate,
            decision=decision(candidate),
            effect=logical_effect(proposal=candidate),
        )


def test_external_write_requires_account_binding() -> None:
    with pytest.raises(ValidationError, match="account"):
        logical_effect(binding=binding(account=None))


def test_consumed_approval_cannot_authorize_dispatch() -> None:
    with pytest.raises(ValidationError, match="GRANTED"):
        authorize_request(approval=approval(state=ApprovalState.CONSUMED))


# --- claim, invocation and fence mismatches ---------------------------------


def test_redeem_rejects_mismatched_invocation() -> None:
    with pytest.raises(ValidationError, match="invocation"):
        redeem_request(invocation_id=OTHER_ID)


def test_redeem_rejects_mismatched_lease_fence() -> None:
    with pytest.raises(ValidationError, match="fence"):
        redeem_request(lease_fence=fence(fence=8))


def test_redeem_rejects_expired_claim() -> None:
    with pytest.raises(ValidationError, match="expired"):
        redeem_request(redeemed_at=T_EXPIRES)


def test_redeem_rejects_already_redeemed_claim() -> None:
    with pytest.raises(ValidationError, match="ISSUED"):
        redeem_request(claim=claim(state=DispatchClaimState.REDEEMED))


def test_settle_rejects_mismatched_claim_digest() -> None:
    with pytest.raises(ValidationError, match="claim digest"):
        settle_request(claim_digest=DIGEST_B)


def test_authorize_receipt_requires_matching_claim_digest() -> None:
    other_claim = claim(claim_id=OTHER_ID)
    with pytest.raises(ValidationError, match="claim digest"):
        AuthorizeAttemptReceipt(
            committed_version=5,
            effect_state=EffectState.AUTHORIZED,
            attempt=attempt(claim_digest=DIGEST_B),
            claim=other_claim,
            event_sequence=9,
        )


def test_claim_expiry_cannot_outlive_lease_fence() -> None:
    with pytest.raises(ValidationError, match="lease"):
        claim(expires_at=datetime(2026, 1, 1, 12, 30, tzinfo=UTC))


# --- receipt evidence --------------------------------------------------------


def test_unknown_outcome_requires_an_uncertainty_reason() -> None:
    with pytest.raises(ValidationError, match="uncertainty reason"):
        SettlementReceipt(
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=claim().digest(),
            outcome=ReceiptOutcome.UNKNOWN,
            evidence=evidence(kind=EvidenceKind.DISPATCH_UNCERTAIN, provider_reference=None),
            settled_at=T0,
        )


def test_unknown_outcome_requires_dispatch_uncertain_evidence() -> None:
    with pytest.raises(ValidationError, match="dispatch-uncertain"):
        receipt(
            ReceiptOutcome.UNKNOWN,
            evidence=evidence(),
            uncertainty_reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
        )


def test_confirmed_outcome_requires_confirmed_evidence() -> None:
    with pytest.raises(ValidationError, match="evidence"):
        receipt(ReceiptOutcome.CONFIRMED, evidence=evidence())


def test_pre_dispatch_failure_requires_trusted_executor() -> None:
    with pytest.raises(ValidationError, match="trusted executor"):
        evidence(kind=EvidenceKind.PRE_DISPATCH_FAILED, provider_reference=None)


def test_accepted_is_not_confirmed_and_needs_no_reconciliation() -> None:
    accepted = receipt(ReceiptOutcome.ACCEPTED)
    assert accepted.completion_confirmed is False
    assert accepted.needs_reconciliation is False
    assert accepted.permits_automatic_retry is False


def test_confirmed_receipt_confirms_completion() -> None:
    confirmed = receipt(ReceiptOutcome.CONFIRMED)
    assert confirmed.completion_confirmed is True
    assert confirmed.needs_reconciliation is False


def test_unknown_receipt_requires_reconciliation_and_no_blind_retry() -> None:
    unknown = receipt(ReceiptOutcome.UNKNOWN)
    assert unknown.needs_reconciliation is True
    assert unknown.completion_confirmed is False
    assert unknown.permits_automatic_retry is False


def test_pre_dispatch_failure_receipt_permits_fenced_retry_only() -> None:
    failed = receipt(ReceiptOutcome.FAILED)
    assert failed.permits_automatic_retry is True
    assert failed.needs_reconciliation is False


def test_receipt_replay_is_exact_and_conflicts_are_rejected() -> None:
    committed = receipt(ReceiptOutcome.ACCEPTED)
    assert settlement_is_exact_replay(committed, receipt(ReceiptOutcome.ACCEPTED)) is True
    with pytest.raises(SettlementConflict, match="different settlement"):
        settlement_is_exact_replay(committed, receipt(ReceiptOutcome.CONFIRMED))
    with pytest.raises(ValueError, match="different attempts"):
        settlement_is_exact_replay(
            committed, receipt(ReceiptOutcome.ACCEPTED, invocation_id=OTHER_ID)
        )


def test_settlement_receipt_hides_raw_arguments_and_credentials() -> None:
    with pytest.raises(ValidationError):
        SettlementReceipt.model_validate(
            {**receipt(ReceiptOutcome.ACCEPTED).model_dump(), "arguments": {"body": "secret"}}
        )


# --- transaction separation and digests -------------------------------------


def test_transaction_kinds_are_distinct() -> None:
    assert len({kind.value for kind in TransactionKind}) == 3
    assert settle_request().transaction is TransactionKind.SETTLE_ATTEMPT
    assert authorize_request().transaction is TransactionKind.AUTHORIZE_ATTEMPT
    assert redeem_request().transaction is TransactionKind.REDEEM_CLAIM


def test_transaction_digests_are_distinct_for_the_same_attempt() -> None:
    digests = {
        authorize_request().digest(),
        redeem_request().digest(),
        settle_request().digest(),
    }
    assert len(digests) == 3


def test_logical_effect_digest_is_stable_and_field_sensitive() -> None:
    first = logical_effect().digest()
    second = logical_effect(idempotency_reference=DIGEST_B).digest()
    assert first == logical_effect().digest()
    assert first != second
    assert first != logical_effect(binding=binding(authority_epoch=4)).digest()


def test_claim_digest_binds_digest_expiry_and_fence() -> None:
    base = claim().digest()
    assert base == claim().digest()
    assert base != claim(proposal_digest=DIGEST_B).digest()
    assert base != claim(expires_at=T_LATER).digest()
    assert base != claim(lease_fence=fence(fence=8)).digest()


def test_effect_contract_digest_is_order_independent() -> None:
    assert effect_contract_digest({"b": 1, "a": 2}) == effect_contract_digest({"a": 2, "b": 1})


def test_effect_contract_digest_enforces_canonical_limits() -> None:
    with pytest.raises(CanonicalJSONLimitError):
        effect_contract_digest({f"k{index}": index for index in range(300)})
    with pytest.raises(CanonicalJSONLimitError):
        effect_contract_digest({"payload": "x" * 70_000})


# --- transitions and bounded retries ---------------------------------------


def test_effect_transitions_follow_the_approved_path() -> None:
    assert effect_transition_allowed(EffectState.PROPOSED, EffectState.AUTHORIZED)
    assert effect_transition_allowed(EffectState.AUTHORIZED, EffectState.IN_PROGRESS)
    assert effect_transition_allowed(EffectState.IN_PROGRESS, EffectState.ACCEPTED)
    assert effect_transition_allowed(EffectState.ACCEPTED, EffectState.CONFIRMED)
    assert effect_transition_allowed(EffectState.UNKNOWN, EffectState.RECONCILING)
    assert effect_transition_allowed(EffectState.RECONCILING, EffectState.CONFIRMED)


def test_terminal_effect_states_are_fail_closed() -> None:
    for terminal in (
        EffectState.CONFIRMED,
        EffectState.FAILED,
        EffectState.PARTIAL,
        EffectState.DENIED,
        EffectState.CANCELLED,
    ):
        assert not effect_transition_allowed(terminal, EffectState.AUTHORIZED)
    assert not effect_transition_allowed(EffectState.PROPOSED, EffectState.CONFIRMED)
    with pytest.raises(ValueError, match="not permitted"):
        require_effect_transition(EffectState.CONFIRMED, EffectState.IN_PROGRESS)


def test_attempt_and_claim_transitions_are_single_use() -> None:
    assert attempt_transition_allowed(AttemptState.RECORDED, AttemptState.CLAIMED)
    assert attempt_transition_allowed(AttemptState.REDEEMED, AttemptState.OUTBOUND_STARTED)
    assert attempt_transition_allowed(AttemptState.OUTBOUND_STARTED, AttemptState.UNKNOWN)
    assert not attempt_transition_allowed(AttemptState.RECEIPT_RECORDED, AttemptState.CLAIMED)
    assert claim_transition_allowed(DispatchClaimState.ISSUED, DispatchClaimState.REDEEMED)
    assert not claim_transition_allowed(DispatchClaimState.REDEEMED, DispatchClaimState.ISSUED)
    assert not claim_transition_allowed(DispatchClaimState.ISSUED, DispatchClaimState.ISSUED)


def test_redeemed_attempt_may_settle_without_a_synthetic_outbound_marker() -> None:
    # Transaction B commits REDEEMED together with the durable outbound intent;
    # a connector that never marks the outbound boundary still settles directly.
    assert attempt_transition_allowed(AttemptState.REDEEMED, AttemptState.RECEIPT_RECORDED)
    assert attempt_transition_allowed(AttemptState.OUTBOUND_STARTED, AttemptState.RECEIPT_RECORDED)
    assert attempt_transition_allowed(AttemptState.UNKNOWN, AttemptState.RECEIPT_RECORDED)
    assert not attempt_transition_allowed(AttemptState.CLAIMED, AttemptState.RECEIPT_RECORDED)
    assert not attempt_transition_allowed(AttemptState.RECORDED, AttemptState.RECEIPT_RECORDED)


def test_approval_is_never_returned_to_granted() -> None:
    assert approval_transition_allowed(ApprovalState.PENDING, ApprovalState.GRANTED)
    assert approval_transition_allowed(ApprovalState.GRANTED, ApprovalState.CONSUMED)
    assert not approval_transition_allowed(ApprovalState.CONSUMED, ApprovalState.GRANTED)
    assert not approval_transition_allowed(ApprovalState.EXPIRED, ApprovalState.GRANTED)


def test_retry_authority_is_bounded_and_digest_bound() -> None:
    effect_digest = proposal_digest(proposal(), POLICY)
    authority = RetryAuthority(
        proposal_digest=effect_digest,
        policy_version=POLICY,
        max_attempts=3,
        expires_at=T_LATER,
    )
    assert authority.permits(
        attempt_sequence=2, at=T0, effect_digest=effect_digest, policy_version=POLICY
    )
    assert not authority.permits(
        attempt_sequence=1, at=T0, effect_digest=effect_digest, policy_version=POLICY
    )
    assert not authority.permits(
        attempt_sequence=4, at=T0, effect_digest=effect_digest, policy_version=POLICY
    )
    assert not authority.permits(
        attempt_sequence=2, at=T_LATER, effect_digest=effect_digest, policy_version=POLICY
    )
    assert not authority.permits(
        attempt_sequence=2, at=T0, effect_digest=DIGEST_B, policy_version=POLICY
    )
    with pytest.raises(ValidationError):
        RetryAuthority(
            proposal_digest=effect_digest,
            policy_version=POLICY,
            max_attempts=MAX_EFFECT_ATTEMPTS + 1,
            expires_at=T_LATER,
        )


# --- committed receipt shapes ----------------------------------------------


def test_authorize_receipt_and_transaction_shapes_are_consistent() -> None:
    issued = claim()
    committed = AuthorizeAttemptReceipt(
        committed_version=5,
        effect_state=EffectState.AUTHORIZED,
        attempt=attempt(claim_digest=issued.digest()),
        claim=issued,
        event_sequence=9,
    )
    assert committed.claim.digest() == committed.attempt.claim_digest

    redeemed = RedeemClaimReceipt(
        committed_version=6,
        effect_state=EffectState.IN_PROGRESS,
        claim_digest=issued.digest(),
        claim_state=DispatchClaimState.REDEEMED,
        attempt_state=AttemptState.REDEEMED,
        outbound_intent=OutboundIntent(
            effect_id=EFFECT,
            invocation_id=INVOCATION,
            attempt_sequence=1,
            claim_digest=issued.digest(),
            target=RESOURCE,
            operation="mail.create_draft",
            idempotency_reference=DIGEST_B,
            created_at=T0,
        ),
    )
    assert redeemed.outbound_intent.claim_digest == redeemed.claim_digest

    settled = SettleAttemptReceipt(
        committed_version=7,
        receipt=receipt(ReceiptOutcome.UNKNOWN),
        event_sequence=10,
        cursor=4,
    )
    assert settled.effect_state is EffectState.UNKNOWN


def test_authorize_request_requires_proposed_effect() -> None:
    with pytest.raises(ValidationError, match="PROPOSED"):
        authorize_request(
            effect=logical_effect(state=EffectState.IN_PROGRESS, current_attempt_sequence=1)
        )


def test_retry_after_proven_failure_requires_authority() -> None:
    retrying = logical_effect(state=EffectState.AUTHORIZED, current_attempt_sequence=1)
    with pytest.raises(ValidationError, match="retry authority"):
        authorize_request(effect=retrying)


def test_retry_beyond_bounded_attempts_is_rejected() -> None:
    retrying = logical_effect(
        state=EffectState.AUTHORIZED, current_attempt_sequence=MAX_EFFECT_ATTEMPTS
    )
    authority = RetryAuthority(
        proposal_digest=proposal_digest(proposal(), POLICY),
        policy_version=POLICY,
        max_attempts=MAX_EFFECT_ATTEMPTS,
        expires_at=T_LATER,
    )
    with pytest.raises(ValidationError, match="retry authority"):
        authorize_request(effect=retrying, retry_authority=authority)


def test_canonical_operation_is_the_exact_proposal_tool_name() -> None:
    assert canonical_operation(proposal()) == "mail.create_draft"
    # No alias table or enum translation: a send-like tool stays send-like and
    # never maps onto the draft-creation operation.
    assert canonical_operation(proposal(tool_name="mail.send")) == "mail.send"


def test_authorize_request_rejects_a_target_outside_the_proposal() -> None:
    other = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0002")
    with pytest.raises(ValidationError, match="target does not match"):
        authorize_request(effect=logical_effect(target=other))


def test_authorize_request_rejects_a_translated_operation() -> None:
    with pytest.raises(ValidationError, match="operation does not match"):
        authorize_request(effect=logical_effect(operation="send_draft"))


def test_batch_continuation_is_bounded_to_known_positions() -> None:
    continuation = BatchContinuation(
        run_id=RUN,
        response_digest=DIGEST_A,
        proposal_digests=(DIGEST_A, DIGEST_B),
        next_position=2,
        pending_approval_id=APPROVAL,
    )
    assert continuation.next_position == 2
    with pytest.raises(ValidationError, match="position"):
        BatchContinuation(
            run_id=RUN,
            response_digest=DIGEST_A,
            proposal_digests=(DIGEST_A, DIGEST_B),
            next_position=3,
        )


def test_settlement_digest_covers_the_continuation_cursor() -> None:
    baseline = settle_request()
    continuation = BatchContinuation(
        run_id=baseline.binding.run_id,
        response_digest=DIGEST_A,
        proposal_digests=(DIGEST_B,),
        next_position=0,
    )
    ready = settle_request(continuation=continuation)
    advanced = settle_request(continuation=continuation.model_copy(update={"next_position": 1}))
    assert len({baseline.digest(), ready.digest(), advanced.digest()}) == 3
