"""Deterministic, evidence-guided ranking of already eligible model routes.

Implements the ranking contract of the approved specification (dream_build
6.3-6.5) without touching gateway dispatch:

* hard eligibility stays with :meth:`ModelRoutingPolicy.choose_automatic`;
* the ranker only orders the eligible candidates it receives;
* evidence is frozen per task class and must come from a comparable held-out
  cohort with explicit sample counts (prototype threshold: 20 outcomes);
* latency and cost are clipped to configured finite reference bounds, weighted
  with an explicit versioned strategy, and tied scores break on configured
  preference order and then the model reference;
* models without comparable or complete evidence stay unknown and keep the
  static preference order, so no score is invented and no selection is granted.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from enum import StrEnum
from typing import Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.contracts import ModelCapability
from yantra.core.errors import RoutingPolicyError
from yantra.core.serialization import canonical_json_digest
from yantra.providers.catalog import ModelCatalogEntry
from yantra.providers.identifiers import ModelIdentifier
from yantra.routing.policy import ModelRoutingPolicy

EVIDENCE_SCHEMA_VERSION = "yantra.routing-evidence.v1"
ROUTING_STRATEGY_SCHEMA_VERSION = "yantra.routing-strategy.v1"
DEFAULT_MIN_HELD_OUT_SAMPLES = 20

_TASK_CLASS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_COHORT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_STRATEGY_VERSION = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _reference(value: str) -> str:
    """Return a validated ``provider/model`` reference exactly as supplied."""
    ModelIdentifier.parse(value)
    return value


class Bounds(BaseModel):
    """Finite, ordered normalization bounds for one non-negative metric."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lower: float = Field(ge=0.0, allow_inf_nan=False)
    upper: float = Field(gt=0.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.upper <= self.lower:
            raise ValueError("normalization bounds require upper > lower")
        return self


class EvidenceWeights(BaseModel):
    """Versioned score weights; utilities are non-negative and sum to one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    quality: float = Field(default=0.55, ge=0.0, le=1.0, allow_inf_nan=False)
    cost: float = Field(default=0.25, ge=0.0, le=1.0, allow_inf_nan=False)
    latency: float = Field(default=0.20, ge=0.0, le=1.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _normalized(self) -> Self:
        if abs(self.quality + self.cost + self.latency - 1.0) > 1e-9:
            raise ValueError("evidence weights must sum to 1.0")
        return self


class RoutingStrategy(BaseModel):
    """Explicit, versioned scoring configuration; never a policy override."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str = Field(pattern=_STRATEGY_VERSION.pattern)
    weights: EvidenceWeights = Field(default_factory=EvidenceWeights)
    minimum_held_out_samples: int = Field(default=DEFAULT_MIN_HELD_OUT_SAMPLES, ge=1)
    latency_bounds_ms: Bounds
    cost_bounds_usd: Bounds
    preference_order: tuple[str, ...] = ()

    @field_validator("preference_order")
    @classmethod
    def _preference_references(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for reference in value:
            _reference(reference)
            if reference in seen:
                raise ValueError(f"duplicate preference entry {reference!r}")
            seen.add(reference)
        return value


class EvidenceSource(StrEnum):
    ONLINE = "online"
    OFFLINE_BENCHMARK = "offline_benchmark"


def strategy_digest(strategy: RoutingStrategy) -> str:
    """Return the canonical digest an approval must bind for this exact strategy."""
    document = cast("dict[str, JsonValue]", strategy.model_dump(mode="json"))
    return canonical_json_digest(document, schema_version=ROUTING_STRATEGY_SCHEMA_VERSION)


def validate_approved_strategy(
    policy: ModelRoutingPolicy,
    strategy: RoutingStrategy,
) -> str:
    """Check the policy approves this exact strategy; return its digest.

    Rejects disabled/approval-less automatic routing, policies that bind no
    strategy at all, and any strategy whose digest is stale. Nothing is ranked
    or invoked before this check passes.
    """
    if not policy.automatic_enabled or not policy.optional_routing_approved:
        raise RoutingPolicyError("automatic routing is disabled or lacks current policy approval")
    digest = strategy_digest(strategy)
    if policy.strategy_digest is None:
        raise RoutingPolicyError("policy does not bind an approved routing strategy")
    if policy.strategy_digest != digest:
        raise RoutingPolicyError("routing strategy digest does not match the approved policy")
    return digest


class EvidenceState(StrEnum):
    RANKED = "ranked"
    UNKNOWN = "unknown"


class ModelTaskEvidence(BaseModel):
    """Frozen per-task-class evidence for one model reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_reference: str = Field(min_length=3, max_length=600)
    task_class: str = Field(pattern=_TASK_CLASS.pattern)
    cohort: str = Field(pattern=_COHORT.pattern)
    source: EvidenceSource
    provenance: str = Field(min_length=1, max_length=512)
    held_out_samples: int = Field(ge=0)
    observed_successes: int = Field(ge=0)
    quality_score: float | None = Field(default=None, ge=0.0, le=1.0, allow_inf_nan=False)
    latency_p50_ms: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    cost_usd_per_request: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)

    @field_validator("model_reference")
    @classmethod
    def _model_reference(cls, value: str) -> str:
        return _reference(value)

    @model_validator(mode="after")
    def _counts(self) -> Self:
        if self.observed_successes > self.held_out_samples:
            raise ValueError("observed successes cannot exceed held-out samples")
        return self

    @property
    def success_fraction(self) -> float | None:
        if self.held_out_samples == 0:
            return None
        return self.observed_successes / self.held_out_samples


class RoutingEvidence(BaseModel):
    """Comparable held-out evidence for one task class and cohort."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_class: str = Field(pattern=_TASK_CLASS.pattern)
    cohort: str = Field(pattern=_COHORT.pattern)
    entries: tuple[ModelTaskEvidence, ...] = ()

    @model_validator(mode="after")
    def _consistent_entries(self) -> Self:
        seen: set[str] = set()
        for entry in self.entries:
            if entry.task_class != self.task_class:
                raise ValueError(
                    f"evidence for {entry.model_reference!r} belongs to another task class"
                )
            if entry.model_reference in seen:
                raise ValueError(f"duplicate evidence for {entry.model_reference!r}")
            seen.add(entry.model_reference)
        return self

    def for_model(self, reference: str) -> ModelTaskEvidence | None:
        for entry in self.entries:
            if entry.model_reference == reference:
                return entry
        return None


class RankedRoute(BaseModel):
    """One scored route plus the provenance of every metric used."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model_reference: str
    rank: int = Field(ge=1)
    state: EvidenceState = EvidenceState.RANKED
    score: float | None
    evidence_source: EvidenceSource
    evidence_task_class: str
    evidence_cohort: str
    held_out_samples: int
    metric_provenance: tuple[str, ...]


class RoutingEvidenceResult(BaseModel):
    """Deterministic ranking with unknown evidence kept separate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy_version: str
    task_class: str | None
    cohort: str | None
    eligible_references: tuple[str, ...]
    ranked: tuple[RankedRoute, ...]
    unknown: tuple[str, ...]
    reason: str = Field(min_length=1, max_length=1000)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @property
    def ordered_references(self) -> tuple[str, ...]:
        return tuple(route.model_reference for route in self.ranked) + self.unknown


def rank_eligible_routes(
    *,
    eligible: Sequence[ModelCatalogEntry],
    evidence: RoutingEvidence | None,
    strategy: RoutingStrategy,
    static_order: Sequence[str] | None = None,
) -> RoutingEvidenceResult:
    """Rank already eligible candidates; evidence for other models is ignored.

    ``static_order`` is the configured order used for unknown models and for
    tie-breaks when the strategy declares no preference for a candidate. The
    supplied eligible sequence is assumed to follow that same order.
    """
    ordered_eligible = tuple(eligible)
    references = [entry.reference for entry in ordered_eligible]
    if len(set(references)) != len(references):
        raise ValueError("eligible candidates must be unique")

    preference = {reference: index for index, reference in enumerate(strategy.preference_order)}
    configured = {reference: index for index, reference in enumerate(static_order or ())}

    def static_key(reference: str) -> tuple[int, int, str]:
        if reference in preference:
            return (0, preference[reference], reference)
        return (1, configured.get(reference, len(configured)), reference)

    scored: list[tuple[float, str, ModelTaskEvidence]] = []
    unknown: list[str] = []
    for entry in ordered_eligible:
        candidate_evidence = _comparable_evidence(entry.reference, evidence, strategy)
        if candidate_evidence is None:
            unknown.append(entry.reference)
            continue
        scored.append((_score(candidate_evidence, strategy), entry.reference, candidate_evidence))

    scored.sort(key=lambda item: (-item[0], static_key(item[1])))
    unknown.sort(key=static_key)

    ranked: list[RankedRoute] = []
    for position, (score, reference, entry_evidence) in enumerate(scored, start=1):
        ranked.append(
            RankedRoute(
                model_reference=reference,
                rank=position,
                score=score,
                evidence_source=entry_evidence.source,
                evidence_task_class=entry_evidence.task_class,
                evidence_cohort=entry_evidence.cohort,
                held_out_samples=entry_evidence.held_out_samples,
                metric_provenance=_provenance(entry_evidence),
            )
        )

    task_class = None if evidence is None else evidence.task_class
    cohort = None if evidence is None else evidence.cohort
    reason = _reason(evidence, len(ranked), len(unknown))
    document = cast(
        "dict[str, JsonValue]",
        {
            "strategy": strategy.model_dump(mode="json"),
            "task_class": task_class,
            "cohort": cohort,
            "evidence": [entry.model_dump(mode="json") for _, _, entry in scored],
            "eligible": references,
            "ranked": [route.model_dump(mode="json") for route in ranked],
            "unknown": unknown,
            "reason": reason,
        },
    )
    digest = canonical_json_digest(document, schema_version=EVIDENCE_SCHEMA_VERSION)
    return RoutingEvidenceResult(
        strategy_version=strategy.strategy_version,
        task_class=task_class,
        cohort=cohort,
        eligible_references=tuple(references),
        ranked=tuple(ranked),
        unknown=tuple(unknown),
        reason=reason,
        digest=digest,
    )


def rank_model_routes(
    *,
    policy: ModelRoutingPolicy,
    candidates: Iterable[ModelCatalogEntry],
    required_capabilities: frozenset[ModelCapability],
    is_local_by_provider: Mapping[str, bool],
    evidence: RoutingEvidence | None,
    strategy: RoutingStrategy,
    estimated_input_tokens: int | None = None,
    max_output_tokens: int | None = None,
    static_order: Sequence[str] | None = None,
) -> RoutingEvidenceResult:
    """Apply the existing eligibility filter, then rank the eligible models.

    Eligibility comes exclusively from :meth:`ModelRoutingPolicy.choose_automatic`;
    the ranker cannot widen it, and evidence for filtered models never appears
    in the result.
    """
    eligible = policy.choose_automatic(
        candidates,
        required_capabilities=required_capabilities,
        is_local_by_provider=dict(is_local_by_provider),
        estimated_input_tokens=estimated_input_tokens,
        max_output_tokens=max_output_tokens,
    )
    return rank_eligible_routes(
        eligible=eligible,
        evidence=evidence,
        strategy=strategy,
        static_order=static_order,
    )


def _comparable_evidence(
    reference: str,
    evidence: RoutingEvidence | None,
    strategy: RoutingStrategy,
) -> ModelTaskEvidence | None:
    if evidence is None:
        return None
    entry = evidence.for_model(reference)
    if entry is None or entry.cohort != evidence.cohort:
        return None
    if entry.held_out_samples < strategy.minimum_held_out_samples:
        return None
    if (
        entry.quality_score is None
        or entry.latency_p50_ms is None
        or entry.cost_usd_per_request is None
    ):
        return None
    return entry


def _utility(value: float, bounds: Bounds) -> float:
    clamped = min(max(value, bounds.lower), bounds.upper)
    return 1.0 - (clamped - bounds.lower) / (bounds.upper - bounds.lower)


def _complete_metrics(entry: ModelTaskEvidence) -> tuple[float, float, float]:
    quality = entry.quality_score
    latency = entry.latency_p50_ms
    cost = entry.cost_usd_per_request
    if quality is None or latency is None or cost is None:
        raise ValueError(f"incomplete evidence for {entry.model_reference!r} cannot be scored")
    return quality, latency, cost


def _score(entry: ModelTaskEvidence, strategy: RoutingStrategy) -> float:
    quality, latency, cost = _complete_metrics(entry)
    weights = strategy.weights
    total = (
        weights.quality * quality
        + weights.cost * _utility(cost, strategy.cost_bounds_usd)
        + weights.latency * _utility(latency, strategy.latency_bounds_ms)
    )
    return round(total, 12)


def _provenance(entry: ModelTaskEvidence) -> tuple[str, ...]:
    quality, latency, cost = _complete_metrics(entry)
    success = entry.success_fraction
    return (
        f"source={entry.source.value}",
        f"cohort={entry.cohort}",
        f"held_out={entry.held_out_samples}",
        f"successes={entry.observed_successes}",
        f"success_fraction={'unknown' if success is None else format(success, '.3f')}",
        f"provenance={entry.provenance}",
        f"quality={quality:.3f}",
        f"latency_ms={latency:.3f}",
        f"cost_usd={cost:.6f}",
    )


def _reason(evidence: RoutingEvidence | None, ranked: int, unknown: int) -> str:
    if evidence is None:
        return "no routing evidence; static preference order"
    if ranked == 0:
        return (
            f"no comparable held-out evidence for task class {evidence.task_class!r}; "
            "static preference order"
        )
    return (
        f"ranked {ranked} model(s) from cohort {evidence.cohort!r} "
        f"for task class {evidence.task_class!r}; {unknown} unknown"
    )
