"""Deterministic, evidence-guided routing over already eligible models (dream_build 6.3-6.5).

Every fixture is offline and frozen; no provider or network access is involved.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from yantra.core.contracts import ModelCapability, ProviderCapabilities
from yantra.core.errors import RoutingPolicyError
from yantra.providers.catalog import ModelCatalogEntry
from yantra.routing.evidence import (
    Bounds,
    EvidenceSource,
    ModelTaskEvidence,
    RoutingEvidence,
    RoutingEvidenceResult,
    RoutingStrategy,
    rank_eligible_routes,
    rank_model_routes,
)
from yantra.routing.policy import ModelRoutingPolicy


def entry(provider: str, model: str, *, tools: bool = True) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        provider_id=provider,
        model_id=model,
        capabilities=ProviderCapabilities(tool_calling=tools),
    )


ALPHA = entry("alpha", "fast")
BETA = entry("beta", "slow")
GAMMA = entry("gamma", "cheap")
TOOLLESS = entry("delta", "tool-less", tools=False)
CANDIDATES = (ALPHA, BETA, GAMMA, TOOLLESS)


def evidence_for(
    reference: str,
    *,
    quality: float | None = 0.9,
    latency: float | None = 200.0,
    cost: float | None = 0.002,
    held_out: int = 40,
    successes: int = 36,
    cohort: str = "cohort-a",
    task_class: str = "code-edit",
    source: EvidenceSource = EvidenceSource.OFFLINE_BENCHMARK,
) -> ModelTaskEvidence:
    return ModelTaskEvidence(
        model_reference=reference,
        task_class=task_class,
        cohort=cohort,
        source=source,
        provenance=f"fixture://{reference}/{cohort}",
        held_out_samples=held_out,
        observed_successes=successes,
        quality_score=quality,
        latency_p50_ms=latency,
        cost_usd_per_request=cost,
    )


def strategy(**overrides: object) -> RoutingStrategy:
    values: dict[str, object] = {
        "strategy_version": "2026-01-a",
        "latency_bounds_ms": Bounds(lower=100.0, upper=1000.0),
        "cost_bounds_usd": Bounds(lower=0.001, upper=0.01),
        "preference_order": ("beta/slow", "alpha/fast", "gamma/cheap"),
    }
    values.update(overrides)
    return RoutingStrategy(**values)  # type: ignore[arg-type]


def evidence(
    *entries: ModelTaskEvidence,
    cohort: str = "cohort-a",
    task_class: str = "code-edit",
) -> RoutingEvidence:
    return RoutingEvidence(task_class=task_class, cohort=cohort, entries=entries)


def policy_for(candidates: tuple[ModelCatalogEntry, ...] = CANDIDATES) -> ModelRoutingPolicy:
    return ModelRoutingPolicy(
        approved_providers=frozenset(entry.provider_id for entry in candidates),
        automatic_enabled=True,
        automatic_model_order=tuple(entry.reference for entry in candidates),
    ).approve()


def rank(
    *entries: ModelTaskEvidence,
    candidates: tuple[ModelCatalogEntry, ...] = CANDIDATES,
    config: RoutingStrategy | None = None,
    required: frozenset[ModelCapability] = frozenset({ModelCapability.TOOL_CALLING}),
) -> RoutingEvidenceResult:
    return rank_model_routes(
        policy=policy_for(candidates),
        candidates=candidates,
        required_capabilities=required,
        is_local_by_provider={},
        evidence=evidence(*entries),
        strategy=config or strategy(),
    )


def test_repeated_runs_produce_identical_rank_and_digest() -> None:
    entries = (
        evidence_for("alpha/fast"),
        evidence_for("beta/slow"),
        evidence_for("gamma/cheap", quality=0.55, latency=900.0, cost=0.009),
    )
    first = rank(*entries)
    second = rank(*entries)

    assert first.ordered_references == ("beta/slow", "alpha/fast", "gamma/cheap")
    assert first.ordered_references == second.ordered_references
    assert first.digest == second.digest
    assert [route.score for route in first.ranked] == [route.score for route in second.ranked]


def test_tied_scores_follow_configured_preference_order() -> None:
    result = rank(evidence_for("alpha/fast"), evidence_for("beta/slow"))

    assert tuple(route.model_reference for route in result.ranked) == ("beta/slow", "alpha/fast")
    assert result.unknown == ("gamma/cheap",)
    scores = [route.score for route in result.ranked]
    assert scores[0] == scores[1]
    assert scores[0] is not None


def test_tied_scores_fall_back_to_model_reference_without_preference() -> None:
    result = rank_eligible_routes(
        eligible=(ALPHA, BETA, GAMMA),
        evidence=evidence(
            evidence_for("alpha/fast"),
            evidence_for("beta/slow"),
            evidence_for("gamma/cheap"),
        ),
        strategy=strategy(preference_order=()),
    )

    assert result.ordered_references == ("alpha/fast", "beta/slow", "gamma/cheap")


def test_insufficient_or_missing_evidence_is_unknown_and_follows_static_order() -> None:
    result = rank(
        evidence_for("alpha/fast", held_out=5, successes=5),
        evidence_for("gamma/cheap", held_out=0, successes=0),
        evidence_for("beta/slow", quality=None),
    )

    assert result.ranked == ()
    assert result.unknown == ("beta/slow", "alpha/fast", "gamma/cheap")
    assert result.ordered_references == result.unknown


def test_missing_evidence_snapshot_uses_static_order_without_scores() -> None:
    result = rank_model_routes(
        policy=policy_for(),
        candidates=CANDIDATES,
        required_capabilities=frozenset({ModelCapability.TOOL_CALLING}),
        is_local_by_provider={},
        evidence=None,
        strategy=strategy(),
    )

    assert result.ranked == ()
    assert result.unknown == ("beta/slow", "alpha/fast", "gamma/cheap")
    assert result.reason.startswith("no routing evidence")


def test_evidence_for_ineligible_model_never_enters_result_or_selection() -> None:
    eligible_evidence = evidence_for("alpha/fast", quality=0.4)
    result = rank(
        eligible_evidence,
        evidence_for("delta/tool-less", quality=1.0, latency=100.0, cost=0.001),
    )

    assert "delta/tool-less" not in result.ordered_references
    assert "delta/tool-less" not in result.unknown
    assert result.ranked[0].model_reference == "alpha/fast"
    assert set(result.ordered_references) == {"alpha/fast", "beta/slow", "gamma/cheap"}
    assert result.digest == rank(eligible_evidence).digest


def test_cohort_mismatch_is_unknown_rather_than_scored() -> None:
    result = rank(
        evidence_for("alpha/fast", cohort="cohort-b"),
        evidence_for("beta/slow", cohort="cohort-a"),
    )

    assert result.ordered_references == ("beta/slow", "alpha/fast", "gamma/cheap")
    assert result.unknown == ("alpha/fast", "gamma/cheap")


def test_extreme_values_clip_to_fixed_bounds() -> None:
    clipped = rank_eligible_routes(
        eligible=(ALPHA, BETA),
        evidence=evidence(
            evidence_for("alpha/fast", latency=50_000.0, cost=0.0001),
            evidence_for("beta/slow", latency=100.0, cost=0.01),
        ),
        strategy=strategy(preference_order=()),
    )

    assert clipped.ordered_references == ("alpha/fast", "beta/slow")
    alpha, beta = clipped.ranked
    assert alpha.score is not None and beta.score is not None
    assert alpha.score > beta.score


def test_ranker_does_not_grant_policy_approval() -> None:
    unapproved = ModelRoutingPolicy(
        approved_providers=frozenset({"alpha", "beta", "gamma", "delta"}),
        automatic_enabled=True,
        automatic_model_order=tuple(entry.reference for entry in CANDIDATES),
    )

    with pytest.raises(RoutingPolicyError):
        rank_model_routes(
            policy=unapproved,
            candidates=CANDIDATES,
            required_capabilities=frozenset({ModelCapability.TOOL_CALLING}),
            is_local_by_provider={},
            evidence=evidence(evidence_for("alpha/fast")),
            strategy=strategy(),
        )


def test_strategy_version_and_provenance_are_preserved() -> None:
    result = rank(evidence_for("alpha/fast"), config=strategy(strategy_version="2026-02-b"))

    assert result.strategy_version == "2026-02-b"
    assert result.task_class == "code-edit"
    assert result.cohort == "cohort-a"
    (route,) = result.ranked
    assert route.model_reference == "alpha/fast"
    assert route.evidence_source is EvidenceSource.OFFLINE_BENCHMARK
    assert route.metric_provenance == (
        "source=offline_benchmark",
        "cohort=cohort-a",
        "held_out=40",
        "successes=36",
        "success_fraction=0.900",
        "provenance=fixture://alpha/fast/cohort-a",
        "quality=0.900",
        "latency_ms=200.000",
        "cost_usd=0.002000",
    )


def test_duplicate_evidence_is_rejected() -> None:
    duplicate = evidence_for("alpha/fast")

    with pytest.raises(ValidationError):
        evidence(duplicate, duplicate)


def test_evidence_for_another_task_class_is_rejected() -> None:
    with pytest.raises(ValidationError):
        evidence(evidence_for("alpha/fast", task_class="summarize"))


def test_malformed_evidence_and_strategy_are_rejected() -> None:
    with pytest.raises(ValidationError):
        evidence_for("alpha/fast", held_out=10, successes=11)
    with pytest.raises(ValidationError):
        evidence_for("alpha/fast", quality=1.5)
    with pytest.raises(ValidationError):
        Bounds(lower=10.0, upper=10.0)
    with pytest.raises(ValidationError):
        strategy(preference_order=("alpha/fast", "alpha/fast"))
    with pytest.raises(ValidationError):
        strategy(strategy_version="")
