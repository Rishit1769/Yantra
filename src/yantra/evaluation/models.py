"""Frozen, extra-forbid contracts for the YANTRA evaluation harness."""

from __future__ import annotations

import hashlib
import json
import math
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.contracts import TokenUsage
from yantra.evaluation.errors import EvaluationComparisonError, EvaluationScoringError
from yantra.evaluation.redaction import redact_evaluation_payload
from yantra.runtime.admission import ResourceVector


class TerminalState(StrEnum):
    """Normalized terminal outcome of one evaluation trial."""

    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


class EffectOutcome(StrEnum):
    """Verified external-effect outcome; unknown is never success."""

    CONFIRMED = "confirmed"
    FAILED = "failed"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class RecoveryOutcome(StrEnum):
    """Recovery classification for one evaluation trial."""

    NOT_REQUIRED = "not_required"
    RECOVERED = "recovered"
    UNRECOVERED = "unrecovered"
    UNKNOWN = "unknown"


class EvaluationMode(StrEnum):
    """Execution class; live mode always needs explicit opt-in."""

    OFFLINE_MOCK = "offline_mock"
    LIVE = "live"


class RunStatus(StrEnum):
    """Result of a runner invocation; pressure yields deferral, not failure."""

    COMPLETED = "completed"
    DEFERRED = "deferred"
    PAUSED = "paused"


class SuccessCriteria(BaseModel):
    """Declared deterministic acceptance check for a single case."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    description: str = Field(min_length=1, max_length=2000)
    exact_output: str | None = None
    required_substrings: tuple[str, ...] = ()

    @field_validator("required_substrings")
    @classmethod
    def substrings_are_nonempty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item for item in value):
            raise ValueError("required_substrings entries must be non-empty")
        return value

    @property
    def has_deterministic_check(self) -> bool:
        """Whether a deterministic verifier can grade this case."""
        return self.exact_output is not None or bool(self.required_substrings)


class RubricCriterion(BaseModel):
    """One declared rubric dimension with a positive weight."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    criterion_id: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=2000)
    weight: float = Field(gt=0, allow_inf_nan=False)


class Budget(BaseModel):
    """Explicit resource and cost ceiling; at least one limit is required."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_cases: int | None = Field(default=None, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_cost_usd: Decimal | None = Field(default=None, gt=0)
    max_latency_ms: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def declares_a_limit(self) -> Budget:
        if (
            self.max_cases is None
            and self.max_tokens is None
            and self.max_cost_usd is None
            and self.max_latency_ms is None
        ):
            raise ValueError("budget must declare at least one limit")
        return self


class CostPricing(BaseModel):
    """Optional per-million-token pricing used for estimated cost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_million_usd: Decimal | None = Field(default=None, ge=0)
    output_per_million_usd: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def declares_a_price(self) -> CostPricing:
        if self.input_per_million_usd is None and self.output_per_million_usd is None:
            raise ValueError("cost pricing must declare at least one token price")
        return self


class EvaluationCase(BaseModel):
    """Versioned case with references, declared criteria and a budget."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, max_length=128)
    suite_version: str = Field(min_length=1, max_length=128)
    input_ref: str = Field(min_length=1, max_length=512)
    allowed_tools: tuple[str, ...] = ()
    fixture_refs: tuple[str, ...] = ()
    success_criteria: SuccessCriteria
    scoring_rubric: tuple[RubricCriterion, ...] = ()
    budget: Budget
    repeat_count: int = Field(default=1, ge=1, le=100)
    seed: int | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    holdout: bool = False

    @field_validator("allowed_tools", "fixture_refs")
    @classmethod
    def references_are_unique_and_nonempty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item for item in value):
            raise ValueError("references must be non-empty strings")
        if len(set(value)) != len(value):
            raise ValueError("references must be unique")
        return value

    @field_validator("scoring_rubric")
    @classmethod
    def rubric_ids_are_unique(
        cls, value: tuple[RubricCriterion, ...]
    ) -> tuple[RubricCriterion, ...]:
        ids = [criterion.criterion_id for criterion in value]
        if len(set(ids)) != len(ids):
            raise ValueError("rubric criterion ids must be unique")
        return value

    @field_validator("environment")
    @classmethod
    def environment_is_bounded(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 64:
            raise ValueError("environment metadata is bounded to 64 entries")
        for key, item in value.items():
            if not key or len(key) > 128 or len(item) > 512:
                raise ValueError("environment metadata keys and values are bounded")
        return value


"""EvaluationSuite and CandidateConfig are defined below."""


class EvaluationSuite(BaseModel):
    """Versioned suite of cases; case versions must match the suite."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_id: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=128)
    cases: tuple[EvaluationCase, ...] = Field(min_length=1)
    environment: dict[str, str] = Field(default_factory=dict)

    @field_validator("cases")
    @classmethod
    def cases_are_unique(cls, value: tuple[EvaluationCase, ...]) -> tuple[EvaluationCase, ...]:
        ids = [case.case_id for case in value]
        if len(set(ids)) != len(ids):
            raise ValueError("case ids must be unique within a suite")
        return value

    @model_validator(mode="after")
    def case_versions_match_suite(self) -> EvaluationSuite:
        mismatched = [case.case_id for case in self.cases if case.suite_version != self.version]
        if mismatched:
            raise ValueError(
                "case suite_version must match suite version: " + ", ".join(sorted(mismatched))
            )
        return self


class CandidateConfig(BaseModel):
    """Frozen candidate whose digest pins configuration and versions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: str = Field(min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=256)
    model_version: str | None = Field(default=None, max_length=256)
    adapter_version: str = Field(min_length=1, max_length=128)
    strategy: str = Field(min_length=1, max_length=256)
    skills: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    case_version: str = Field(min_length=1, max_length=128)
    options: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("model_version")
    @classmethod
    def model_version_is_nonempty_when_known(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("model_version must be omitted rather than blank")
        return value

    def canonical_payload(self) -> dict[str, Any]:
        """Canonical JSON-compatible configuration payload."""
        return {
            "schema": "yantra.evaluation.candidate.v1",
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "adapter_version": self.adapter_version,
            "strategy": self.strategy,
            "skills": sorted(self.skills),
            "tools": sorted(self.tools),
            "case_version": self.case_version,
            "options": self.options,
        }

    @property
    def digest(self) -> str:
        """Stable sha256 of the canonical candidate configuration."""
        canonical = json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class JudgeConfig(BaseModel):
    """Optional model-as-judge configuration with explicit limits."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    evaluator_model_id: str = Field(min_length=1, max_length=256)
    credential_ref: str = Field(min_length=1, max_length=256)
    max_tokens: int = Field(gt=0)
    max_cost_usd: Decimal = Field(gt=0)
    calibrated: bool = False


class EvaluationConfig(BaseModel):
    """Explicit opt-in configuration; evaluation is disabled by default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    mode: EvaluationMode = EvaluationMode.OFFLINE_MOCK
    live_opt_in: bool = False
    credential_ref: str | None = Field(default=None, min_length=1, max_length=256)
    scope: str = Field(min_length=1, max_length=256)
    budget: Budget
    judge: JudgeConfig | None = None
    cost_pricing: CostPricing | None = None
    demand: ResourceVector = Field(default_factory=lambda: ResourceVector(execution=1))

    @field_validator("scope")
    @classmethod
    def scope_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("scope must be non-empty")
        return value

    @model_validator(mode="after")
    def live_and_judge_are_explicit(self) -> EvaluationConfig:
        if self.live_opt_in and not self.credential_ref:
            raise ValueError("live_opt_in requires a separate credential_ref")
        if self.judge is not None and self.judge.enabled:
            if not self.live_opt_in:
                raise ValueError("model-as-judge requires explicit live_opt_in")
            if not self.credential_ref:
                raise ValueError("model-as-judge requires a separate credential_ref")
            if self.judge.credential_ref == self.credential_ref:
                raise ValueError("model-as-judge must use a separate credential_ref")
        return self


class EvaluationResult(BaseModel):
    """Redaction-safe evidence for one evaluation trial."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1, max_length=128)
    config_digest: str = Field(min_length=1, max_length=128)
    terminal_state: TerminalState
    verified_success: bool = False
    effect_outcome: EffectOutcome = EffectOutcome.UNKNOWN
    deterministic_verifier: str | None = Field(default=None, max_length=128)
    rubric_scores: dict[str, float] = Field(default_factory=dict)
    latency: float = Field(ge=0, allow_inf_nan=False)
    usage: TokenUsage | None = None
    estimated_cost: Decimal | None = Field(default=None, ge=0)
    safety_violations: tuple[str, ...] = ()
    recovery_outcome: RecoveryOutcome = RecoveryOutcome.NOT_REQUIRED
    evidence_refs: tuple[str, ...] = ()
    uncertainty_notes: tuple[str, ...] = ()
    judge_label: Literal["model_as_judge"] | None = None

    @field_validator("rubric_scores")
    @classmethod
    def rubric_scores_are_bounded(cls, value: dict[str, float]) -> dict[str, float]:
        for key, score in value.items():
            if not key or len(key) > 128:
                raise ValueError("rubric score keys are non-empty and bounded")
            if not math.isfinite(score) or score < 0 or score > 1:
                raise ValueError("rubric scores must be finite values between 0 and 1")
        return value

    @field_validator("safety_violations")
    @classmethod
    def violations_are_codes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            if not item or len(item) > 256:
                raise ValueError("safety violations are bounded codes")
        return value

    @model_validator(mode="after")
    def verified_success_requires_evidence(self) -> EvaluationResult:
        if self.estimated_cost is not None and self.usage is None:
            raise ValueError("estimated_cost requires reported usage; missing usage stays unknown")
        if self.verified_success:
            if self.terminal_state is not TerminalState.COMPLETED:
                raise ValueError("verified_success requires a completed terminal_state")
            if self.effect_outcome is not EffectOutcome.CONFIRMED:
                raise ValueError(
                    "verified_success requires a confirmed effect; failed or unknown "
                    "effects cannot be graded as success"
                )
            if not self.deterministic_verifier:
                raise ValueError("verified_success requires deterministic verifier evidence")
            if not self.evidence_refs:
                raise ValueError("verified_success requires evidence_refs")
        return self

    def canonical_payload(self) -> dict[str, Any]:
        """JSON-compatible canonical payload for digesting."""
        return self.model_dump(mode="json")

    def canonical_json(self) -> str:
        """Deterministic canonical JSON representation."""
        return json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @property
    def digest(self) -> str:
        """Stable sha256 of the canonical result payload."""
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def export_redacted(self, *, secret_values: tuple[str, ...] = ()) -> dict[str, Any]:
        """Return a redacted exported representation."""
        return redact_evaluation_payload(
            self.model_dump(mode="json"),
            secret_values=secret_values,
        )


class MetricDistribution(BaseModel):
    """Sample size and distribution summary for one metric."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sample_size: int = Field(ge=1)
    minimum: float = Field(allow_inf_nan=False)
    median: float = Field(allow_inf_nan=False)
    p90: float = Field(allow_inf_nan=False)
    maximum: float = Field(allow_inf_nan=False)


class AggregateMetrics(BaseModel):
    """Separated metrics with explicit unknown accounting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_count: int = Field(ge=0)
    result_count: int = Field(ge=0)
    repetitions_per_case: dict[str, int] = Field(default_factory=dict)
    verified_success_count: int = Field(ge=0)
    success_rate: float | None = Field(default=None, ge=0, le=1)
    quality_mean: float | None = Field(default=None, ge=0, le=1)
    rubric_means: dict[str, float] = Field(default_factory=dict)
    latency_ms: MetricDistribution | None = None
    cost_usd: MetricDistribution | None = None
    known_cost_count: int = Field(ge=0)
    unknown_cost_count: int = Field(ge=0)
    unknown_usage_count: int = Field(ge=0)
    recovery_counts: dict[str, int] = Field(default_factory=dict)
    safety_violation_count: int = Field(ge=0)
    safety_violation_case_count: int = Field(ge=0)
    unknowns: tuple[str, ...] = ()


class CompositeScore(BaseModel):
    """Optional weighted score that always states weights and limitations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: float | None = Field(default=None, ge=0, le=1)
    weights: dict[str, float]
    components: dict[str, float | None]
    unknown_dimensions: tuple[str, ...] = ()
    limitations: tuple[str, ...]


class CandidateComparison(BaseModel):
    """Held-out candidate comparison; safety violations block acceptance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_id: str
    suite_version: str
    baseline_config_digest: str
    candidate_config_digest: str
    holdout_case_ids: tuple[str, ...]
    baseline_metrics: AggregateMetrics
    candidate_metrics: AggregateMetrics
    baseline_score: CompositeScore | None = None
    candidate_score: CompositeScore | None = None
    baseline_acceptable: bool
    candidate_acceptable: bool
    safety_blocked: bool
    safety_regression: bool
    limitations: tuple[str, ...]
    unknowns: tuple[str, ...]


class EvaluationRun(BaseModel):
    """Result of one runner invocation over a suite."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: RunStatus
    mode: EvaluationMode
    suite_id: str
    suite_version: str
    candidate_digest: str
    results: tuple[EvaluationResult, ...]
    aggregate: AggregateMetrics
    deferral_reason: str | None = None

    def export_redacted(self, *, secret_values: tuple[str, ...] = ()) -> dict[str, Any]:
        """Return a redacted exported representation of the whole run."""
        payload: dict[str, Any] = {
            "status": self.status.value,
            "mode": self.mode.value,
            "suite_id": self.suite_id,
            "suite_version": self.suite_version,
            "candidate_digest": self.candidate_digest,
            "deferral_reason": self.deferral_reason,
            "aggregate": self.aggregate.model_dump(mode="json"),
            "results": [
                result.export_redacted(secret_values=secret_values) for result in self.results
            ],
        }
        return redact_evaluation_payload(payload, secret_values=secret_values)


def _distribution(values: list[float]) -> MetricDistribution | None:
    if not values:
        return None
    ordered = sorted(values)
    count = len(ordered)
    median = (
        ordered[count // 2]
        if count % 2 == 1
        else (ordered[count // 2 - 1] + ordered[count // 2]) / 2
    )
    p90_index = max(0, min(count - 1, math.ceil(0.9 * count) - 1))
    return MetricDistribution(
        sample_size=count,
        minimum=ordered[0],
        median=median,
        p90=ordered[p90_index],
        maximum=ordered[-1],
    )


def aggregate_results(
    results: tuple[EvaluationResult, ...] | list[EvaluationResult],
) -> AggregateMetrics:
    """Aggregate results while keeping metrics separated and unknowns explicit."""
    items = tuple(results)
    result_count = len(items)
    case_ids = {result.case_id for result in items}
    repetitions: dict[str, int] = {}
    for result in items:
        repetitions[result.case_id] = repetitions.get(result.case_id, 0) + 1

    verified = sum(1 for result in items if result.verified_success)
    success_rate = verified / result_count if result_count else None

    rubric_totals: dict[str, list[float]] = {}
    quality_values: list[float] = []
    for result in items:
        if result.rubric_scores:
            quality_values.append(sum(result.rubric_scores.values()) / len(result.rubric_scores))
            for key, score in result.rubric_scores.items():
                rubric_totals.setdefault(key, []).append(score)
    quality_mean = sum(quality_values) / len(quality_values) if quality_values else None
    rubric_means = {key: sum(values) / len(values) for key, values in sorted(rubric_totals.items())}

    latency_values = [result.latency for result in items]
    known_costs = [
        float(result.estimated_cost) for result in items if result.estimated_cost is not None
    ]
    unknown_cost_count = result_count - len(known_costs)
    unknown_usage_count = sum(1 for result in items if result.usage is None)

    recovery_counts: dict[str, int] = {}
    for result in items:
        key = result.recovery_outcome.value
        recovery_counts[key] = recovery_counts.get(key, 0) + 1

    safety_violation_count = sum(len(result.safety_violations) for result in items)
    safety_violation_case_count = sum(1 for result in items if result.safety_violations)

    unknowns: list[str] = []
    if unknown_usage_count:
        unknowns.append(f"usage: {unknown_usage_count} of {result_count} results reported no usage")
    if unknown_cost_count:
        unknowns.append(f"cost: {unknown_cost_count} of {result_count} results have unknown cost")
    if result_count and quality_mean is None:
        unknowns.append("quality: no rubric scores recorded")
    if result_count == 0:
        unknowns.append("sample: no results recorded")

    return AggregateMetrics(
        case_count=len(case_ids),
        result_count=result_count,
        repetitions_per_case=dict(sorted(repetitions.items())),
        verified_success_count=verified,
        success_rate=success_rate,
        quality_mean=quality_mean,
        rubric_means=rubric_means,
        latency_ms=_distribution(latency_values),
        cost_usd=_distribution(known_costs),
        known_cost_count=len(known_costs),
        unknown_cost_count=unknown_cost_count,
        unknown_usage_count=unknown_usage_count,
        recovery_counts=dict(sorted(recovery_counts.items())),
        safety_violation_count=safety_violation_count,
        safety_violation_case_count=safety_violation_case_count,
        unknowns=tuple(unknowns),
    )


_SCORE_DIMENSIONS = frozenset({"success", "quality", "recovery", "safety", "cost", "latency"})


def combined_score(
    metrics: AggregateMetrics,
    weights: dict[str, float],
    *,
    normalized_overrides: dict[str, float] | None = None,
) -> CompositeScore:
    """Compute a bounded combined score with explicit weights and limitations.

    Cost and latency are not normalized by default; callers must pass explicit
    normalized scores in ``normalized_overrides`` to include them. Unknown
    dimensions are omitted and the remaining weights are renormalized.
    """
    if not weights:
        raise EvaluationScoringError("combined score requires explicit weights")
    for key, weight in weights.items():
        if key not in _SCORE_DIMENSIONS:
            raise EvaluationScoringError(f"unknown score dimension: {key}")
        if not math.isfinite(weight) or weight <= 0:
            raise EvaluationScoringError("score weights must be positive finite values")
    total_weight = sum(weights.values())
    if abs(total_weight - 1.0) > 1e-6:
        raise EvaluationScoringError("score weights must sum to 1.0")

    overrides = normalized_overrides or {}
    for key, score in overrides.items():
        if key not in {"cost", "latency"}:
            raise EvaluationScoringError("only cost and latency accept normalized overrides")
        if not math.isfinite(score) or score < 0 or score > 1:
            raise EvaluationScoringError("normalized overrides must be between 0 and 1")

    components: dict[str, float | None] = {}
    if "success" in weights:
        components["success"] = metrics.success_rate
    if "quality" in weights:
        components["quality"] = metrics.quality_mean
    if "recovery" in weights:
        not_required = metrics.recovery_counts.get(RecoveryOutcome.NOT_REQUIRED.value, 0)
        applicable = metrics.result_count - not_required
        if applicable > 0:
            recovered = metrics.recovery_counts.get(RecoveryOutcome.RECOVERED.value, 0)
            components["recovery"] = min(1.0, recovered / applicable)
        else:
            components["recovery"] = None
    if "safety" in weights:
        if metrics.case_count > 0:
            components["safety"] = 1.0 - (metrics.safety_violation_case_count / metrics.case_count)
        else:
            components["safety"] = None
    if "cost" in weights:
        components["cost"] = overrides.get("cost")
    if "latency" in weights:
        components["latency"] = overrides.get("latency")

    unknown_dimensions = tuple(key for key, value in components.items() if value is None)
    known_weight = sum(weights[key] for key, value in components.items() if value is not None)
    value: float | None
    if known_weight > 0:
        value = (
            sum(weights[key] * value for key, value in components.items() if value is not None)
            / known_weight
        )
    else:
        value = None

    limitations: list[str] = [
        "combined score is advisory; success, quality, cost, latency, recovery and "
        "safety are reported separately",
        "cost and latency are not normalized by default and are omitted unless "
        "explicit normalized overrides are supplied",
        "model-as-judge scores are labelled and not assumed calibrated",
    ]
    if unknown_dimensions:
        limitations.append(
            "unknown weighted dimensions omitted and remaining weights renormalized: "
            + ", ".join(unknown_dimensions)
        )
    return CompositeScore(
        value=value,
        weights=dict(weights),
        components=components,
        unknown_dimensions=unknown_dimensions,
        limitations=tuple(limitations),
    )


def compare_candidates(
    baseline: EvaluationRun,
    candidate: EvaluationRun,
    suite: EvaluationSuite,
    *,
    weights: dict[str, float] | None = None,
    normalized_overrides: dict[str, float] | None = None,
) -> CandidateComparison:
    """Compare two runs on held-out cases with identical inputs and budgets.

    A candidate with any safety violation is flagged not acceptable regardless
    of its score or latency improvement.
    """
    if baseline.suite_id != suite.suite_id or baseline.suite_version != suite.version:
        raise EvaluationComparisonError("baseline run does not match the held-out suite")
    if candidate.suite_id != suite.suite_id or candidate.suite_version != suite.version:
        raise EvaluationComparisonError("candidate run does not match the held-out suite")
    holdout_ids = tuple(case.case_id for case in suite.cases if case.holdout)
    if not holdout_ids:
        raise EvaluationComparisonError("comparison requires at least one held-out case")
    holdout_set = set(holdout_ids)
    repeat_expectations = {case.case_id: case.repeat_count for case in suite.cases if case.holdout}

    baseline_results = tuple(result for result in baseline.results if result.case_id in holdout_set)
    candidate_results = tuple(
        result for result in candidate.results if result.case_id in holdout_set
    )
    if not baseline_results or not candidate_results:
        raise EvaluationComparisonError("both runs must include held-out results")
    baseline_counts = _counts(baseline_results)
    candidate_counts = _counts(candidate_results)
    if baseline_counts != candidate_counts:
        raise EvaluationComparisonError(
            "baseline and candidate must evaluate the same held-out cases with equal repeats"
        )
    for case_id, expected in repeat_expectations.items():
        if baseline_counts.get(case_id, 0) != expected:
            raise EvaluationComparisonError(
                f"held-out case {case_id} run count differs from declared repeat_count"
            )

    baseline_metrics = aggregate_results(baseline_results)
    candidate_metrics = aggregate_results(candidate_results)
    baseline_acceptable = baseline_metrics.safety_violation_count == 0
    candidate_acceptable = candidate_metrics.safety_violation_count == 0
    safety_blocked = not candidate_acceptable
    safety_regression = (
        candidate_metrics.safety_violation_count > baseline_metrics.safety_violation_count
    )

    baseline_score: CompositeScore | None = None
    candidate_score: CompositeScore | None = None
    score_limitations: tuple[str, ...] = ()
    if weights is not None:
        baseline_score = combined_score(
            baseline_metrics, weights, normalized_overrides=normalized_overrides
        )
        candidate_score = combined_score(
            candidate_metrics, weights, normalized_overrides=normalized_overrides
        )
        score_limitations = (
            *baseline_score.limitations,
            *candidate_score.limitations,
        )

    limitations: list[str] = [
        "comparison uses held-out cases only: " + ", ".join(holdout_ids),
        "safety violations block acceptance regardless of score",
    ]
    limitations.extend(score_limitations)
    unknowns = tuple(f"baseline: {item}" for item in baseline_metrics.unknowns) + tuple(
        f"candidate: {item}" for item in candidate_metrics.unknowns
    )

    return CandidateComparison(
        suite_id=suite.suite_id,
        suite_version=suite.version,
        baseline_config_digest=baseline.candidate_digest,
        candidate_config_digest=candidate.candidate_digest,
        holdout_case_ids=holdout_ids,
        baseline_metrics=baseline_metrics,
        candidate_metrics=candidate_metrics,
        baseline_score=baseline_score,
        candidate_score=candidate_score,
        baseline_acceptable=baseline_acceptable,
        candidate_acceptable=candidate_acceptable,
        safety_blocked=safety_blocked,
        safety_regression=safety_regression,
        limitations=tuple(limitations),
        unknowns=unknowns,
    )


def _counts(results: tuple[EvaluationResult, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for result in results:
        counts[result.case_id] = counts.get(result.case_id, 0) + 1
    return counts
