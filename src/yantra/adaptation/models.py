"""Frozen, versioned contracts for evidence-guided adaptation (spec 25.1-25.2.1)."""

from __future__ import annotations

import hashlib
import json
import math
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.evaluation import CandidateComparison, CandidateConfig


class StrategyTarget(StrEnum):
    """Bounded harness adaptation targets; no foundation-model weight training."""

    MODEL_ROUTING = "model_routing"
    CONTEXT_COMPILER = "context_compiler"
    FAILURE_RECOVERY = "failure_recovery"
    WORKFLOW_OPTIMIZATION = "workflow_optimization"
    SKILL_CANDIDATE = "skill_candidate"


class CandidateStatus(StrEnum):
    """Candidate lifecycle states."""

    DRAFT = "draft"
    VALIDATED = "validated"
    EVALUATED = "evaluated"
    APPROVED = "approved"
    ACTIVE = "active"
    REJECTED = "rejected"
    ROLLED_BACK = "rolled_back"
    QUARANTINED = "quarantined"


class AuditAction(StrEnum):
    """Append-only adaptation audit actions."""

    CREATE = "create"
    VALIDATE = "validate"
    EVALUATE = "evaluate"
    APPROVE = "approve"
    REJECT = "reject"
    ACTIVATE = "activate"
    ROLLBACK = "rollback"


class ConsentFlags(BaseModel):
    """Explicit consent flags for otherwise prohibited changes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    higher_retry_limit: bool = False


class ModelRoutingParameters(BaseModel):
    """Approved ranking weights or preferences; hard filters stay unchanged."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ranking_weights: dict[str, float] = Field(
        default_factory=lambda: {
            "capability": 1.0,
            "reliability": 1.0,
            "cost": 0.5,
            "latency": 0.5,
        }
    )
    preferences: tuple[str, ...] = ()

    @field_validator("ranking_weights")
    @classmethod
    def weights_are_positive(cls, value: dict[str, float]) -> dict[str, float]:
        for key, weight in value.items():
            if not key or len(key) > 128:
                raise ValueError("ranking weight keys must be non-empty and bounded")
            if not math.isfinite(weight) or weight <= 0:
                raise ValueError("ranking weights must be positive finite values")
        return value

    @field_validator("preferences")
    @classmethod
    def preferences_are_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("preferences must be non-empty")
        if len(set(value)) != len(value):
            raise ValueError("preferences must be unique")
        return value


class ContextCompilerParameters(BaseModel):
    """Selection weights and trimming; mandatory instructions/trust labels stay fixed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    selection_weights: dict[str, float] = Field(
        default_factory=lambda: {"relevance": 1.0, "recency": 0.5}
    )
    trimming_strategy: str = "preserve_mandatory_then_lowest_score"
    preserve_mandatory_instructions: bool = True
    preserve_trust_labels: bool = True

    @field_validator("selection_weights")
    @classmethod
    def weights_are_positive(cls, value: dict[str, float]) -> dict[str, float]:
        for key, weight in value.items():
            if not key or len(key) > 128:
                raise ValueError("selection weight keys must be non-empty and bounded")
            if not math.isfinite(weight) or weight <= 0:
                raise ValueError("selection weights must be positive finite values")
        return value

    @field_validator("trimming_strategy")
    @classmethod
    def strategy_is_known(cls, value: str) -> str:
        if value not in {
            "preserve_mandatory_then_lowest_score",
            "preserve_mandatory_then_oldest",
            "preserve_mandatory_then_largest",
        }:
            raise ValueError("unknown trimming strategy")
        return value


class FailureRecoveryParameters(BaseModel):
    """Bounded retry/replan choice; no blind side-effect replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_retries: int = Field(default=1, ge=0, le=10)
    replan_strategy: Literal["none", "bounded_replan"] = "bounded_replan"
    replay_side_effects: bool = False


class WorkflowParameters(BaseModel):
    """Proposed ordering, parallelism and role assignment with exact effects."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposed_order: tuple[str, ...] = Field(min_length=1)
    max_parallelism: int = Field(default=1, ge=1, le=64)
    role_assignments: dict[str, str] = Field(default_factory=dict)
    dependency_edges: tuple[tuple[str, str], ...] = ()
    external_effects: tuple[str, ...] = ()
    baseline_external_effects: tuple[str, ...] = ()

    @field_validator("proposed_order")
    @classmethod
    def order_is_unique_nonempty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("proposed_order entries must be non-empty")
        if len(set(value)) != len(value):
            raise ValueError("proposed_order entries must be unique")
        return value

    @field_validator("external_effects", "baseline_external_effects")
    @classmethod
    def effects_are_bounded(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("external effects must be non-empty identifiers")
        return value


class SkillResource(BaseModel):
    """Instruction or documentation resource; executable content is prohibited."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    filename: str = Field(min_length=1, max_length=256)
    media_type: str = Field(min_length=1, max_length=128)
    content: str = Field(min_length=1)


class SkillParameters(BaseModel):
    """Draft instruction/resource package; never executable code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    instructions: str = Field(min_length=1)
    resources: tuple[SkillResource, ...] = ()
    entrypoint: str | None = None

    @field_validator("instructions")
    @classmethod
    def instructions_are_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("instructions must be non-empty")
        return value


StrategyParameters = (
    ModelRoutingParameters
    | ContextCompilerParameters
    | FailureRecoveryParameters
    | WorkflowParameters
    | SkillParameters
)

_TARGET_PARAMETER_TYPES: dict[StrategyTarget, type[BaseModel]] = {
    StrategyTarget.MODEL_ROUTING: ModelRoutingParameters,
    StrategyTarget.CONTEXT_COMPILER: ContextCompilerParameters,
    StrategyTarget.FAILURE_RECOVERY: FailureRecoveryParameters,
    StrategyTarget.WORKFLOW_OPTIMIZATION: WorkflowParameters,
    StrategyTarget.SKILL_CANDIDATE: SkillParameters,
}


def default_parameters(target: StrategyTarget) -> StrategyParameters:
    """Deterministic default configuration for one target."""
    if target is StrategyTarget.MODEL_ROUTING:
        return ModelRoutingParameters()
    if target is StrategyTarget.CONTEXT_COMPILER:
        return ContextCompilerParameters()
    if target is StrategyTarget.FAILURE_RECOVERY:
        return FailureRecoveryParameters()
    if target is StrategyTarget.WORKFLOW_OPTIMIZATION:
        return WorkflowParameters(proposed_order=("step-1",))
    return SkillParameters(instructions="No adapted skill is selected by default.")


class AdaptationCandidate(BaseModel):
    """Frozen candidate pinned by canonical sha256 digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_id: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=64)
    owner_id: str = Field(min_length=1, max_length=128)
    target: StrategyTarget
    baseline: str = Field(min_length=1, max_length=256)
    parameters: StrategyParameters
    evidence_ids: tuple[str, ...] = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=2000)
    expected_evaluation: str = Field(min_length=1, max_length=2000)
    proposed_by: str = Field(min_length=1, max_length=128)
    evaluation_config: CandidateConfig
    consent: ConsentFlags = Field(default_factory=ConsentFlags)
    tool_grants: tuple[str, ...] = ()
    baseline_tool_grants: tuple[str, ...] = ()
    policy_overrides: tuple[str, ...] = ()

    @field_validator("evidence_ids")
    @classmethod
    def evidence_ids_are_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("evidence ids must be non-empty")
        if len(set(value)) != len(value):
            raise ValueError("evidence ids must be unique")
        return value

    @field_validator("tool_grants", "baseline_tool_grants", "policy_overrides")
    @classmethod
    def grants_are_nonempty_strings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value):
            raise ValueError("grant identifiers must be non-empty")
        return value

    @model_validator(mode="after")
    def parameters_match_target(self) -> AdaptationCandidate:
        expected = _TARGET_PARAMETER_TYPES[self.target]
        if not isinstance(self.parameters, expected):
            raise ValueError(f"target {self.target.value} requires {expected.__name__} parameters")
        return self

    def canonical_payload(self) -> dict[str, Any]:
        """JSON-compatible canonical payload for digesting."""
        return {
            "schema": "yantra.adaptation.candidate.v1",
            "candidate_id": self.candidate_id,
            "version": self.version,
            "owner_id": self.owner_id,
            "target": self.target.value,
            "baseline": self.baseline,
            "parameters": self.parameters.model_dump(mode="json"),
            "evidence_ids": list(self.evidence_ids),
            "reason": self.reason,
            "expected_evaluation": self.expected_evaluation,
            "proposed_by": self.proposed_by,
            "evaluation_config_digest": self.evaluation_config.digest,
            "consent": self.consent.model_dump(mode="json"),
            "tool_grants": list(self.tool_grants),
            "baseline_tool_grants": list(self.baseline_tool_grants),
            "policy_overrides": list(self.policy_overrides),
        }

    @property
    def digest(self) -> str:
        """Stable sha256 of the canonical candidate payload."""
        canonical = json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PolicyViolation(BaseModel):
    """One fixed authority-boundary or policy finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=512)


class ValidationResult(BaseModel):
    """Outcome of validating one candidate against fixed authority boundaries."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    valid: bool
    violations: tuple[PolicyViolation, ...] = ()


class QuarantineRecord(BaseModel):
    """Skill candidate held pending permission review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: str = Field(min_length=1, max_length=512)
    review_status: Literal["pending_permission_review"] = "pending_permission_review"
    findings: tuple[str, ...] = ()


class EvidenceRecord(BaseModel):
    """Owner-isolated, consented, provider-permitted minimal outcome evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: str = Field(min_length=1, max_length=128)
    owner_id: str = Field(min_length=1, max_length=128)
    source_tag: str = Field(min_length=1, max_length=128)
    provider: str = Field(min_length=1, max_length=64)
    data_class: str = Field(min_length=1, max_length=64)
    destination: str = Field(default="local", min_length=1, max_length=64)
    consented: bool = False
    consent_ref: str | None = Field(default=None, max_length=256)
    disclosure_consent: bool = False
    outcome_summary: str = Field(min_length=1, max_length=2000)
    features: dict[str, float] = Field(default_factory=dict)

    @field_validator("features")
    @classmethod
    def features_are_minimal_finite(cls, value: dict[str, float]) -> dict[str, float]:
        if len(value) > 64:
            raise ValueError("evidence features are bounded to 64 entries")
        for key, item in value.items():
            if not key or len(key) > 128:
                raise ValueError("feature keys must be non-empty and bounded")
            if not math.isfinite(item):
                raise ValueError("feature values must be finite")
        return value

    @model_validator(mode="after")
    def consent_requires_reference(self) -> EvidenceRecord:
        if self.consented and not (self.consent_ref and self.consent_ref.strip()):
            raise ValueError("consented evidence requires a non-empty consent_ref")
        return self


class EvaluationRecord(BaseModel):
    """Frozen held-out evaluation evidence for a candidate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_id: str = Field(min_length=1, max_length=128)
    suite_version: str = Field(min_length=1, max_length=128)
    comparison_digest: str = Field(min_length=1, max_length=128)
    comparison: CandidateComparison
    accepted_for_review: bool
    rejection_reasons: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        """Digest of the frozen comparison payload."""
        payload = self.comparison.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalRecord(BaseModel):
    """Explicit human review decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reviewer_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=2000)
    decision: Literal["approved", "rejected"]


class CandidateRecord(BaseModel):
    """Immutable snapshot of a candidate's lifecycle state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate: AdaptationCandidate
    status: CandidateStatus
    validation: ValidationResult | None = None
    quarantine: QuarantineRecord | None = None
    evaluation: EvaluationRecord | None = None
    approval: ApprovalRecord | None = None


class ConfigurationEpoch(BaseModel):
    """Versioned selected-configuration epoch for one adaptation target."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: StrategyTarget
    version: int = Field(ge=1)
    candidate_id: str = Field(min_length=1, max_length=128)
    candidate_version: str = Field(min_length=1, max_length=64)
    candidate_digest: str = Field(min_length=1, max_length=128)
    parameters: StrategyParameters
    approved_by: str = Field(min_length=1, max_length=128)
    activated_by: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=2000)
    previous_version: int | None = Field(default=None, ge=1)


class ResolvedStrategy(BaseModel):
    """New-run resolution: active epoch or deterministic default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: StrategyTarget
    source: Literal["default", "epoch"]
    parameters: StrategyParameters
    epoch_version: int | None = None
    candidate_id: str | None = None
    candidate_version: str | None = None


class PinnedTarget(BaseModel):
    """One target's epoch snapshot frozen for a specific run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    target: StrategyTarget
    epoch_version: int | None = None
    parameters: StrategyParameters


class PinnedSettings(BaseModel):
    """Settings pinned to a run; later activations and rollbacks do not change it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1, max_length=128)
    targets: tuple[PinnedTarget, ...]

    def parameters_for(self, target: StrategyTarget) -> StrategyParameters:
        """Return the pinned parameters for one target."""
        for entry in self.targets:
            if entry.target is target:
                return entry.parameters
        return default_parameters(target)

    def epoch_for(self, target: StrategyTarget) -> int | None:
        """Return the pinned epoch version for one target, if any."""
        for entry in self.targets:
            if entry.target is target:
                return entry.epoch_version
        return None


class AuditEvent(BaseModel):
    """Append-only audit log entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sequence: int = Field(ge=1)
    action: AuditAction
    target: StrategyTarget
    actor: str = Field(min_length=1, max_length=128)
    outcome: str = Field(min_length=1, max_length=128)
    candidate_id: str | None = None
    candidate_version: str | None = None
    epoch_version: int | None = None
    detail: str = ""
