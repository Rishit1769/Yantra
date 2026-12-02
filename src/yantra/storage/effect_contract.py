"""Immutable effect-journal transaction contracts (specification 12.5 and 13.4).

The durable effect journal splits one consequential action across three commits:

* Transaction A (``AuthorizeAttemptRequest``/``AuthorizeAttemptReceipt``) revalidates
  the exact proposal, consumes one approval, records the attempt and mints the
  single-use dispatch claim.
* Transaction B (``RedeemClaimRequest``/``RedeemClaimReceipt``) redeems the claim
  once against the current fence and policy, and persists outbound intent before
  the network boundary is crossed.
* Transaction C (``SettleAttemptRequest``/``SettleAttemptReceipt``) records one
  receipt, attempt/effect settlement, event and batch cursor.

This module defines data shapes and fail-closed transition predicates only. It
does not persist records, mint live claims, dispatch effects, or integrate with
the runtime. The existing process-local ``ExecutionAuthorization`` claim in
``yantra.tools.execution`` remains a separate, non-durable API.

Records intentionally carry no raw arguments or credential payloads: proposal
and evidence are represented by canonical digests, and every timestamp must be
timezone-aware UTC.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictBool,
    model_validator,
)

from yantra.core.serialization import canonical_json_digest
from yantra.tools.policy import (
    AccountRef,
    CanonicalResource,
    EffectClass,
    ExactPolicyDecision,
    GrantProposal,
    PolicyEffect,
    PolicyVersion,
    Sha256Digest,
    proposal_digest,
)

EFFECT_CONTRACT_SCHEMA_VERSION: Final = "storage.effect-journal/1"
MAX_EFFECT_ATTEMPTS: Final = 8
MAX_EFFECT_DOCUMENT_BYTES: Final = 65_536
MAX_EFFECT_DOCUMENT_DEPTH: Final = 16
MAX_EFFECT_DOCUMENT_ITEMS: Final = 256


class EffectContractError(ValueError):
    """Rejected effect-journal transition, binding, or replay; messages are payload-free."""


class SettlementConflict(EffectContractError):
    """A different settlement is already recorded for the same attempt."""


class EffectState(StrEnum):
    """Logical effect lifecycle; durable state survives retries and recovery runs."""

    PROPOSED = "proposed"
    AUTHORIZED = "authorized"
    IN_PROGRESS = "in_progress"
    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"
    RECONCILING = "reconciling"
    DENIED = "denied"
    CANCELLED = "cancelled"


class AttemptState(StrEnum):
    """One external attempt; every dispatch gets a fresh attempt identity."""

    RECORDED = "recorded"
    CLAIMED = "claimed"
    REDEEMED = "redeemed"
    OUTBOUND_STARTED = "outbound_started"
    RECEIPT_RECORDED = "receipt_recorded"
    PRE_DISPATCH_FAILED = "pre_dispatch_failed"
    UNKNOWN = "unknown"


class ApprovalState(StrEnum):
    """Approval lifecycle; a granted approval is consumed at most once."""

    PENDING = "pending"
    GRANTED = "granted"
    DENIED = "denied"
    EXPIRED = "expired"
    REVOKED = "revoked"
    CONSUMED = "consumed"


class DispatchClaimState(StrEnum):
    """Single-use dispatch claim lifecycle; redemption happens at most once."""

    ISSUED = "issued"
    REDEEMED = "redeemed"
    EXPIRED = "expired"
    REVOKED = "revoked"


class ReceiptOutcome(StrEnum):
    """Receipt classification; acceptance is not confirmation."""

    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"


class EvidenceKind(StrEnum):
    """What the recorded evidence can actually prove."""

    PROVIDER_ACKNOWLEDGED = "provider_acknowledged"
    PROVIDER_CONFIRMED = "provider_confirmed"
    PROVIDER_REJECTED = "provider_rejected"
    PRE_DISPATCH_FAILED = "pre_dispatch_failed"
    DISPATCH_UNCERTAIN = "dispatch_uncertain"


class UncertaintyReason(StrEnum):
    """Bounded reason an outcome remains unknown and requires reconciliation."""

    OUTBOUND_ACCEPTANCE_UNKNOWN = "outbound_acceptance_unknown"
    RECEIPT_NOT_RECORDED = "receipt_not_recorded"
    RECONCILIATION_UNAVAILABLE = "reconciliation_unavailable"
    FENCE_LOST_DURING_DISPATCH = "fence_lost_during_dispatch"


class TransactionKind(StrEnum):
    """Discriminator keeping the three journal transactions disjoint."""

    AUTHORIZE_ATTEMPT = "authorize_attempt"
    REDEEM_CLAIM = "redeem_claim"
    SETTLE_ATTEMPT = "settle_attempt"


def _require_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("effect-journal timestamps must be timezone-aware UTC")
    return value


UtcTimestamp = Annotated[datetime, AfterValidator(_require_utc)]

OperationName = Annotated[
    str,
    Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"),
]

ProviderReference = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$"),
]


def canonical_operation(proposal: GrantProposal) -> OperationName:
    """Return the exact operation an approved proposal authorizes.

    The binding is the trusted proposal's ``tool_name`` verbatim. YANTRA never
    translates, aliases or maps an operation from caller input or from an enum,
    so the logical effect's ``operation`` must equal this string byte-for-byte
    before transaction A may persist it. A proposal naming ``mail.create_draft``
    authorizes exactly that operation and nothing adjacent such as
    ``mail.send``.
    """
    return proposal.tool_name


_EFFECT_TRANSITIONS: Final[Mapping[EffectState, frozenset[EffectState]]] = {
    EffectState.PROPOSED: frozenset(
        {EffectState.AUTHORIZED, EffectState.DENIED, EffectState.CANCELLED}
    ),
    EffectState.AUTHORIZED: frozenset({EffectState.IN_PROGRESS, EffectState.CANCELLED}),
    EffectState.IN_PROGRESS: frozenset(
        {
            EffectState.ACCEPTED,
            EffectState.CONFIRMED,
            EffectState.PARTIAL,
            EffectState.FAILED,
            EffectState.UNKNOWN,
        }
    ),
    EffectState.ACCEPTED: frozenset(
        {EffectState.CONFIRMED, EffectState.PARTIAL, EffectState.FAILED, EffectState.UNKNOWN}
    ),
    EffectState.UNKNOWN: frozenset({EffectState.RECONCILING}),
    EffectState.RECONCILING: frozenset(
        {
            EffectState.CONFIRMED,
            EffectState.PARTIAL,
            EffectState.FAILED,
            EffectState.UNKNOWN,
        }
    ),
    EffectState.CONFIRMED: frozenset(),
    EffectState.PARTIAL: frozenset(),
    EffectState.FAILED: frozenset(),
    EffectState.DENIED: frozenset(),
    EffectState.CANCELLED: frozenset(),
}

_ATTEMPT_TRANSITIONS: Final[Mapping[AttemptState, frozenset[AttemptState]]] = {
    AttemptState.RECORDED: frozenset({AttemptState.CLAIMED}),
    AttemptState.CLAIMED: frozenset({AttemptState.REDEEMED, AttemptState.PRE_DISPATCH_FAILED}),
    AttemptState.REDEEMED: frozenset(
        {
            AttemptState.OUTBOUND_STARTED,
            # A connector that does not mark the outbound boundary settles the
            # redeemed attempt directly; redemption already committed the
            # durable outbound intent before the external call.
            AttemptState.RECEIPT_RECORDED,
            AttemptState.UNKNOWN,
            AttemptState.PRE_DISPATCH_FAILED,
        }
    ),
    AttemptState.OUTBOUND_STARTED: frozenset({AttemptState.RECEIPT_RECORDED, AttemptState.UNKNOWN}),
    AttemptState.UNKNOWN: frozenset({AttemptState.RECEIPT_RECORDED}),
    AttemptState.RECEIPT_RECORDED: frozenset(),
    AttemptState.PRE_DISPATCH_FAILED: frozenset(),
}

_APPROVAL_TRANSITIONS: Final[Mapping[ApprovalState, frozenset[ApprovalState]]] = {
    ApprovalState.PENDING: frozenset(
        {ApprovalState.GRANTED, ApprovalState.DENIED, ApprovalState.EXPIRED, ApprovalState.REVOKED}
    ),
    ApprovalState.GRANTED: frozenset(
        {ApprovalState.CONSUMED, ApprovalState.EXPIRED, ApprovalState.REVOKED}
    ),
    ApprovalState.DENIED: frozenset(),
    ApprovalState.EXPIRED: frozenset(),
    ApprovalState.REVOKED: frozenset(),
    ApprovalState.CONSUMED: frozenset(),
}

_CLAIM_TRANSITIONS: Final[Mapping[DispatchClaimState, frozenset[DispatchClaimState]]] = {
    DispatchClaimState.ISSUED: frozenset(
        {DispatchClaimState.REDEEMED, DispatchClaimState.EXPIRED, DispatchClaimState.REVOKED}
    ),
    DispatchClaimState.REDEEMED: frozenset(),
    DispatchClaimState.EXPIRED: frozenset(),
    DispatchClaimState.REVOKED: frozenset(),
}

_OUTCOME_EVIDENCE: Final[Mapping[ReceiptOutcome, frozenset[EvidenceKind]]] = {
    ReceiptOutcome.ACCEPTED: frozenset({EvidenceKind.PROVIDER_ACKNOWLEDGED}),
    ReceiptOutcome.CONFIRMED: frozenset({EvidenceKind.PROVIDER_CONFIRMED}),
    ReceiptOutcome.PARTIAL: frozenset(
        {EvidenceKind.PROVIDER_ACKNOWLEDGED, EvidenceKind.PROVIDER_CONFIRMED}
    ),
    ReceiptOutcome.FAILED: frozenset(
        {EvidenceKind.PRE_DISPATCH_FAILED, EvidenceKind.PROVIDER_REJECTED}
    ),
    ReceiptOutcome.UNKNOWN: frozenset({EvidenceKind.DISPATCH_UNCERTAIN}),
}

_OUTCOME_EFFECT_STATE: Final[Mapping[ReceiptOutcome, EffectState]] = {
    ReceiptOutcome.ACCEPTED: EffectState.ACCEPTED,
    ReceiptOutcome.CONFIRMED: EffectState.CONFIRMED,
    ReceiptOutcome.PARTIAL: EffectState.PARTIAL,
    ReceiptOutcome.FAILED: EffectState.FAILED,
    ReceiptOutcome.UNKNOWN: EffectState.UNKNOWN,
}

_SETTLEABLE_ATTEMPT_STATES: Final[frozenset[AttemptState]] = frozenset(
    {AttemptState.REDEEMED, AttemptState.OUTBOUND_STARTED, AttemptState.UNKNOWN}
)


def effect_transition_allowed(previous: EffectState, following: EffectState) -> bool:
    """Return whether one logical effect transition is permitted (terminal states refuse)."""
    return following in _EFFECT_TRANSITIONS[previous]


def attempt_transition_allowed(previous: AttemptState, following: AttemptState) -> bool:
    """Return whether one attempt transition is permitted."""
    return following in _ATTEMPT_TRANSITIONS[previous]


def approval_transition_allowed(previous: ApprovalState, following: ApprovalState) -> bool:
    """Return whether one approval transition is permitted; consumption is terminal."""
    return following in _APPROVAL_TRANSITIONS[previous]


def claim_transition_allowed(previous: DispatchClaimState, following: DispatchClaimState) -> bool:
    """Return whether one dispatch-claim transition is permitted; redemption is terminal."""
    return following in _CLAIM_TRANSITIONS[previous]


def require_effect_transition(previous: EffectState, following: EffectState) -> None:
    """Raise when a logical effect transition is not permitted."""
    if not effect_transition_allowed(previous, following):
        raise EffectContractError(
            f"effect transition {previous.value} -> {following.value} is not permitted"
        )


def require_attempt_transition(previous: AttemptState, following: AttemptState) -> None:
    """Raise when an attempt transition is not permitted."""
    if not attempt_transition_allowed(previous, following):
        raise EffectContractError(
            f"attempt transition {previous.value} -> {following.value} is not permitted"
        )


def require_approval_transition(previous: ApprovalState, following: ApprovalState) -> None:
    """Raise when an approval transition is not permitted."""
    if not approval_transition_allowed(previous, following):
        raise EffectContractError(
            f"approval transition {previous.value} -> {following.value} is not permitted"
        )


def require_claim_transition(previous: DispatchClaimState, following: DispatchClaimState) -> None:
    """Raise when a dispatch-claim transition is not permitted."""
    if not claim_transition_allowed(previous, following):
        raise EffectContractError(
            f"claim transition {previous.value} -> {following.value} is not permitted"
        )


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def effect_contract_digest(document: Mapping[str, JsonValue]) -> Sha256Digest:
    """Return a bounded canonical digest under the effect-journal schema version."""
    return canonical_json_digest(
        document,
        schema_version=EFFECT_CONTRACT_SCHEMA_VERSION,
        max_bytes=MAX_EFFECT_DOCUMENT_BYTES,
        max_depth=MAX_EFFECT_DOCUMENT_DEPTH,
        max_collection_items=MAX_EFFECT_DOCUMENT_ITEMS,
    )


def _binding_document(binding: EffectBinding) -> dict[str, JsonValue]:
    return {
        "account": binding.account,
        "authority_epoch": binding.authority_epoch,
        "owner_id": str(binding.owner_id),
        "policy_version": binding.policy_version,
        "run_id": str(binding.run_id),
        "task_id": str(binding.task_id),
        "tenant_id": str(binding.tenant_id),
    }


def _fence_document(fence: LeaseFence) -> dict[str, JsonValue]:
    return {
        "expires_at": _utc_text(fence.expires_at),
        "fence": fence.fence,
        "holder_id": str(fence.holder_id),
    }


def _resource_document(resource: CanonicalResource) -> dict[str, JsonValue]:
    return {"identifier": resource.identifier, "kind": resource.kind.value}


class LeaseFence(BaseModel):
    """Fencing token and expiry a worker must hold to redeem and settle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    holder_id: UUID
    fence: int = Field(ge=1)
    expires_at: UtcTimestamp


class EffectBinding(BaseModel):
    """Immutable owner/run/task/account and policy binding for one logical effect.

    The binding is recorded once and never rewritten by retries or recovery runs;
    a new recovery run links through the effect identity instead.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    task_id: UUID
    account: AccountRef | None = None
    policy_version: PolicyVersion
    authority_epoch: int = Field(ge=0)

    def digest(self) -> Sha256Digest:
        return effect_contract_digest(_binding_document(self))


class LogicalEffect(BaseModel):
    """Stable logical effect record; retries keep this identity and add attempts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect_id: UUID
    binding: EffectBinding
    effect_class: EffectClass
    target: CanonicalResource
    operation: OperationName
    proposal_digest: Sha256Digest
    idempotency_reference: Sha256Digest | None = None
    state: EffectState = EffectState.PROPOSED
    current_attempt_sequence: int = Field(default=0, ge=0, le=MAX_EFFECT_ATTEMPTS)

    @model_validator(mode="after")
    def bindings_and_sequence_are_consistent(self) -> LogicalEffect:
        if self.effect_class is EffectClass.EXTERNAL_WRITE and self.binding.account is None:
            raise ValueError("external write effects require an account binding")
        if self.state in {
            EffectState.PROPOSED,
            EffectState.DENIED,
            EffectState.CANCELLED,
        }:
            if self.current_attempt_sequence != 0:
                raise ValueError("undispatched effects must not reference an attempt")
        elif self.current_attempt_sequence < 1:
            raise ValueError("dispatched effects require a current attempt sequence")
        return self

    def digest(self) -> Sha256Digest:
        """Return the stable digest that survives retries of the same effect."""
        return effect_contract_digest(
            {
                "binding": _binding_document(self.binding),
                "effect_class": self.effect_class.value,
                "effect_id": str(self.effect_id),
                "idempotency_reference": self.idempotency_reference,
                "operation": self.operation,
                "proposal_digest": self.proposal_digest,
                "target": _resource_document(self.target),
            }
        )


class EffectAttempt(BaseModel):
    """One external attempt with a fresh invocation identity per dispatch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    invocation_id: UUID
    effect_id: UUID
    sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    state: AttemptState
    claim_digest: Sha256Digest | None = None
    recorded_at: UtcTimestamp
    updated_at: UtcTimestamp

    @model_validator(mode="after")
    def claim_digest_matches_state(self) -> EffectAttempt:
        if self.state is AttemptState.RECORDED:
            if self.claim_digest is not None:
                raise ValueError("recorded attempts do not yet carry a claim digest")
        elif self.claim_digest is None:
            raise ValueError("claimed or later attempts require a dispatch claim digest")
        if self.updated_at < self.recorded_at:
            raise ValueError("attempt update time cannot precede its recording time")
        return self


class DispatchClaim(BaseModel):
    """Single-use runtime claim shape; issuance itself belongs to a later unit."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: UUID
    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    binding: EffectBinding
    proposal_digest: Sha256Digest
    lease_fence: LeaseFence
    issued_at: UtcTimestamp
    expires_at: UtcTimestamp
    state: DispatchClaimState = DispatchClaimState.ISSUED

    @model_validator(mode="after")
    def claim_is_bounded(self) -> DispatchClaim:
        if self.state is not DispatchClaimState.ISSUED:
            raise ValueError("authorization mints only ISSUED claims")
        if self.expires_at <= self.issued_at:
            raise ValueError("claim expiry must follow its issuance time")
        if self.expires_at > self.lease_fence.expires_at:
            raise ValueError("claim expiry cannot outlive its lease fence")
        return self

    def digest(self) -> Sha256Digest:
        return effect_contract_digest(
            {
                "attempt_sequence": self.attempt_sequence,
                "binding": _binding_document(self.binding),
                "claim_id": str(self.claim_id),
                "effect_id": str(self.effect_id),
                "expires_at": _utc_text(self.expires_at),
                "invocation_id": str(self.invocation_id),
                "issued_at": _utc_text(self.issued_at),
                "lease_fence": _fence_document(self.lease_fence),
                "proposal_digest": self.proposal_digest,
                "state": self.state.value,
            }
        )


class ApprovalConsumption(BaseModel):
    """Approval reference presented to transaction A; only GRANTED may be consumed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: UUID
    version: int = Field(ge=0)
    expires_at: UtcTimestamp
    state: ApprovalState = ApprovalState.GRANTED

    @model_validator(mode="after")
    def approval_is_granted(self) -> ApprovalConsumption:
        if self.state is not ApprovalState.GRANTED:
            raise ValueError("only a GRANTED approval can authorize a dispatch")
        return self


class RetryAuthority(BaseModel):
    """Explicit bounded retry authority bound in the original authorization."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal_digest: Sha256Digest
    policy_version: PolicyVersion
    max_attempts: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    expires_at: UtcTimestamp

    def permits(
        self,
        *,
        attempt_sequence: int,
        at: datetime,
        effect_digest: str,
        policy_version: PolicyVersion,
    ) -> bool:
        """Return whether a retry attempt is covered by this unchanged authority."""
        return (
            self.proposal_digest == effect_digest
            and self.policy_version == policy_version
            and 2 <= attempt_sequence <= self.max_attempts
            and at < self.expires_at
        )


class OutboundIntent(BaseModel):
    """What transaction B persists before the external boundary is crossed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    claim_digest: Sha256Digest
    target: CanonicalResource
    operation: OperationName
    idempotency_reference: Sha256Digest | None = None
    created_at: UtcTimestamp

    def digest(self) -> Sha256Digest:
        return effect_contract_digest(
            {
                "attempt_sequence": self.attempt_sequence,
                "claim_digest": self.claim_digest,
                "created_at": _utc_text(self.created_at),
                "effect_id": str(self.effect_id),
                "idempotency_reference": self.idempotency_reference,
                "invocation_id": str(self.invocation_id),
                "operation": self.operation,
                "target": _resource_document(self.target),
            }
        )


class EffectEvidence(BaseModel):
    """Minimal provider or executor evidence; never raw provider payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: EvidenceKind
    evidence_digest: Sha256Digest
    observed_at: UtcTimestamp
    provider_reference: ProviderReference | None = None
    trusted_executor: StrictBool = False

    @model_validator(mode="after")
    def pre_dispatch_proof_is_trusted(self) -> EffectEvidence:
        if self.kind is EvidenceKind.PRE_DISPATCH_FAILED:
            if not self.trusted_executor:
                raise ValueError("pre-dispatch failure evidence requires a trusted executor proof")
            if self.provider_reference is not None:
                raise ValueError(
                    "pre-dispatch failure evidence cannot reference a provider message"
                )
        return self


class SettlementReceipt(BaseModel):
    """One receipt outcome with evidence that distinguishes acceptance from completion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    claim_digest: Sha256Digest
    outcome: ReceiptOutcome
    evidence: EffectEvidence
    uncertainty_reason: UncertaintyReason | None = None
    settled_at: UtcTimestamp

    @model_validator(mode="after")
    def outcome_matches_evidence(self) -> SettlementReceipt:
        if self.outcome is ReceiptOutcome.UNKNOWN:
            if self.uncertainty_reason is None:
                raise ValueError("unknown outcomes require an uncertainty reason")
            if self.evidence.kind is not EvidenceKind.DISPATCH_UNCERTAIN:
                raise ValueError("unknown outcomes require dispatch-uncertain evidence")
        elif self.uncertainty_reason is not None:
            raise ValueError("only unknown outcomes carry an uncertainty reason")
        if self.evidence.kind not in _OUTCOME_EVIDENCE[self.outcome]:
            raise ValueError("settlement evidence does not support the recorded outcome")
        return self

    @property
    def completion_confirmed(self) -> bool:
        """True only for provider-confirmed completion, never for bare acceptance."""
        return self.outcome is ReceiptOutcome.CONFIRMED

    @property
    def needs_reconciliation(self) -> bool:
        """True when the outcome can only be resolved from provider evidence or review."""
        return self.outcome is ReceiptOutcome.UNKNOWN

    @property
    def permits_automatic_retry(self) -> bool:
        """True only for a proven pre-dispatch failure, and still subject to retry authority."""
        return (
            self.outcome is ReceiptOutcome.FAILED
            and self.evidence.kind is EvidenceKind.PRE_DISPATCH_FAILED
        )

    def digest(self) -> Sha256Digest:
        return effect_contract_digest(
            {
                "attempt_sequence": self.attempt_sequence,
                "claim_digest": self.claim_digest,
                "effect_id": str(self.effect_id),
                "evidence": {
                    "evidence_digest": self.evidence.evidence_digest,
                    "kind": self.evidence.kind.value,
                    "observed_at": _utc_text(self.evidence.observed_at),
                    "provider_reference": self.evidence.provider_reference,
                    "trusted_executor": self.evidence.trusted_executor,
                },
                "invocation_id": str(self.invocation_id),
                "outcome": self.outcome.value,
                "settled_at": _utc_text(self.settled_at),
                "uncertainty_reason": (
                    None if self.uncertainty_reason is None else self.uncertainty_reason.value
                ),
            }
        )


def settlement_is_exact_replay(committed: SettlementReceipt, incoming: SettlementReceipt) -> bool:
    """Confirm a replayed settlement is byte-identical, or raise on divergence.

    Transaction C may be retried after a crash; replaying the committed receipt
    must never repeat the effect. A different settlement for the same attempt is
    a conflict, not an update.
    """
    identity = (committed.effect_id, committed.invocation_id, committed.attempt_sequence)
    if identity != (incoming.effect_id, incoming.invocation_id, incoming.attempt_sequence):
        raise EffectContractError("settlement receipts belong to different attempts")
    if committed.digest() != incoming.digest():
        raise SettlementConflict("a different settlement is already recorded for this attempt")
    return True


class BatchContinuation(BaseModel):
    """Cursor and remaining proposal positions after one settled batch."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: UUID
    response_digest: Sha256Digest
    proposal_digests: tuple[Sha256Digest, ...] = Field(max_length=MAX_EFFECT_DOCUMENT_ITEMS)
    next_position: int = Field(ge=0)
    pending_approval_id: UUID | None = None

    @model_validator(mode="after")
    def position_is_known(self) -> BatchContinuation:
        if self.next_position > len(self.proposal_digests):
            raise ValueError("batch position cannot exceed the recorded proposals")
        return self


class AuthorizeAttemptRequest(BaseModel):
    """Transaction A input: exact proposal, approval, fence and expected version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction: Literal[TransactionKind.AUTHORIZE_ATTEMPT] = TransactionKind.AUTHORIZE_ATTEMPT
    principal_id: UUID
    effect: LogicalEffect
    proposal: GrantProposal
    decision: ExactPolicyDecision
    approval: ApprovalConsumption
    lease_fence: LeaseFence
    expected_version: int = Field(ge=0)
    authorized_at: UtcTimestamp
    retry_authority: RetryAuthority | None = None

    @model_validator(mode="after")
    def authorization_binds_exact_identity(self) -> AuthorizeAttemptRequest:
        if self.principal_id != self.effect.binding.owner_id:
            raise ValueError("principal does not own the effect binding")
        if self.effect.state not in {EffectState.PROPOSED, EffectState.AUTHORIZED}:
            raise ValueError("authorization requires a PROPOSED or retryable AUTHORIZED effect")
        if self.effect.state is EffectState.AUTHORIZED and self.effect.current_attempt_sequence < 1:
            raise ValueError("a retryable effect must record its current attempt")
        bound_digest = proposal_digest(self.proposal, self.effect.binding.policy_version)
        if self.decision.policy_version != self.effect.binding.policy_version:
            raise ValueError("decision policy version does not match the effect binding")
        if self.decision.proposal_digest != bound_digest:
            raise ValueError("decision does not bind the supplied proposal")
        if self.effect.proposal_digest != bound_digest:
            raise ValueError("logical effect digest does not bind the supplied proposal")
        if self.decision.effect is PolicyEffect.DENY:
            raise ValueError("a denied decision cannot authorize a dispatch")
        if self.proposal.account != self.effect.binding.account:
            raise ValueError("proposal account does not match the effect binding")
        if self.proposal.effect_class is not self.effect.effect_class:
            raise ValueError("proposal effect class does not match the logical effect")
        if self.effect.target != self.proposal.resource:
            raise ValueError("logical effect target does not match the approved proposal resource")
        if self.effect.operation != canonical_operation(self.proposal):
            raise ValueError("logical effect operation does not match the approved proposal tool")
        if self.authorized_at >= self.lease_fence.expires_at:
            raise ValueError("lease fence is expired at authorization")
        if self.authorized_at >= self.approval.expires_at:
            raise ValueError("approval is expired at authorization")
        if self.effect.current_attempt_sequence == 0:
            if self.retry_authority is not None:
                raise ValueError("first attempts do not carry retry authority")
        else:
            authority = self.retry_authority
            if authority is None:
                raise ValueError("retries require explicit retry authority")
            if not authority.permits(
                attempt_sequence=self.effect.current_attempt_sequence + 1,
                at=self.authorized_at,
                effect_digest=bound_digest,
                policy_version=self.effect.binding.policy_version,
            ):
                raise ValueError("retry authority does not permit this attempt")
        return self

    def digest(self) -> Sha256Digest:
        bound_digest = proposal_digest(self.proposal, self.effect.binding.policy_version)
        retry = self.retry_authority
        retry_payload: dict[str, JsonValue] | None = None
        if retry is not None:
            retry_payload = {
                "expires_at": _utc_text(retry.expires_at),
                "max_attempts": retry.max_attempts,
                "policy_version": retry.policy_version,
                "proposal_digest": retry.proposal_digest,
            }
        return effect_contract_digest(
            {
                "approval_expires_at": _utc_text(self.approval.expires_at),
                "approval_id": str(self.approval.approval_id),
                "approval_version": self.approval.version,
                "authorized_at": _utc_text(self.authorized_at),
                "decision_conditions": [
                    condition for condition in sorted(self.decision.conditions)
                ],
                "decision_effect": self.decision.effect.value,
                "decision_reason": self.decision.reason.value,
                "decision_scopes": [scope for scope in sorted(self.decision.effective_scopes)],
                "effect_digest": self.effect.digest(),
                "expected_version": self.expected_version,
                "lease_fence": _fence_document(self.lease_fence),
                "principal_id": str(self.principal_id),
                "retry_authority": retry_payload,
                "proposal_digest": bound_digest,
                "transaction": self.transaction.value,
            }
        )


class AuthorizeAttemptReceipt(BaseModel):
    """Transaction A committed result: authorized effect, attempt and issued claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    committed_version: int = Field(ge=0)
    effect_state: EffectState
    attempt: EffectAttempt
    claim: DispatchClaim
    event_sequence: int = Field(ge=1)

    @model_validator(mode="after")
    def committed_records_agree(self) -> AuthorizeAttemptReceipt:
        if self.effect_state is not EffectState.AUTHORIZED:
            raise ValueError("authorization commits the AUTHORIZED effect state")
        if self.attempt.state is not AttemptState.CLAIMED:
            raise ValueError("authorization commits a CLAIMED attempt")
        if self.attempt.effect_id != self.claim.effect_id:
            raise ValueError("attempt and claim reference different effects")
        if self.attempt.invocation_id != self.claim.invocation_id:
            raise ValueError("attempt and claim reference different invocations")
        if self.attempt.sequence != self.claim.attempt_sequence:
            raise ValueError("attempt sequence does not match the issued claim")
        if self.attempt.claim_digest != self.claim.digest():
            raise ValueError("attempt claim digest does not match the issued claim")
        return self


class RedeemClaimRequest(BaseModel):
    """Transaction B input: one redemption of one claim under the current fence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction: Literal[TransactionKind.REDEEM_CLAIM] = TransactionKind.REDEEM_CLAIM
    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    claim: DispatchClaim
    lease_fence: LeaseFence
    expected_policy_version: PolicyVersion
    redeemed_at: UtcTimestamp

    @model_validator(mode="after")
    def redemption_binds_exact_claim(self) -> RedeemClaimRequest:
        if self.claim.effect_id != self.effect_id:
            raise ValueError("claim does not reference the requested effect")
        if self.claim.invocation_id != self.invocation_id:
            raise ValueError("claim does not reference the requested invocation")
        if self.claim.attempt_sequence != self.attempt_sequence:
            raise ValueError("claim does not reference the requested attempt sequence")
        if self.claim.state is not DispatchClaimState.ISSUED:
            raise ValueError("only an ISSUED claim can be redeemed")
        if self.lease_fence != self.claim.lease_fence:
            raise ValueError("lease fence does not match the claim binding")
        if self.expected_policy_version != self.claim.binding.policy_version:
            raise ValueError("policy version does not match the claim binding")
        if self.redeemed_at < self.claim.issued_at:
            raise ValueError("claim cannot be redeemed before issuance")
        if self.redeemed_at >= self.claim.expires_at:
            raise ValueError("claim has expired")
        return self

    def digest(self) -> Sha256Digest:
        return effect_contract_digest(
            {
                "claim_digest": self.claim.digest(),
                "effect_id": str(self.effect_id),
                "expected_policy_version": self.expected_policy_version,
                "invocation_id": str(self.invocation_id),
                "lease_fence": _fence_document(self.lease_fence),
                "redeemed_at": _utc_text(self.redeemed_at),
                "transaction": self.transaction.value,
            }
        )


class RedeemClaimReceipt(BaseModel):
    """Transaction B committed result: redeemed claim and durable outbound intent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    committed_version: int = Field(ge=0)
    effect_state: EffectState
    claim_digest: Sha256Digest
    claim_state: DispatchClaimState
    attempt_state: AttemptState
    outbound_intent: OutboundIntent

    @model_validator(mode="after")
    def redemption_records_agree(self) -> RedeemClaimReceipt:
        if self.effect_state is not EffectState.IN_PROGRESS:
            raise ValueError("redemption commits the IN_PROGRESS effect state")
        if self.claim_state is not DispatchClaimState.REDEEMED:
            raise ValueError("redemption commits the REDEEMED claim state")
        if self.attempt_state is not AttemptState.REDEEMED:
            raise ValueError("redemption commits the REDEEMED attempt state")
        if self.outbound_intent.claim_digest != self.claim_digest:
            raise ValueError("outbound intent does not reference the redeemed claim")
        return self


class SettleAttemptRequest(BaseModel):
    """Transaction C input: one receipt settlement for one known attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    transaction: Literal[TransactionKind.SETTLE_ATTEMPT] = TransactionKind.SETTLE_ATTEMPT
    binding: EffectBinding
    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int = Field(ge=1, le=MAX_EFFECT_ATTEMPTS)
    claim_digest: Sha256Digest
    expected_attempt_state: AttemptState
    receipt: SettlementReceipt
    expected_version: int = Field(ge=0)
    continuation: BatchContinuation | None = None

    @model_validator(mode="after")
    def settlement_binds_exact_attempt(self) -> SettleAttemptRequest:
        if self.receipt.effect_id != self.effect_id:
            raise ValueError("receipt does not reference the requested effect")
        if self.receipt.invocation_id != self.invocation_id:
            raise ValueError("receipt does not reference the requested invocation")
        if self.receipt.attempt_sequence != self.attempt_sequence:
            raise ValueError("receipt does not reference the requested attempt sequence")
        if self.receipt.claim_digest != self.claim_digest:
            raise ValueError("receipt claim digest does not match the settlement request")
        if self.expected_attempt_state not in _SETTLEABLE_ATTEMPT_STATES:
            raise ValueError("only a redeemed, outbound or unknown attempt can be settled")
        if self.continuation is not None and self.continuation.run_id != self.binding.run_id:
            raise ValueError("batch continuation belongs to a different run")
        return self

    def digest(self) -> Sha256Digest:
        continuation = self.continuation
        continuation_payload: dict[str, JsonValue] | None = None
        if continuation is not None:
            continuation_payload = {
                "run_id": str(continuation.run_id),
                "response_digest": continuation.response_digest,
                "proposal_digests": [digest for digest in continuation.proposal_digests],
                "next_position": continuation.next_position,
                "pending_approval_id": (
                    str(continuation.pending_approval_id)
                    if continuation.pending_approval_id is not None
                    else None
                ),
            }
        return effect_contract_digest(
            {
                "binding": _binding_document(self.binding),
                "claim_digest": self.claim_digest,
                "continuation": continuation_payload,
                "effect_id": str(self.effect_id),
                "expected_attempt_state": self.expected_attempt_state.value,
                "expected_version": self.expected_version,
                "invocation_id": str(self.invocation_id),
                "receipt_digest": self.receipt.digest(),
                "transaction": self.transaction.value,
            }
        )


class SettleAttemptReceipt(BaseModel):
    """Transaction C committed result: receipt, attempt settlement and cursor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    committed_version: int = Field(ge=0)
    receipt: SettlementReceipt
    attempt_state: Literal[AttemptState.RECEIPT_RECORDED] = AttemptState.RECEIPT_RECORDED
    event_sequence: int = Field(ge=1)
    cursor: int = Field(ge=0)

    @property
    def effect_state(self) -> EffectState:
        """Effect state implied by the recorded receipt outcome."""
        return _OUTCOME_EFFECT_STATE[self.receipt.outcome]


__all__ = [
    "EFFECT_CONTRACT_SCHEMA_VERSION",
    "MAX_EFFECT_ATTEMPTS",
    "MAX_EFFECT_DOCUMENT_BYTES",
    "MAX_EFFECT_DOCUMENT_DEPTH",
    "MAX_EFFECT_DOCUMENT_ITEMS",
    "ApprovalConsumption",
    "ApprovalState",
    "AttemptState",
    "AuthorizeAttemptReceipt",
    "AuthorizeAttemptRequest",
    "BatchContinuation",
    "DispatchClaim",
    "DispatchClaimState",
    "EffectAttempt",
    "EffectBinding",
    "EffectContractError",
    "EffectEvidence",
    "EffectState",
    "EvidenceKind",
    "LeaseFence",
    "LogicalEffect",
    "OutboundIntent",
    "ReceiptOutcome",
    "RedeemClaimReceipt",
    "RedeemClaimRequest",
    "RetryAuthority",
    "SettlementConflict",
    "SettlementReceipt",
    "SettleAttemptReceipt",
    "SettleAttemptRequest",
    "TransactionKind",
    "UncertaintyReason",
    "approval_transition_allowed",
    "attempt_transition_allowed",
    "claim_transition_allowed",
    "effect_contract_digest",
    "effect_transition_allowed",
    "require_approval_transition",
    "require_attempt_transition",
    "require_claim_transition",
    "require_effect_transition",
    "settlement_is_exact_replay",
]
