"""Bounded safe-checkpoint metadata and pure recovery admission (§13.1-13.3).

Implements the declarative half of dream_build.md 13.1 and the recovery row of
13.2-13.3:

* :class:`RetainedCheckpoint` is the canonical, immutable set of facts a safe
  boundary retains: the definition identity and digest, owner/tenant/session,
  run and task, committed state version and event cursor, permitted observation
  references and the remaining budget. It has no field for a partial model
  stream, a message buffer, a credential or any other raw content, so a
  checkpoint can never smuggle unfinished output into recovery.
* :class:`RecoveryAuthority` carries the host-verified *current* definition and
  policy identity; :class:`ApprovalEvidence` and :class:`EffectAttemptEvidence`
  carry the trusted current approval decisions and the reconciled outcome of
  every external attempt.
* :func:`propose_recovery` is pure. It compares the persisted
  :class:`~yantra.storage.transitions.TransitionCheckpoint` with the canonical
  retained metadata, verifies scope, current authority, approvals, effects,
  required evidence and the new allocation, and returns a
  :class:`RecoveryProposal` for an explicitly new linked run.

A terminal run is never reopened: the proposal always names a caller-supplied
``new_run_id`` distinct from the original run and records
``reopens_original=False``. :class:`EffectReconciliation` is the only input
that may settle an unresolved attempt into ``confirmed``, ``partial`` or
``failed``; obtaining provider evidence or a human decision and mapping
retained storage evidence into it remain host obligations. A reconciliation
model is inert on its own: the journal seam applies one only behind a separate
host-owned attestation over the exact snapshot and reconciliation scope.
Restoration of state, automatic approval replay, network reconciliation,
persistent schema changes, engine wiring and dispatch remain outside this
module.

Every refusal is typed. Denials raise a :class:`RecoveryError` subclass;
missing retained evidence raises :class:`RecoveryUserInputRequired`, which
:attr:`RecoveryError.holds_for_user_input` marks as a hold rather than a
denial.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from typing import Annotated, Final, cast
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.errors import YantraError
from yantra.core.identity import BoundedIdentifier, Principal
from yantra.core.serialization import canonical_json_digest
from yantra.core.states import RunState, is_terminal_state
from yantra.runtime.admission import DIMENSIONS, ResourceVector
from yantra.storage.transitions import TransitionCheckpoint

# Versioned payload contract covered by every retained-metadata digest.
SAFE_CHECKPOINT_SCHEMA_VERSION: Final = "yantra.safe-checkpoint.v1"
# Versioned payload contract covered by the proposal digest.
RECOVERY_PROPOSAL_SCHEMA_VERSION: Final = "yantra.recovery-proposal.v1"
# Versioned payload contract covered by a reconciliation-evidence digest.
EFFECT_RECONCILIATION_SCHEMA_VERSION: Final = "yantra.effect-reconciliation.v2"

MAX_OBSERVATION_REFS: Final = 256
MAX_REQUIRED_EVIDENCE: Final = 256
MAX_APPROVALS: Final = 64
MAX_EFFECT_ATTEMPTS: Final = 256
MAX_EVIDENCE_REFS: Final = 256

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# Same scheme-prefixed opaque reference grammar as the transition contract:
# no whitespace, no absolute path, never interpreted by this module.
_OPAQUE_REFERENCE_PATTERN: Final = r"^[a-z][a-z0-9+.-]{0,31}:[A-Za-z0-9_.:/-]{1,479}$"

OpaqueReference = Annotated[
    str, Field(min_length=3, max_length=512, pattern=_OPAQUE_REFERENCE_PATTERN)
]
Sha256Digest = Annotated[str, Field(pattern=_SHA256_HEX.pattern)]


class RecoveryError(YantraError):
    """Base class for recovery admission refusals."""

    code = "recovery_error"

    #: A hold needs user input; a denial is a permanent refusal for this evidence.
    holds_for_user_input = False


class RecoveryScopeDeniedError(RecoveryError):
    """The checkpoint or retained metadata belongs to another owner/tenant/run."""

    code = "recovery_scope_denied"


class RecoveryCheckpointIntegrityError(RecoveryError):
    """The persisted checkpoint does not match the canonical retained metadata."""

    code = "recovery_checkpoint_integrity"


class RecoveryCheckpointStateError(RecoveryError):
    """The original run is still active, completed, or otherwise not recoverable."""

    code = "recovery_state_invalid"


class RecoveryDefinitionDriftError(RecoveryError):
    """The retained definition identity or digest is no longer current."""

    code = "recovery_definition_drift"


class RecoveryPolicyDriftError(RecoveryError):
    """The retained policy is no longer the verified current policy."""

    code = "recovery_policy_drift"


class ApprovalRejection(StrEnum):
    """Why a retained approval cannot authorize continuation."""

    DENIED = "denied"
    EXPIRED = "expired"
    REVOKED = "revoked"
    CONSUMED = "consumed"
    SCOPE_MISMATCH = "scope_mismatch"
    UNKNOWN_DECISION = "unknown_decision"


class RecoveryApprovalError(RecoveryError):
    """A required approval is expired, revoked, consumed or out of scope."""

    code = "recovery_approval_invalid"

    def __init__(
        self,
        message: str,
        *,
        reason: ApprovalRejection,
        approval_ids: tuple[UUID, ...],
    ) -> None:
        self.reason = reason
        self.approval_ids = approval_ids
        super().__init__(message)


class RecoveryUnresolvedEffectError(RecoveryError):
    """An external attempt has no reconciled terminal outcome."""

    code = "recovery_unresolved_effect"

    def __init__(self, message: str, *, attempt_ids: tuple[UUID, ...]) -> None:
        self.attempt_ids = attempt_ids
        super().__init__(message)


class RecoveryBudgetError(RecoveryError):
    """The requested recovery allocation is empty, unbounded or over budget."""

    code = "recovery_budget_invalid"

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        dimensions: tuple[str, ...] = (),
    ) -> None:
        self.reason = reason
        self.dimensions = dimensions
        super().__init__(message)


class RecoveryUserInputRequired(RecoveryError):
    """Required retained evidence or a trusted decision is missing.

    This is a hold, not a denial: the caller may resume after the named inputs
    exist. Nothing is restored, replayed or dispatched here.
    """

    code = "recovery_user_input_required"
    holds_for_user_input = True

    def __init__(self, message: str, *, missing: tuple[str, ...]) -> None:
        self.missing = missing
        super().__init__(message)


class ObservationKind(StrEnum):
    """Permitted kinds of retained observation reference."""

    EVENT = "event"
    ARTIFACT = "artifact"
    RECEIPT = "receipt"
    OBSERVATION = "observation"
    MEMORY = "memory"


class ApprovalStatus(StrEnum):
    """Decision states copied from the approval journal."""

    PENDING = "pending"
    GRANTED = "granted"
    DENIED = "denied"
    CONSUMED = "consumed"
    EXPIRED = "expired"
    REVOKED = "revoked"


class EffectDisposition(StrEnum):
    """Reconciled outcome of one external attempt.

    ``ACCEPTED`` is deliberately distinct from ``CONFIRMED``: provider
    acknowledgment is not verified completion and never admits recovery on its
    own. ``UNRECONCILED`` covers an attempt whose claim never produced a
    persisted outbound intent, so no provider identity exists to reconcile.
    """

    NO_EXTERNAL_REQUEST = "no_external_request"
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    FAILED = "failed"
    ACCEPTED = "accepted"
    UNKNOWN = "unknown"
    UNRECONCILED = "unreconciled"


_TERMINAL_EFFECT_DISPOSITIONS: Final[frozenset[EffectDisposition]] = frozenset(
    {
        EffectDisposition.NO_EXTERNAL_REQUEST,
        EffectDisposition.CONFIRMED,
        EffectDisposition.PARTIAL,
        EffectDisposition.FAILED,
    }
)


class ReconciliationSource(StrEnum):
    """Trusted provenance of one attempt reconciliation (§13.3).

    The three values are exactly the evidence channels the specification
    allows: a provider receipt, a deterministic external identifier, or an
    explicit human review decision. Nothing else may settle an unknown effect.
    """

    PROVIDER_RECEIPT = "provider_receipt"
    DETERMINISTIC_EXTERNAL_ID = "deterministic_external_id"
    HUMAN_REVIEW = "human_review"


# Only these terminal dispositions may be asserted by reconciliation evidence.
# ``NO_EXTERNAL_REQUEST`` is excluded: only the trusted executor's pre-dispatch
# proof may claim that no request crossed the boundary.
_RECONCILABLE_DISPOSITIONS: Final[frozenset[EffectDisposition]] = frozenset(
    {
        EffectDisposition.CONFIRMED,
        EffectDisposition.PARTIAL,
        EffectDisposition.FAILED,
    }
)

_BUDGET_DIMENSIONS: Final[tuple[str, ...]] = ("tokens", "cost_usd", *DIMENSIONS)


def _require_timezone_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


def _decimal_text(value: Decimal) -> str:
    """Return a canonical plain-decimal spelling for the digest."""
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class BudgetEnvelope(BaseModel):
    """Bounded token, cost and resource amounts retained or allocated.

    A ``None`` term means "not retained" for a remaining budget and "not
    allocated" for a recovery allocation; the two are compared explicitly so
    an unknown remaining term can never silently admit an allocation.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    resources: ResourceVector = Field(default_factory=ResourceVector)
    tokens: int | None = Field(default=None, strict=True, ge=0, le=2**63 - 1)
    cost_usd: Decimal | None = Field(default=None, ge=0)

    @field_validator("cost_usd")
    @classmethod
    def cost_is_bounded(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return value
        if not value.is_finite():
            raise ValueError("cost_usd must be finite")
        exponent = value.as_tuple().exponent
        if not isinstance(exponent, int) or abs(exponent) > 128 or value.adjusted() >= 128:
            raise ValueError("cost_usd exceeds the supported amount or precision")
        return value

    def _known_terms(self) -> dict[str, int | Decimal]:
        """Return the terms that were retained or allocated, keyed by dimension."""
        terms: dict[str, int | Decimal] = dict(self.resources.to_mapping())
        if self.tokens is not None:
            terms["tokens"] = self.tokens
        if self.cost_usd is not None:
            terms["cost_usd"] = self.cost_usd
        return terms

    @property
    def is_positive(self) -> bool:
        """Return whether any term is greater than zero."""
        return any(value > 0 for value in self._known_terms().values())

    def exceeds(self, limit: BudgetEnvelope) -> tuple[str, ...]:
        """Return dimensions where this known term is greater than a known limit."""
        mine = self._known_terms()
        theirs = limit._known_terms()
        return tuple(
            name
            for name in _BUDGET_DIMENSIONS
            if name in mine and name in theirs and mine[name] > theirs[name]
        )

    def unverified(self, limit: BudgetEnvelope) -> tuple[str, ...]:
        """Return dimensions with a positive term whose limit was not retained."""
        mine = self._known_terms()
        theirs = limit._known_terms()
        return tuple(
            name
            for name in _BUDGET_DIMENSIONS
            if name in mine and mine[name] > 0 and name not in theirs
        )

    def remaining_after(self, allocation: BudgetEnvelope) -> BudgetEnvelope:
        """Return this envelope minus an allocation that already fits."""
        resources = {
            name: current - allocated
            for name, current, allocated in zip(
                DIMENSIONS,
                self.resources.to_mapping().values(),
                allocation.resources.to_mapping().values(),
                strict=True,
            )
        }
        tokens = (
            None
            if self.tokens is None
            else self.tokens - (0 if allocation.tokens is None else allocation.tokens)
        )
        with localcontext(Context(prec=258)):
            cost_usd = (
                None
                if self.cost_usd is None
                else self.cost_usd
                - (Decimal("0") if allocation.cost_usd is None else allocation.cost_usd)
            )
        return BudgetEnvelope(
            resources=ResourceVector(**resources), tokens=tokens, cost_usd=cost_usd
        )

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the deterministic JSON view covered by a digest."""
        return {
            "resources": cast("JsonValue", self.resources.to_mapping()),
            "tokens": self.tokens,
            "cost_usd": None if self.cost_usd is None else _decimal_text(self.cost_usd),
        }


class ObservationRef(BaseModel):
    """Opaque reference to retained evidence; never its content."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: ObservationKind
    ref: OpaqueReference
    digest: Sha256Digest | None = None

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the deterministic JSON view covered by a digest."""
        return {"kind": self.kind.value, "ref": self.ref, "digest": self.digest}


class ApprovalEvidence(BaseModel):
    """Trusted decision for one approval required by the checkpoint."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: UUID
    scope_digest: Sha256Digest
    status: ApprovalStatus
    expires_at: datetime

    @field_validator("expires_at")
    @classmethod
    def expiry_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the deterministic JSON view covered by a digest."""
        return {
            "approval_id": str(self.approval_id),
            "scope_digest": self.scope_digest,
            "status": self.status.value,
            "expires_at": self.expires_at.astimezone(UTC).isoformat(),
        }


class EffectAttemptEvidence(BaseModel):
    """Reconciled outcome of one external attempt at the checkpoint boundary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt_id: UUID
    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    effect_id: UUID | None = None
    disposition: EffectDisposition
    evidence_ref: OpaqueReference | None = None

    @model_validator(mode="after")
    def terminal_disposition_needs_evidence(self) -> EffectAttemptEvidence:
        if self.is_resolved and self.evidence_ref is None:
            raise ValueError(f"disposition {self.disposition.value} requires an evidence reference")
        return self

    @property
    def is_resolved(self) -> bool:
        """True only for a reconciled terminal disposition."""
        return self.disposition in _TERMINAL_EFFECT_DISPOSITIONS


class EffectReconciliation(BaseModel):
    """Host-attested settlement of one attempt whose outcome is not yet final.

    A reconciliation is the only runtime input that may turn a persisted
    ``accepted``, ``unknown`` or outbound-unsettled attempt into a terminal
    disposition. It is exact and single-attempt: owner, tenant, run, task,
    effect, attempt identity, attempt sequence and claim digest must all name a
    row the verified journal snapshot already holds, and it may never target an
    attempt that already carries a terminal receipt.

    This model carries evidence only; it grants no authority on its own. A
    caller can construct one with any well-formed source enum and digest, so
    the journal seam refuses to apply it unless a separate host-owned verifier
    attests the exact canonical reconciliation and snapshot scope at the current
    authority epoch. Digest-only evidence is carried as ``evidence_digest`` plus
    ``source``; no provider payload, message body, argument or credential is
    representable here. ``expires_at`` bounds how long the host treats the
    evidence as authoritative, and ``observed_at`` must be no earlier than the
    attempt's issue time and no later than the trusted admission clock.

    This model performs no I/O. Obtaining the provider receipt or the human
    decision, and converting retained storage evidence into this shape, remain
    host obligations.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    task_id: UUID
    effect_id: UUID
    attempt_id: UUID
    attempt_sequence: int = Field(strict=True, ge=1, le=2**31 - 1)
    claim_digest: Sha256Digest
    source: ReconciliationSource
    disposition: EffectDisposition
    evidence_digest: Sha256Digest
    observed_at: datetime
    expires_at: datetime

    @field_validator("disposition")
    @classmethod
    def disposition_is_settleable(cls, value: EffectDisposition) -> EffectDisposition:
        if value not in _RECONCILABLE_DISPOSITIONS:
            raise ValueError("reconciliation evidence may only settle confirmed, partial or failed")
        return value

    @field_validator("observed_at", "expires_at")
    @classmethod
    def timestamps_are_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def window_is_ordered(self) -> EffectReconciliation:
        if self.expires_at <= self.observed_at:
            raise ValueError("reconciliation evidence must expire after it was observed")
        return self

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the deterministic JSON view covered by :attr:`digest`."""
        return {
            "schema_version": EFFECT_RECONCILIATION_SCHEMA_VERSION,
            "owner_id": str(self.owner_id),
            "tenant_id": str(self.tenant_id),
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "effect_id": str(self.effect_id),
            "attempt_id": str(self.attempt_id),
            "attempt_sequence": self.attempt_sequence,
            "claim_digest": self.claim_digest,
            "source": self.source.value,
            "disposition": self.disposition.value,
            "evidence_digest": self.evidence_digest,
            "observed_at": self.observed_at.astimezone(UTC).isoformat(),
            "expires_at": self.expires_at.astimezone(UTC).isoformat(),
        }

    @property
    def digest(self) -> str:
        """Return the SHA-256 digest naming this exact reconciliation."""
        return canonical_json_digest(
            self.canonical_document(), schema_version=EFFECT_RECONCILIATION_SCHEMA_VERSION
        )


class RetainedCheckpoint(BaseModel):
    """Canonical metadata a safe boundary retains (13.1).

    It deliberately has no field for message content, stream buffers, tool
    arguments, credentials or provider payloads. ``metadata_digest`` is the
    value every committing writer must store as the checkpoint ``digest``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = SAFE_CHECKPOINT_SCHEMA_VERSION
    checkpoint_id: UUID
    owner_id: UUID
    tenant_id: UUID
    session_id: UUID
    run_id: UUID
    task_id: UUID
    state: RunState
    state_version: int = Field(strict=True, ge=0, le=2**63 - 1)
    event_cursor: int = Field(strict=True, ge=0, le=2**63 - 1)
    definition_id: BoundedIdentifier
    definition_digest: Sha256Digest
    policy_ref: BoundedIdentifier
    policy_digest: Sha256Digest
    authority_epoch: int = Field(strict=True, ge=0, le=2**63 - 1)
    state_ref: OpaqueReference | None = None
    observations: tuple[ObservationRef, ...] = Field(default=(), max_length=MAX_OBSERVATION_REFS)
    required_evidence: tuple[OpaqueReference, ...] = Field(
        default=(), max_length=MAX_REQUIRED_EVIDENCE
    )
    approvals: tuple[ApprovalEvidence, ...] = Field(default=(), max_length=MAX_APPROVALS)
    remaining_budget: BudgetEnvelope = Field(default_factory=BudgetEnvelope)
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_supported(cls, value: str) -> str:
        if value != SAFE_CHECKPOINT_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported safe-checkpoint schema version; expected "
                f"{SAFE_CHECKPOINT_SCHEMA_VERSION!r}"
            )
        return value

    @field_validator("committed_at")
    @classmethod
    def committed_at_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def coherent(self) -> RetainedCheckpoint:
        if is_terminal_state(self.state):
            raise ValueError("a safe checkpoint must describe a nonterminal state")
        observation_refs = [item.ref for item in self.observations]
        if len(set(observation_refs)) != len(observation_refs):
            raise ValueError("observation references must be unique")
        if len(set(self.required_evidence)) != len(self.required_evidence):
            raise ValueError("required evidence references must be unique")
        permitted = set(observation_refs)
        missing = [ref for ref in self.required_evidence if ref not in permitted]
        if missing:
            raise ValueError("required evidence must be among the permitted observation references")
        approval_ids = [item.approval_id for item in self.approvals]
        if len(set(approval_ids)) != len(approval_ids):
            raise ValueError("approval identifiers must be unique")
        return self

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the bounded JSON view covered by ``metadata_digest``."""
        return {
            "schema_version": self.schema_version,
            "checkpoint_id": str(self.checkpoint_id),
            "owner_id": str(self.owner_id),
            "tenant_id": str(self.tenant_id),
            "session_id": str(self.session_id),
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "state": self.state.value,
            "state_version": self.state_version,
            "event_cursor": self.event_cursor,
            "definition_id": self.definition_id,
            "definition_digest": self.definition_digest,
            "policy_ref": self.policy_ref,
            "policy_digest": self.policy_digest,
            "authority_epoch": self.authority_epoch,
            "state_ref": self.state_ref,
            "observations": [item.canonical_document() for item in self.observations],
            "required_evidence": list(self.required_evidence),
            "approvals": [item.canonical_document() for item in self.approvals],
            "remaining_budget": self.remaining_budget.canonical_document(),
            "committed_at": self.committed_at.astimezone(UTC).isoformat(),
        }

    @property
    def metadata_digest(self) -> str:
        """Return the SHA-256 digest the persisted checkpoint must carry."""
        return canonical_json_digest(
            self.canonical_document(), schema_version=SAFE_CHECKPOINT_SCHEMA_VERSION
        )


class RecoveryAuthority(BaseModel):
    """Host-verified current definition and policy identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    definition_id: BoundedIdentifier
    definition_digest: Sha256Digest
    policy_ref: BoundedIdentifier
    policy_digest: Sha256Digest
    authority_epoch: int = Field(strict=True, ge=0, le=2**63 - 1)


class RecoveryRequest(BaseModel):
    """Inputs to one pure recovery admission decision.

    ``checkpoint`` is the row read through the principal-bound persistence
    adapter; ``retained`` is canonical metadata from the committing writer;
    ``approvals`` and ``effects`` are the trusted current decisions and
    reconciled outcomes. ``retained_evidence`` names the references the
    trusted store actually still holds.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal: Principal
    checkpoint: TransitionCheckpoint
    retained: RetainedCheckpoint
    authority: RecoveryAuthority
    original_state: RunState
    approvals: tuple[ApprovalEvidence, ...] = Field(default=(), max_length=MAX_APPROVALS)
    effects: tuple[EffectAttemptEvidence, ...] = Field(max_length=MAX_EFFECT_ATTEMPTS)
    retained_evidence: tuple[OpaqueReference, ...] = Field(default=(), max_length=MAX_EVIDENCE_REFS)
    new_run_id: UUID
    allocation: BudgetEnvelope
    now: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("now")
    @classmethod
    def now_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @model_validator(mode="after")
    def coherent(self) -> RecoveryRequest:
        if self.new_run_id in {self.retained.run_id, self.checkpoint.run_id}:
            raise ValueError("a recovery run identifier must be new, never the original run")
        approval_ids = [item.approval_id for item in self.approvals]
        if len(set(approval_ids)) != len(approval_ids):
            raise ValueError("current approval decisions must be unique")
        attempt_ids = [item.attempt_id for item in self.effects]
        if len(set(attempt_ids)) != len(attempt_ids):
            raise ValueError("effect attempt evidence must be unique")
        if len(set(self.retained_evidence)) != len(self.retained_evidence):
            raise ValueError("retained evidence references must be unique")
        return self


class RecoveryProposal(BaseModel):
    """Linked, not-yet-dispatched plan for one new recovery run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = RECOVERY_PROPOSAL_SCHEMA_VERSION
    new_run_id: UUID
    original_run_id: UUID
    session_id: UUID
    task_id: UUID
    checkpoint_id: UUID
    source_state: RunState
    source_state_version: int = Field(strict=True, ge=0, le=2**63 - 1)
    event_cursor: int = Field(strict=True, ge=0, le=2**63 - 1)
    definition_id: BoundedIdentifier
    definition_digest: Sha256Digest
    policy_ref: BoundedIdentifier
    policy_digest: Sha256Digest
    authority_epoch: int = Field(strict=True, ge=0, le=2**63 - 1)
    observations: tuple[ObservationRef, ...] = ()
    unavailable_observations: tuple[str, ...] = ()
    approvals: tuple[UUID, ...] = ()
    allocation: BudgetEnvelope
    remaining_after_allocation: BudgetEnvelope
    reopens_original: bool = False
    proposed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("proposed_at")
    @classmethod
    def proposed_at_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the deterministic JSON view covered by ``proposal_digest``."""
        return {
            "schema_version": self.schema_version,
            "new_run_id": str(self.new_run_id),
            "original_run_id": str(self.original_run_id),
            "session_id": str(self.session_id),
            "task_id": str(self.task_id),
            "checkpoint_id": str(self.checkpoint_id),
            "source_state": self.source_state.value,
            "source_state_version": self.source_state_version,
            "event_cursor": self.event_cursor,
            "definition_id": self.definition_id,
            "definition_digest": self.definition_digest,
            "policy_ref": self.policy_ref,
            "policy_digest": self.policy_digest,
            "authority_epoch": self.authority_epoch,
            "observations": [item.canonical_document() for item in self.observations],
            "unavailable_observations": list(self.unavailable_observations),
            "approvals": [str(item) for item in self.approvals],
            "allocation": self.allocation.canonical_document(),
            "remaining_after_allocation": (self.remaining_after_allocation.canonical_document()),
            "reopens_original": self.reopens_original,
            "proposed_at": self.proposed_at.astimezone(UTC).isoformat(),
        }

    @property
    def proposal_digest(self) -> str:
        """Return the SHA-256 digest a caller can bind to a new-run request."""
        return canonical_json_digest(
            self.canonical_document(), schema_version=RECOVERY_PROPOSAL_SCHEMA_VERSION
        )


def propose_recovery(request: RecoveryRequest) -> RecoveryProposal:
    """Return a linked recovery proposal or raise a typed refusal.

    Denials are evaluated before holds: scope, checkpoint binding, run state,
    definition, policy, unresolved effects, budget and approvals all raise;
    only then are pending approvals, missing effect evidence and missing
    required references collected into one :class:`RecoveryUserInputRequired`.

    The function reads no storage, opens no resource and never mutates its
    inputs (every model is frozen).
    """
    _require_scope(request)
    _require_checkpoint_binding(request)
    _require_recoverable_state(request)
    _require_current_definition(request)
    _require_current_policy(request)
    _require_resolved_effects(request)
    _require_fits_allocation(request)
    pending_approvals = _require_valid_approvals(request)

    held: set[str] = {f"approval:{approval_id}" for approval_id in pending_approvals}
    held.update(_missing_evidence(request))
    if held:
        raise RecoveryUserInputRequired(
            "recovery is on hold until the listed retained evidence or trusted "
            "decisions are available",
            missing=tuple(sorted(held)),
        )

    retained = request.retained
    available = set(request.retained_evidence)
    observations = tuple(item for item in retained.observations if item.ref in available)
    unavailable = tuple(item.ref for item in retained.observations if item.ref not in available)
    required_approvals = {item.approval_id for item in retained.approvals}
    approvals = tuple(
        evidence.approval_id
        for evidence in request.approvals
        if evidence.approval_id in required_approvals and evidence.status is ApprovalStatus.GRANTED
    )
    return RecoveryProposal(
        new_run_id=request.new_run_id,
        original_run_id=retained.run_id,
        session_id=retained.session_id,
        task_id=retained.task_id,
        checkpoint_id=retained.checkpoint_id,
        source_state=retained.state,
        source_state_version=retained.state_version,
        event_cursor=retained.event_cursor,
        definition_id=retained.definition_id,
        definition_digest=retained.definition_digest,
        policy_ref=retained.policy_ref,
        policy_digest=retained.policy_digest,
        authority_epoch=retained.authority_epoch,
        observations=observations,
        unavailable_observations=unavailable,
        approvals=approvals,
        allocation=request.allocation,
        remaining_after_allocation=retained.remaining_budget.remaining_after(request.allocation),
        reopens_original=False,
        proposed_at=request.now,
    )


def _require_scope(request: RecoveryRequest) -> None:
    retained = request.retained
    principal = request.principal
    if (principal.owner_id, principal.tenant_id) != (
        retained.owner_id,
        retained.tenant_id,
    ):
        raise RecoveryScopeDeniedError(
            "retained checkpoint does not belong to the authenticated principal"
        )
    if request.checkpoint.run_id != retained.run_id:
        raise RecoveryScopeDeniedError("checkpoint belongs to a different run")
    if request.checkpoint.checkpoint_id != retained.checkpoint_id:
        raise RecoveryScopeDeniedError("checkpoint identifier does not match the retained one")


def _require_checkpoint_binding(request: RecoveryRequest) -> None:
    checkpoint = request.checkpoint
    retained = request.retained
    if checkpoint.state_version != retained.state_version:
        raise RecoveryCheckpointIntegrityError(
            "checkpoint state version does not match the retained metadata"
        )
    if checkpoint.event_cursor != retained.event_cursor:
        raise RecoveryCheckpointIntegrityError(
            "checkpoint event cursor does not match the retained metadata"
        )
    if checkpoint.state_ref != retained.state_ref:
        raise RecoveryCheckpointIntegrityError(
            "checkpoint state reference does not match the retained metadata"
        )
    if checkpoint.digest != retained.metadata_digest:
        raise RecoveryCheckpointIntegrityError(
            "checkpoint digest does not cover the canonical retained metadata"
        )


def _require_recoverable_state(request: RecoveryRequest) -> None:
    state = request.original_state
    if not is_terminal_state(state):
        raise RecoveryCheckpointStateError(
            "the original run is still active; fence and stop it before recovery"
        )
    if state is RunState.COMPLETED:
        raise RecoveryCheckpointStateError(
            "the original run completed; there is nothing to recover"
        )


def _require_current_definition(request: RecoveryRequest) -> None:
    retained = request.retained
    authority = request.authority
    if (
        authority.definition_id != retained.definition_id
        or authority.definition_digest != retained.definition_digest
    ):
        raise RecoveryDefinitionDriftError(
            "the retained definition identity or digest is no longer current"
        )


def _require_current_policy(request: RecoveryRequest) -> None:
    retained = request.retained
    authority = request.authority
    if (
        authority.policy_ref != retained.policy_ref
        or authority.policy_digest != retained.policy_digest
        or authority.authority_epoch != retained.authority_epoch
    ):
        raise RecoveryPolicyDriftError("the retained policy is no longer the current policy")


def _require_resolved_effects(request: RecoveryRequest) -> None:
    scope = (request.retained.owner_id, request.retained.tenant_id, request.retained.run_id)
    if any(
        (evidence.owner_id, evidence.tenant_id, evidence.run_id) != scope
        for evidence in request.effects
    ):
        raise RecoveryScopeDeniedError("effect attempt evidence belongs to a different run scope")
    unresolved = tuple(
        evidence.attempt_id for evidence in request.effects if not evidence.is_resolved
    )
    if unresolved:
        raise RecoveryUnresolvedEffectError(
            "an external attempt has no reconciled terminal outcome",
            attempt_ids=unresolved,
        )


def _require_fits_allocation(request: RecoveryRequest) -> None:
    allocation = request.allocation
    remaining = request.retained.remaining_budget
    if not allocation.is_positive:
        raise RecoveryBudgetError(
            "a recovery run requires an explicit positive allocation",
            reason="empty_allocation",
        )
    exceeded = allocation.exceeds(remaining)
    if exceeded:
        raise RecoveryBudgetError(
            "the requested allocation exceeds the remaining checkpoint budget",
            reason="over_allocation",
            dimensions=exceeded,
        )
    unverified = allocation.unverified(remaining)
    if unverified:
        raise RecoveryBudgetError(
            "the remaining budget was not retained for a requested dimension",
            reason="unverified_budget",
            dimensions=unverified,
        )


def _require_valid_approvals(request: RecoveryRequest) -> tuple[UUID, ...]:
    decisions = {evidence.approval_id: evidence for evidence in request.approvals}
    pending: list[UUID] = []
    for required in request.retained.approvals:
        decision = decisions.get(required.approval_id)
        if decision is None:
            pending.append(required.approval_id)
            continue
        if decision.scope_digest != required.scope_digest:
            raise RecoveryApprovalError(
                "the current approval decision covers a different scope",
                reason=ApprovalRejection.SCOPE_MISMATCH,
                approval_ids=(required.approval_id,),
            )
        if decision.status in {
            ApprovalStatus.DENIED,
            ApprovalStatus.EXPIRED,
            ApprovalStatus.REVOKED,
            ApprovalStatus.CONSUMED,
        }:
            raise RecoveryApprovalError(
                f"approval is {decision.status.value} and cannot authorize continuation",
                reason=ApprovalRejection(decision.status.value),
                approval_ids=(required.approval_id,),
            )
        if decision.status is ApprovalStatus.PENDING:
            pending.append(required.approval_id)
            continue
        if min(required.expires_at, decision.expires_at) <= request.now:
            raise RecoveryApprovalError(
                "approval expired before recovery",
                reason=ApprovalRejection.EXPIRED,
                approval_ids=(required.approval_id,),
            )
    return tuple(pending)


def _missing_evidence(request: RecoveryRequest) -> tuple[str, ...]:
    available = set(request.retained_evidence)
    missing = [
        f"evidence:{ref}" for ref in request.retained.required_evidence if ref not in available
    ]
    missing.extend(
        f"effect:{evidence.attempt_id}"
        for evidence in request.effects
        if evidence.is_resolved
        and evidence.evidence_ref is not None
        and evidence.evidence_ref not in available
    )
    return tuple(missing)


__all__ = [
    "EFFECT_RECONCILIATION_SCHEMA_VERSION",
    "MAX_APPROVALS",
    "MAX_EFFECT_ATTEMPTS",
    "MAX_EVIDENCE_REFS",
    "MAX_OBSERVATION_REFS",
    "MAX_REQUIRED_EVIDENCE",
    "RECOVERY_PROPOSAL_SCHEMA_VERSION",
    "SAFE_CHECKPOINT_SCHEMA_VERSION",
    "ApprovalEvidence",
    "ApprovalRejection",
    "ApprovalStatus",
    "BudgetEnvelope",
    "EffectAttemptEvidence",
    "EffectDisposition",
    "EffectReconciliation",
    "ObservationKind",
    "ObservationRef",
    "ReconciliationSource",
    "RecoveryApprovalError",
    "RecoveryAuthority",
    "RecoveryBudgetError",
    "RecoveryCheckpointIntegrityError",
    "RecoveryCheckpointStateError",
    "RecoveryDefinitionDriftError",
    "RecoveryError",
    "RecoveryPolicyDriftError",
    "RecoveryProposal",
    "RecoveryRequest",
    "RecoveryScopeDeniedError",
    "RecoveryUnresolvedEffectError",
    "RecoveryUserInputRequired",
    "RetainedCheckpoint",
    "propose_recovery",
]
