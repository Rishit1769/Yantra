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
``ACCEPTED``            ``accepted``                         refused
``DISPATCH_UNSETTLED``  ``unknown``                          refused
``UNKNOWN``             ``unknown``                          refused
======================  ===================================  =================

The one exception is explicit reconciliation. An ``ACCEPTED`` receipt, an
outbound-unsettled attempt or an ``UNKNOWN`` attempt may be settled by an
:class:`~yantra.runtime.recovery.EffectReconciliation` that names the exact
persisted attempt identity. That model is evidence only and grants nothing by
itself: the caller must also pass a separate host-owned verifier that attests
the exact canonical reconciliation digests, the exact journal snapshot digest,
the owner/tenant/run/task scope and the current authority epoch. Reconciliation
can only yield ``confirmed``, ``partial`` or ``failed``; it can never claim
proven non-dispatch, can never target a settled attempt, and can never be
supplied for an attempt the snapshot does not hold.

Resolved attempt references are opaque SHA-256 references to the exact receipt
or pre-dispatch proof that the verified snapshot joined, never raw provider
payloads. A snapshot grant is evidence of what happened in the old run, not a
permit for the new one: approvals reach the proposal only through the caller's
explicitly supplied current decisions.

Nothing here writes, retries, dispatches, samples a clock, opens a connection
or changes schema. Supplied :class:`EffectReconciliation` evidence is inert
until the separate host verifier attests it, and is only applied to the
snapshot's conservative classification afterwards; obtaining it from a provider
or a human reviewer is the host's obligation. A returned proposal is still only
a linked plan: the caller must obtain a fresh scoped lifecycle read, current
authority and an admission CAS before any new run is created.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Protocol, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from yantra.core.identity import Principal
from yantra.core.serialization import canonical_json_digest
from yantra.core.states import RunState
from yantra.runtime.recovery import (
    MAX_APPROVALS,
    MAX_EFFECT_ATTEMPTS,
    MAX_EVIDENCE_REFS,
    ApprovalEvidence,
    BudgetEnvelope,
    EffectAttemptEvidence,
    EffectDisposition,
    EffectReconciliation,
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
    RecoveryGrantEvidence,
    RecoveryJournalSnapshot,
    RecoveryLeaseEvidence,
)
from yantra.storage.transitions import TransitionCheckpoint


class RecoveryJournalEvidenceError(RecoveryError):
    """The verified snapshot is incomplete, over-bounded or self-contradictory."""

    code = "recovery_journal_evidence"


class RecoveryReconciliationError(RecoveryError):
    """Explicit reconciliation evidence is absent, stale or does not fit the journal.

    Raised when reconciliation names an attempt the snapshot does not hold,
    targets an attempt that is already settled or never dispatched, does not
    match the persisted attempt identity, predates the attempt, lies in the
    future or has expired. It never means a provider call was made here.
    """

    code = "recovery_reconciliation_invalid"


class RecoveryAttestationError(RecoveryError):
    """A host-owned attestation is absent, negative or attests different evidence.

    Reconciliation evidence models are caller-constructible, so a well-formed
    digest or source enum proves nothing. The seam refuses to apply any
    reconciliation unless a separate host verifier echoes the exact snapshot
    digest, owner/tenant/run/task scope, authority epoch and reconciliation
    digests being admitted.
    """

    code = "recovery_attestation_invalid"


# Versioned payload contract covered by the journal-snapshot digest a host
# verifier must echo. It covers every persisted scope, effect, attempt, grant
# and lease fact the snapshot carries, so a verifier verdict for one snapshot
# cannot be replayed for another.
RECOVERY_JOURNAL_SNAPSHOT_SCHEMA_VERSION: Final = "yantra.recovery-journal-snapshot.v1"


@dataclass(frozen=True, slots=True)
class RecoveryReconciliationScope:
    """Exact owner/tenant/run/task scope a reconciliation attestation covers."""

    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    task_id: UUID


@dataclass(frozen=True, slots=True)
class RecoveryReconciliationAttestation:
    """A host verdict over one exact snapshot and reconciliation set.

    Every field echoes what the host actually verified. The seam refuses unless
    all of them match the snapshot, scope, epoch and digests being admitted, so
    a caller cannot satisfy it with a bare boolean or a digest-shaped string.
    """

    snapshot_digest: str
    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    task_id: UUID
    authority_epoch: int
    reconciliation_digests: tuple[str, ...]


class RecoveryReconciliationAuthority(Protocol):
    """Host-owned verifier over the exact snapshot and reconciliation evidence.

    Implementations are supplied through the ``reconciliation_authority``
    keyword of :func:`propose_journal_recovery`, never through the request
    model, so a deserializable request cannot carry one. ``attest`` must be
    local and bounded: it receives the snapshot being admitted plus the exact
    reconciliation models and their canonical digests, and returns an
    attestation only when this host actually verified that evidence for the
    named scope at the current authority epoch. An absent authority, a ``None``
    verdict, an exception or a verdict for other evidence is a refusal.
    """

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
        """Return the host attestation, or ``None`` when this host cannot vouch."""
        ...


# Explicit, total mapping from every journal class to a recovery disposition.
# The module refuses to import if the journal enum ever grows without a
# conservative reconciliation decision.
_DISPOSITION_BY_CLASS: Final[Mapping[RecoveryAttemptEvidenceClass, EffectDisposition]] = {
    RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST: EffectDisposition.NO_EXTERNAL_REQUEST,
    RecoveryAttemptEvidenceClass.CONFIRMED: EffectDisposition.CONFIRMED,
    RecoveryAttemptEvidenceClass.PARTIAL: EffectDisposition.PARTIAL,
    RecoveryAttemptEvidenceClass.FAILED: EffectDisposition.FAILED,
    RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED: EffectDisposition.UNRECONCILED,
    RecoveryAttemptEvidenceClass.ACCEPTED: EffectDisposition.ACCEPTED,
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
    metadata can stand in for a current approval decision. ``reconciliations``
    are exact settlements for attempts the snapshot cannot resolve on its own;
    they can only settle an attempt into confirmed, partial or failed, can never
    create a retry right, and are applied only when a separate host-owned
    verifier attests them. The request model has no field for that verifier, so
    a deserializable instance can never grant reconciliation authority.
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
    reconciliations: tuple[EffectReconciliation, ...] = Field(
        default=(), max_length=MAX_EFFECT_ATTEMPTS
    )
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
        reconciled = [item.attempt_id for item in self.reconciliations]
        if len(set(reconciled)) != len(reconciled):
            raise ValueError("reconciliation evidence must name each attempt at most once")
        return self


def propose_journal_recovery(
    request: JournalRecoveryRequest,
    *,
    reconciliation_authority: RecoveryReconciliationAuthority | None = None,
) -> RecoveryProposal:
    """Return a linked recovery proposal built from a verified journal snapshot.

    The snapshot is checked against the retained checkpoint scope and trusted
    authority epoch first, then any reconciliation evidence must be attested by
    the separate host verifier, then every effect and attempt is re-shaped into
    the conservative recovery contract. A request with no reconciliation
    evidence needs no verifier, so ordinary callers are unaffected; a request
    that carries reconstructions without one is refused. Unresolved attempts
    raise :class:`~yantra.runtime.recovery.RecoveryUnresolvedEffectError`; a
    missing required reference or pending approval raises
    :class:`~yantra.runtime.recovery.RecoveryUserInputRequired`.
    """
    _require_snapshot_scope(request)
    _require_snapshot_authority(request)
    _require_snapshot_bounds(request)
    _require_reconciliation_authority(request, reconciliation_authority)
    effects, derived_evidence = _snapshot_effect_evidence(
        request.snapshot, request.reconciliations, request.now
    )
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


def _require_snapshot_bounds(request: JournalRecoveryRequest) -> None:
    snapshot = request.snapshot
    if len(snapshot.effects) > RECOVERY_EVIDENCE_MAX_EFFECTS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded effect limit")
    if len(snapshot.grants) > RECOVERY_EVIDENCE_MAX_APPROVALS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded approval limit")
    if len(request.reconciliations) > MAX_EFFECT_ATTEMPTS:
        raise RecoveryReconciliationError("reconciliation evidence exceeds the bounded limit")
    effect_ids = [effect.effect_id for effect in snapshot.effects]
    if len(set(effect_ids)) != len(effect_ids):
        raise RecoveryJournalEvidenceError("the snapshot repeats an effect identifier")
    grant_ids = [grant.approval_id for grant in snapshot.grants]
    if len(set(grant_ids)) != len(grant_ids):
        raise RecoveryJournalEvidenceError("the snapshot repeats an approval identifier")
    if sum(len(effect.attempts) for effect in snapshot.effects) > MAX_EFFECT_ATTEMPTS:
        raise RecoveryJournalEvidenceError("the snapshot exceeds the bounded attempt limit")


def _require_reconciliation_authority(
    request: JournalRecoveryRequest,
    authority: RecoveryReconciliationAuthority | None,
) -> None:
    """Require a host verdict over the exact snapshot and reconciliation evidence.

    With no reconciliation evidence there is nothing to attest, so ordinary
    callers are unaffected. Otherwise an absent authority, a negative verdict,
    an exception or any mismatch in snapshot digest, scope, authority epoch or
    reconciliation digests is a refusal. The evidence models are
    caller-constructible, so their own fields never stand in for this verdict.
    """
    if not request.reconciliations:
        return
    if authority is None:
        raise RecoveryAttestationError(
            "reconciliation evidence requires a host-owned attestation authority"
        )
    retained = request.retained
    scope = RecoveryReconciliationScope(
        owner_id=retained.owner_id,
        tenant_id=retained.tenant_id,
        run_id=retained.run_id,
        task_id=retained.task_id,
    )
    snapshot_digest = recovery_journal_snapshot_digest(request.snapshot)
    digests = tuple(item.digest for item in request.reconciliations)
    epoch = request.authority.authority_epoch
    try:
        attestation = authority.attest(
            snapshot=request.snapshot,
            snapshot_digest=snapshot_digest,
            scope=scope,
            reconciliations=request.reconciliations,
            reconciliation_digests=digests,
            authority_epoch=epoch,
        )
    except Exception as exc:
        raise RecoveryAttestationError(
            "host reconciliation authority could not attest the evidence"
        ) from exc
    if attestation is None:
        raise RecoveryAttestationError("host reconciliation authority did not attest the evidence")
    if (
        attestation.snapshot_digest != snapshot_digest
        or attestation.owner_id != scope.owner_id
        or attestation.tenant_id != scope.tenant_id
        or attestation.run_id != scope.run_id
        or attestation.task_id != scope.task_id
        or attestation.authority_epoch != epoch
        or attestation.reconciliation_digests != digests
    ):
        raise RecoveryAttestationError(
            "host reconciliation authority attested a different snapshot, scope, "
            "epoch or reconciliation set"
        )


def recovery_journal_snapshot_digest(snapshot: RecoveryJournalSnapshot) -> str:
    """Return the canonical digest a host attestation must echo for this snapshot.

    It covers every persisted scope, effect, attempt, grant and lease fact the
    snapshot carries, so changing any field yields a digest no host attested.
    """
    return canonical_json_digest(
        _snapshot_document(snapshot), schema_version=RECOVERY_JOURNAL_SNAPSHOT_SCHEMA_VERSION
    )


def _snapshot_document(snapshot: RecoveryJournalSnapshot) -> dict[str, JsonValue]:
    return {
        "scope": {
            "owner_id": str(snapshot.scope.owner_id),
            "tenant_id": str(snapshot.scope.tenant_id),
            "run_id": str(snapshot.scope.run_id),
        },
        "effects": [_effect_document(effect) for effect in snapshot.effects],
        "grants": [_grant_document(grant) for grant in snapshot.grants],
        "lease": None if snapshot.lease is None else _lease_document(snapshot.lease),
    }


def _effect_document(effect: RecoveryEffectEvidence) -> JsonValue:
    return {
        "effect_id": str(effect.effect_id),
        "binding": _model_document(effect.binding),
        "effect_state": effect.effect_state.value,
        "version": effect.version,
        "proposal_digest": effect.proposal_digest,
        "effect_digest": effect.effect_digest,
        "current_attempt_sequence": effect.current_attempt_sequence,
        "attempts": [_attempt_document(attempt) for attempt in effect.attempts],
    }


def _attempt_document(attempt: RecoveryAttemptEvidence) -> JsonValue:
    return {
        "effect_id": str(attempt.effect_id),
        "attempt_sequence": attempt.attempt_sequence,
        "invocation_id": str(attempt.invocation_id),
        "attempt_state": attempt.attempt_state.value,
        "claim_state": attempt.claim_state.value,
        "claim_digest": attempt.claim_digest,
        "proposal_digest": attempt.proposal_digest,
        "approval_id": str(attempt.approval_id),
        "approval_version": attempt.approval_version,
        "issued_at": _timestamp(attempt.issued_at),
        "expires_at": _timestamp(attempt.expires_at),
        "lease_fence": _model_document(attempt.lease_fence),
        "classification": attempt.classification.value,
        "outbound_intent": _optional_model_document(attempt.outbound_intent),
        "predispatch_evidence": _optional_model_document(attempt.predispatch_evidence),
        "settlement": _optional_model_document(attempt.settlement),
    }


def _grant_document(grant: RecoveryGrantEvidence) -> JsonValue:
    return {
        "approval_id": str(grant.approval_id),
        "state": grant.state.value,
        "version": grant.version,
        "run_id": str(grant.run_id),
        "task_id": str(grant.task_id),
        "proposal_digest": grant.proposal_digest,
        "policy_version": grant.policy_version,
        "authority_epoch": grant.authority_epoch,
        "effect_id": None if grant.effect_id is None else str(grant.effect_id),
        "invocation_id": None if grant.invocation_id is None else str(grant.invocation_id),
        "expires_at": _timestamp(grant.expires_at),
        "consumed_at": None if grant.consumed_at is None else _timestamp(grant.consumed_at),
        "argument_sha256": grant.argument_sha256,
        "authorization_sha256": grant.authorization_sha256,
        "preview_digest": grant.preview_digest,
        "provisioned_at": (
            None if grant.provisioned_at is None else _timestamp(grant.provisioned_at)
        ),
    }


def _lease_document(lease: RecoveryLeaseEvidence) -> JsonValue:
    return {
        "tenant_id": str(lease.tenant_id),
        "holder_id": str(lease.holder_id),
        "fence": lease.fence,
        "expires_at": _timestamp(lease.expires_at),
        "policy_version": lease.policy_version,
        "authority_epoch": lease.authority_epoch,
    }


def _model_document(model: BaseModel) -> JsonValue:
    return cast("JsonValue", model.model_dump(mode="json"))


def _optional_model_document(model: BaseModel | None) -> JsonValue:
    return None if model is None else _model_document(model)


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _snapshot_effect_evidence(
    snapshot: RecoveryJournalSnapshot,
    reconciliations: tuple[EffectReconciliation, ...],
    now: datetime,
) -> tuple[tuple[EffectAttemptEvidence, ...], tuple[OpaqueReference, ...]]:
    """Derive recovery evidence strictly from the persisted attempts.

    Each attempt is first validated and indexed by its exact invocation
    identity. Explicit reconciliation evidence may then replace the unverified
    disposition of an attempt the journal already classifies as requiring
    reconciliation; every other attempt keeps its journal-derived disposition.
    """
    facts: dict[UUID, tuple[RecoveryEffectEvidence, RecoveryAttemptEvidence]] = {}
    for effect in snapshot.effects:
        _require_effect_series(effect)
        for attempt in effect.attempts:
            if attempt.invocation_id in facts:
                raise RecoveryJournalEvidenceError(
                    "the snapshot repeats an attempt invocation identifier"
                )
            _require_attempt_links(effect, attempt)
            derived = _derive_attempt(attempt)
            if attempt.classification is not derived[0] or attempt.claim_state is not derived[1]:
                raise RecoveryJournalEvidenceError(
                    "a persisted attempt contradicts its recorded evidence class"
                )
            facts[attempt.invocation_id] = (effect, attempt)

    reconciled = {item.attempt_id: item for item in reconciliations}
    for attempt_id in reconciled:
        if attempt_id not in facts:
            raise RecoveryReconciliationError(
                "reconciliation evidence names an attempt the snapshot does not hold"
            )

    evidence: list[EffectAttemptEvidence] = []
    references: list[OpaqueReference] = []
    for invocation_id, (effect, attempt) in facts.items():
        reconciliation = reconciled.get(invocation_id)
        if reconciliation is None:
            disposition = _DISPOSITION_BY_CLASS[attempt.classification]
            reference = _attempt_evidence_ref(attempt)
        else:
            _require_reconciliation(effect, attempt, reconciliation, now)
            disposition = reconciliation.disposition
            reference = _reconciliation_ref(reconciliation)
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


def _require_reconciliation(
    effect: RecoveryEffectEvidence,
    attempt: RecoveryAttemptEvidence,
    reconciliation: EffectReconciliation,
    now: datetime,
) -> None:
    """Require one reconciliation to name exactly this persisted attempt."""
    binding = effect.binding
    if (
        reconciliation.owner_id,
        reconciliation.tenant_id,
        reconciliation.run_id,
        reconciliation.task_id,
        reconciliation.effect_id,
    ) != (
        binding.owner_id,
        binding.tenant_id,
        binding.run_id,
        binding.task_id,
        effect.effect_id,
    ):
        raise RecoveryScopeDeniedError(
            "reconciliation evidence names another owner, tenant, run, task or effect"
        )
    if (
        reconciliation.attempt_sequence != attempt.attempt_sequence
        or reconciliation.claim_digest != attempt.claim_digest
    ):
        raise RecoveryReconciliationError(
            "reconciliation evidence does not match the persisted attempt identity"
        )
    if not attempt.classification.requires_reconciliation:
        raise RecoveryReconciliationError(
            "reconciliation evidence targets an attempt that is already settled or never "
            "persisted an outbound intent"
        )
    if reconciliation.observed_at < attempt.issued_at:
        raise RecoveryReconciliationError(
            "reconciliation evidence predates the attempt it claims to settle"
        )
    if reconciliation.observed_at > now:
        raise RecoveryReconciliationError("reconciliation evidence is observed after the clock")
    if reconciliation.expires_at <= now:
        raise RecoveryReconciliationError("reconciliation evidence has expired")


def _reconciliation_ref(reconciliation: EffectReconciliation) -> OpaqueReference:
    """Return the digest-only reference naming this exact reconciliation."""
    return f"effect-reconciliation:sha256:{reconciliation.digest}"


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
    "RECOVERY_JOURNAL_SNAPSHOT_SCHEMA_VERSION",
    "JournalRecoveryRequest",
    "RecoveryAttestationError",
    "RecoveryJournalEvidenceError",
    "RecoveryReconciliationAttestation",
    "RecoveryReconciliationAuthority",
    "RecoveryReconciliationError",
    "RecoveryReconciliationScope",
    "propose_journal_recovery",
    "recovery_journal_snapshot_digest",
]
