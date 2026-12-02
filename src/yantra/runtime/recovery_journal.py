"""Bind a verified effect-journal snapshot to pure recovery admission (§13.1-13.4).

:func:`propose_journal_recovery` is the narrow seam between the read-only
``read_effect_recovery_evidence`` snapshot and the existing pure
``yantra.runtime.recovery.propose_recovery`` admission contract. It accepts a
snapshot that the caller has already read through the authenticated storage
port, derives one :class:`~yantra.runtime.recovery.EffectAttemptEvidence` per
persisted attempt, and delegates every remaining decision (scope, checkpoint
binding, state, authority, budget, approvals and required evidence) to
``propose_recovery``.

The journal snapshot is the only source of attempt outcomes. The request model
has no field through which a caller could supply or reclassify an attempt, so a
provider acceptance can never be upgraded to completion and an unknown
outbound attempt can never be declared dispatched or not dispatched by a
caller. The complete mapping is:

======================  ===================================  =================
Journal class           Recovery disposition                 Admission
======================  ===================================  =================
``NO_EXTERNAL_REQUEST`` ``no_external_request``               resolved
``CONFIRMED``           ``confirmed``                        resolved
``PARTIAL``             ``partial``                          resolved
``FAILED``              ``failed``                           resolved
``CLAIM_UNRESOLVED``    ``unreconciled``                     refused
``ACCEPTED``            ``unreconciled``                     refused
``DISPATCH_UNSETTLED``  ``unknown``                          refused
``UNKNOWN``             ``unknown``                          refused
======================  ===================================  =================

Resolved attempt references are opaque SHA-256 references to the exact receipt
or pre-dispatch proof that the verified snapshot joined, never raw provider
payloads. A snapshot grant is evidence of what happened in the old run, not a
permit for the new one: approvals reach the proposal only through the caller's
explicitly supplied current decisions.

Nothing here writes, reconciles, retries, dispatches, samples a clock, opens a
connection or changes schema. A returned proposal is still only a linked plan:
the caller must obtain a fresh scoped lifecycle read, current authority and an
admission CAS before any new run is created.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.core.identity import Principal
from yantra.core.states import RunState
from yantra.runtime.recovery import (
    MAX_APPROVALS,
    MAX_EFFECT_ATTEMPTS,
    MAX_EVIDENCE_REFS,
    ApprovalEvidence,
    BudgetEnvelope,
    EffectAttemptEvidence,
    EffectDisposition,
    OpaqueReference,
    RecoveryAuthority,
    RecoveryError,
    RecoveryPolicyDriftError,
    RecoveryProposal,
    RecoveryRequest,
    RecoveryScopeDeniedError,
    RetainedCheckpoint,
    propose_recovery,
)
from yantra.storage.effect_contract import (
    MAX_EFFECT_ATTEMPTS as MAX_JOURNAL_ATTEMPTS,
)
from yantra.storage.effect_contract import (
    AttemptState,
    DispatchClaimState,
    EffectEvidence,
    EffectState,
    EvidenceKind,
    ReceiptOutcome,
)
from yantra.storage.effect_sql import (
    RECOVERY_EVIDENCE_MAX_APPROVALS,
    RECOVERY_EVIDENCE_MAX_EFFECTS,
    RecoveryAttemptEvidence,
    RecoveryAttemptEvidenceClass,
    RecoveryEffectEvidence,
    RecoveryJournalSnapshot,
)
from yantra.storage.transitions import TransitionCheckpoint


class RecoveryJournalEvidenceError(RecoveryError):
    """The verified snapshot is incomplete, over-bounded or self-contradictory."""

    code = "recovery_journal_evidence"


# Explicit, total mapping from every journal class to a recovery disposition.
# The module refuses to import if the journal enum ever grows without a
# conservative reconciliation decision.
_DISPOSITION_BY_CLASS: Final[Mapping[RecoveryAttemptEvidenceClass, EffectDisposition]] = {
    RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST: EffectDisposition.NO_EXTERNAL_REQUEST,
    RecoveryAttemptEvidenceClass.CONFIRMED: EffectDisposition.CONFIRMED,
    RecoveryAttemptEvidenceClass.PARTIAL: EffectDisposition.PARTIAL,
    RecoveryAttemptEvidenceClass.FAILED: EffectDisposition.FAILED,
    RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED: EffectDisposition.UNRECONCILED,
    RecoveryAttemptEvidenceClass.ACCEPTED: EffectDisposition.UNRECONCILED,
    RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED: EffectDisposition.UNKNOWN,
    RecoveryAttemptEvidenceClass.UNKNOWN: EffectDisposition.UNKNOWN,
}
if frozenset(_DISPOSITION_BY_CLASS) != frozenset(RecoveryAttemptEvidenceClass):
    raise RuntimeError("every journal recovery class needs an explicit disposition")

_OUTCOME_CLASS_BY_OUTCOME: Final[Mapping[ReceiptOutcome, RecoveryAttemptEvidenceClass]] = {
    ReceiptOutcome.ACCEPTED: RecoveryAttemptEvidenceClass.ACCEPTED,
    ReceiptOutcome.CONFIRMED: RecoveryAttemptEvidenceClass.CONFIRMED,
    ReceiptOutcome.PARTIAL: RecoveryAttemptEvidenceClass.PARTIAL,
    ReceiptOutcome.FAILED: RecoveryAttemptEvidenceClass.FAILED,
    ReceiptOutcome.UNKNOWN: RecoveryAttemptEvidenceClass.UNKNOWN,
}
if frozenset(_OUTCOME_CLASS_BY_OUTCOME) != frozenset(ReceiptOutcome):
    raise RuntimeError("every receipt outcome needs an explicit recovery class")

_UNDISPATCHED_EFFECT_STATES: Final[frozenset[EffectState]] = frozenset(
    {EffectState.PROPOSED, EffectState.DENIED, EffectState.CANCELLED}
)
_RECEIPT_CLASSES: Final[frozenset[RecoveryAttemptEvidenceClass]] = frozenset(
    {
        RecoveryAttemptEvidenceClass.CONFIRMED,
        RecoveryAttemptEvidenceClass.PARTIAL,
        RecoveryAttemptEvidenceClass.FAILED,
    }
)


class JournalRecoveryRequest(BaseModel):
    """Inputs to one pure journal-backed recovery admission decision.

    ``snapshot`` is the complete, bounded snapshot returned by
    ``read_effect_recovery_evidence`` for the authenticated principal and the
    exact run. ``approvals`` and ``retained_evidence`` remain explicit current
    inputs: snapshot grants never become permits and no amount of snapshot
    metadata can stand in for a current approval decision.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    principal: Principal
    checkpoint: TransitionCheckpoint
    retained: RetainedCheckpoint
    authority: RecoveryAuthority
    original_state: RunState
    snapshot: RecoveryJournalSnapshot
    approvals: tuple[ApprovalEvidence, ...] = Field(default=(), max_length=MAX_APPROVALS)
    retained_evidence: tuple[OpaqueReference, ...] = Field(default=(), max_length=MAX_EVIDENCE_REFS)
    new_run_id: UUID
    allocation: BudgetEnvelope
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("now")
    @classmethod
    def now_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        return value

    @model_validator(mode="after")
    def coherent(self) -> JournalRecoveryRequest:
        if self.new_run_id in {self.retained.run_id, self.checkpoint.run_id}:
            raise ValueError("a recovery run identifier must be new, never the original run")
        approval_ids = [item.approval_id for item in self.approvals]
        if len(set(approval_ids)) != len(approval_ids):
            raise ValueError("current approval decisions must be unique")
        if len(set(self.retained_evidence)) != len(self.retained_evidence):
            raise ValueError("retained evidence references must be unique")
        return self


def propose_journal_recovery(request: JournalRecoveryRequest) -> RecoveryProposal:
    """Return a linked recovery proposal built from a verified journal snapshot.

    The snapshot is checked against the retained checkpoint scope and trusted
    authority epoch first, then every effect and attempt is re-shaped into the
    conservative recovery contract. Unresolved attempts raise
    :class:`~yantra.runtime.recovery.RecoveryUnresolvedEffectError`; a missing
    required reference or pending approval raises
    :class:`~yantra.runtime.recovery.RecoveryUserInputRequired`.
    """
    _require_snapshot_scope(request)
    _require_snapshot_authority(request)
    _require_snapshot_bounds(request.snapshot)
    effects, derived_evidence = _snapshot_effect_evidence(request.snapshot)
    evidence = _merge_evidence(request.retained_evidence, derived_evidence)
    return propose_recovery(
        RecoveryRequest(
            principal=request.principal,
            checkpoint=request.checkpoint,
            retained=request.retained,
            authority=request.authority,
            original_state=request.original_state,
            approvals=request.approvals,
            effects=effects,
            retained_evidence=evidence,
            new_run_id=request.new_run_id,
            allocation=request.allocation,
            now=request.now,
        )
    )


def _require_snapshot_scope(request: JournalRecoveryRequest) -> None:
    snapshot = request.snapshot
    retained = request.retained
    checkpoint = request.checkpoint
    scope = snapshot.scope
    if (scope.owner_id, scope.tenant_id) != (retained.owner_id, retained.tenant_id):
        raise RecoveryScopeDeniedError("the journal snapshot belongs to another owner or tenant")
    if scope.run_id != retained.run_id or checkpoint.run_id != retained.run_id:
        raise RecoveryScopeDeniedError("the journal snapshot belongs to a different run")
    if checkpoint.checkpoint_id != retained.checkpoint_id:
        raise RecoveryScopeDeniedError("checkpoint identifier does not match the retained one")


def _require_snapshot_authority(request: JournalRecoveryRequest) -> None:
    """Require persisted dispatch evidence to name this checkpoint's authority.

    Effects and the lease describe what the old run actually committed, so their
    authority epoch must equal the retained epoch: a snapshot from an
    invalidated authority is refused rather than salvaged. Approval grants are
    only checked for run/task scope. Their epoch may legitimately be historical,
    and they are never used as a permit for the new run.
    """
    retained = request.retained
    for effect in request.snapshot.effects:
        binding = effect.binding
        if (
            binding.owner_id,
            binding.tenant_id,
            binding.run_id,
            binding.task_id,
        ) != (retained.owner_id, retained.tenant_id, retained.run_id, retained.task_id):
            raise RecoveryScopeDeniedError(
                "a persisted effect binding is outside the checkpoint scope"
            )
        if binding.authority_epoch != retained.authority_epoch:
            raise RecoveryPolicyDriftError(
                "a persisted effect was authorized under a different authority epoch"
            )
    lease = request.snapshot.lease
    if lease is not None:
        if lease.tenant_id != retained.tenant_id:
            raise RecoveryScopeDeniedError("the persisted lease belongs to another tenant")
        if lease.authority_epoch != retained.authority_epoch:
            raise RecoveryPolicyDriftError(
                "the persisted lease was issued under a different authority epoch"
            )
    for grant in request.snapshot.grants:
        if (grant.run_id, grant.task_id) != (retained.run_id, retained.task_id):
            raise RecoveryScopeDeniedError(
                "a persisted approval grant is outside the checkpoint scope"
            )


def _require_snapshot_bounds(snapshot: RecoveryJournalSnapshot) -> None:
    if len(snapshot.effects) > RECOVERY_EVIDENCE_MAX_EFFECTS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded effect limit")
    if len(snapshot.grants) > RECOVERY_EVIDENCE_MAX_APPROVALS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded approval limit")
    effect_ids = [effect.effect_id for effect in snapshot.effects]
    if len(set(effect_ids)) != len(effect_ids):
        raise RecoveryJournalEvidenceError("the snapshot repeats an effect identifier")
    grant_ids = [grant.approval_id for grant in snapshot.grants]
    if len(set(grant_ids)) != len(grant_ids):
        raise RecoveryJournalEvidenceError("the snapshot repeats an approval identifier")
    if sum(len(effect.attempts) for effect in snapshot.effects) > MAX_EFFECT_ATTEMPTS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded attempt limit")


def _snapshot_effect_evidence(
    snapshot: RecoveryJournalSnapshot,
) -> tuple[tuple[EffectAttemptEvidence, ...], tuple[OpaqueReference, ...]]:
    """Derive recovery evidence strictly from the persisted attempts."""
    evidence: list[EffectAttemptEvidence] = []
    references: list[OpaqueReference] = []
    seen_invocations: set[UUID] = set()
    for effect in snapshot.effects:
        _require_effect_series(effect)
        for attempt in effect.attempts:
            if attempt.invocation_id in seen_invocations:
                raise RecoveryJournalEvidenceError(
                    "the snapshot repeats an attempt invocation identifier"
                )
            seen_invocations.add(attempt.invocation_id)
            _require_attempt_links(effect, attempt)
            derived = _derive_attempt(attempt)
            if attempt.classification is not derived[0] or attempt.claim_state is not derived[1]:
                raise RecoveryJournalEvidenceError(
                    "a persisted attempt contradicts its recorded evidence class"
                )
            disposition = _DISPOSITION_BY_CLASS[attempt.classification]
            reference = _attempt_evidence_ref(attempt)
            evidence.append(
                EffectAttemptEvidence(
                    attempt_id=attempt.invocation_id,
                    owner_id=effect.binding.owner_id,
                    tenant_id=effect.binding.tenant_id,
                    run_id=effect.binding.run_id,
                    effect_id=effect.effect_id,
                    disposition=disposition,
                    evidence_ref=reference,
                )
            )
            if reference is not None:
                references.append(reference)
    return tuple(evidence), tuple(references)


def _require_effect_series(effect: RecoveryEffectEvidence) -> None:
    """Require a complete, bounded attempt series for one effect."""
    count = effect.current_attempt_sequence
    if count == 0:
        if effect.attempts:
            raise RecoveryJournalEvidenceError("an effect records attempts without a current one")
        if effect.effect_state not in _UNDISPATCHED_EFFECT_STATES:
            raise RecoveryJournalEvidenceError("an effect state contradicts its missing attempt")
        return
    if count > MAX_JOURNAL_ATTEMPTS:
        raise RecoveryJournalEvidenceError("an effect attempt sequence exceeds the journal bound")
    if len(effect.attempts) != count:
        raise RecoveryJournalEvidenceError("an effect attempt series is incomplete")
    sequences = tuple(attempt.attempt_sequence for attempt in effect.attempts)
    if sequences != tuple(range(1, count + 1)):
        raise RecoveryJournalEvidenceError("an effect attempt series is not contiguous")
    if any(attempt.effect_id != effect.effect_id for attempt in effect.attempts):
        raise RecoveryJournalEvidenceError("an attempt names a different effect")
    if any(attempt.proposal_digest != effect.proposal_digest for attempt in effect.attempts):
        raise RecoveryJournalEvidenceError("an attempt proposal does not match its effect")


def _require_attempt_links(
    effect: RecoveryEffectEvidence, attempt: RecoveryAttemptEvidence
) -> None:
    """Require every joined intent and receipt to name this exact attempt."""
    intent = attempt.outbound_intent
    if intent is not None and (
        intent.effect_id != effect.effect_id
        or intent.invocation_id != attempt.invocation_id
        or intent.attempt_sequence != attempt.attempt_sequence
        or intent.claim_digest != attempt.claim_digest
    ):
        raise RecoveryJournalEvidenceError("a persisted outbound intent does not match its claim")
    receipt = attempt.settlement
    if receipt is not None and (
        receipt.effect_id != effect.effect_id
        or receipt.invocation_id != attempt.invocation_id
        or receipt.attempt_sequence != attempt.attempt_sequence
        or receipt.claim_digest != attempt.claim_digest
    ):
        raise RecoveryJournalEvidenceError("a persisted receipt does not match its claim")


def _derive_attempt(
    attempt: RecoveryAttemptEvidence,
) -> tuple[RecoveryAttemptEvidenceClass, DispatchClaimState]:
    """Re-derive the conservative class and claim state from recorded evidence.

    This mirrors the journal's own classification so a hand-built or corrupted
    snapshot cannot claim a resolution the committed rows do not support.
    """
    state = attempt.attempt_state
    intent = attempt.outbound_intent
    receipt = attempt.settlement
    proof = attempt.predispatch_evidence
    if state is AttemptState.PRE_DISPATCH_FAILED:
        if proof is None or intent is not None or receipt is not None:
            raise RecoveryJournalEvidenceError(
                "a pre-dispatch attempt carries contradictory dispatch evidence"
            )
        _require_predispatch_proof(proof)
        return RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST, DispatchClaimState.REVOKED
    if state is AttemptState.CLAIMED:
        if proof is not None or intent is not None or receipt is not None:
            raise RecoveryJournalEvidenceError("a claimed attempt carries later dispatch evidence")
        return RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED, DispatchClaimState.ISSUED
    if state is AttemptState.RECORDED:
        if proof is not None or intent is not None or receipt is not None:
            raise RecoveryJournalEvidenceError("a recorded attempt carries claim evidence")
        return RecoveryAttemptEvidenceClass.UNKNOWN, DispatchClaimState.ISSUED
    if state is AttemptState.RECEIPT_RECORDED:
        if intent is None or receipt is None or proof is not None:
            raise RecoveryJournalEvidenceError(
                "a receipt-recorded attempt lacks its committed evidence"
            )
        return _OUTCOME_CLASS_BY_OUTCOME[receipt.outcome], DispatchClaimState.REDEEMED
    if state is AttemptState.UNKNOWN:
        if intent is None or receipt is not None or proof is not None:
            raise RecoveryJournalEvidenceError("an unknown attempt lacks its outbound intent")
        return RecoveryAttemptEvidenceClass.UNKNOWN, DispatchClaimState.REDEEMED
    if intent is None or receipt is not None or proof is not None:
        raise RecoveryJournalEvidenceError("a redeemed attempt lacks its outbound intent")
    return RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED, DispatchClaimState.REDEEMED


def _require_predispatch_proof(proof: EffectEvidence) -> None:
    if proof.kind is not EvidenceKind.PRE_DISPATCH_FAILED or not proof.trusted_executor:
        raise RecoveryJournalEvidenceError(
            "a proven non-dispatch requires trusted pre-dispatch evidence"
        )


def _attempt_evidence_ref(attempt: RecoveryAttemptEvidence) -> OpaqueReference | None:
    """Return the digest-only reference for one resolved attempt, if any."""
    classification = attempt.classification
    if classification is RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST:
        proof = attempt.predispatch_evidence
        if proof is None:  # pragma: no cover - guarded by evidence derivation
            raise RecoveryJournalEvidenceError("a resolved attempt has no pre-dispatch proof")
        return f"effect-predispatch:sha256:{proof.evidence_digest}"
    if classification in _RECEIPT_CLASSES:
        receipt = attempt.settlement
        if receipt is None:  # pragma: no cover - guarded by evidence derivation
            raise RecoveryJournalEvidenceError("a resolved attempt has no committed receipt")
        return f"effect-receipt:sha256:{receipt.digest()}"
    return None


def _merge_evidence(
    explicit: tuple[OpaqueReference, ...], derived: tuple[OpaqueReference, ...]
) -> tuple[OpaqueReference, ...]:
    """Union current retained references with verified snapshot references."""
    merged: list[OpaqueReference] = []
    seen: set[str] = set()
    for reference in (*explicit, *derived):
        if reference not in seen:
            merged.append(reference)
            seen.add(reference)
    if len(merged) > MAX_EVIDENCE_REFS:
        raise RecoveryJournalEvidenceError(
            "the snapshot and retained evidence exceed the bounded reference limit"
        )
    return tuple(merged)


__all__ = [
    "JournalRecoveryRequest",
    "RecoveryJournalEvidenceError",
    "propose_journal_recovery",
]
