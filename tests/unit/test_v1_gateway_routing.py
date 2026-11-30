"""Gateway integration of the approved evidence ranker (dream_build 6.1-6.5).

Every fixture is offline: a mocked catalog, capability metadata and one mocked
completion response. No credentials or network access are involved.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from yantra.core.contracts import ModelCapability, ProviderCapabilities
from yantra.core.errors import ProviderError, RoutingPolicyError, UnsupportedCapabilityError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.observability.gateway_events import GatewayEvent
from yantra.providers.base import ModelRequest, ModelResponse
from yantra.providers.catalog import ModelCatalogEntry
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.routing.evidence import (
    Bounds,
    EvidenceSource,
    ModelTaskEvidence,
    RoutingEvidence,
    RoutingStrategy,
    rank_eligible_routes,
    strategy_digest,
)
from yantra.routing.policy import ModelRoutingPolicy

PROVIDER = "route-mock"

FAST = ModelCatalogEntry(
    provider_id=PROVIDER,
    model_id="fast",
    capabilities=ProviderCapabilities(tool_calling=True),
    context_window_tokens=128_000,
    max_output_tokens=4_096,
)
SLOW = ModelCatalogEntry(
    provider_id=PROVIDER,
    model_id="slow",
    capabilities=ProviderCapabilities(tool_calling=True),
    context_window_tokens=128_000,
    max_output_tokens=4_096,
)
TOOL_LESS = ModelCatalogEntry(
    provider_id=PROVIDER,
    model_id="tool-less",
    capabilities=ProviderCapabilities(tool_calling=False),
    context_window_tokens=128_000,
    max_output_tokens=4_096,
)
MODELS = (SLOW, FAST, TOOL_LESS)
STATIC_ORDER = tuple(entry.reference for entry in MODELS)


def user_message() -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text="hello"),))


def evidence_entry(
    reference: str,
    *,
    quality: float,
    latency: float,
    cost: float,
    held_out: int = 40,
    successes: int = 36,
) -> ModelTaskEvidence:
    return ModelTaskEvidence(
        model_reference=reference,
        task_class="code-edit",
        cohort="cohort-a",
        source=EvidenceSource.OFFLINE_BENCHMARK,
        provenance=f"fixture://{reference}/cohort-a",
        held_out_samples=held_out,
        observed_successes=successes,
        quality_score=quality,
        latency_p50_ms=latency,
        cost_usd_per_request=cost,
    )


def frozen_evidence() -> RoutingEvidence:
    """FAST beats the static-first SLOW; TOOL_LESS would outscore both."""
    return RoutingEvidence(
        task_class="code-edit",
        cohort="cohort-a",
        entries=(
            evidence_entry(f"{PROVIDER}/fast", quality=0.95, latency=200.0, cost=0.002),
            evidence_entry(f"{PROVIDER}/slow", quality=0.60, latency=300.0, cost=0.003),
            evidence_entry(
                f"{PROVIDER}/tool-less",
                quality=0.99,
                latency=100.0,
                cost=0.001,
                successes=40,
            ),
        ),
    )


def strategy(version: str = "2026-05-a") -> RoutingStrategy:
    return RoutingStrategy(
        strategy_version=version,
        latency_bounds_ms=Bounds(lower=100.0, upper=1000.0),
        cost_bounds_usd=Bounds(lower=0.001, upper=0.01),
    )


def approved_policy(*, bound: RoutingStrategy | None = None) -> ModelRoutingPolicy:
    return ModelRoutingPolicy(
        approved_providers=frozenset({PROVIDER}),
        automatic_enabled=True,
        automatic_model_order=STATIC_ORDER,
        strategy_digest=None if bound is None else strategy_digest(bound),
    ).approve()


class RoutingMock(MockProvider):
    """Mocked catalog plus one deterministic completion."""

    def __init__(self, responses: tuple[ModelResponse | ProviderError, ...] = ()) -> None:
        super().__init__(responses, provider_id=PROVIDER)
        self.models = MODELS
        self.discovery_calls = 0

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        self.discovery_calls += 1
        return self.models


def build(
    *,
    policy: ModelRoutingPolicy,
    request: ModelRequest,
    evidence: RoutingEvidence | None = None,
    config: RoutingStrategy | None = None,
    events: list[GatewayEvent] | None = None,
) -> tuple[ModelGateway, RoutingMock]:
    provider = RoutingMock(
        (MockProvider.text_response(request, "mocked answer", provider_id=PROVIDER),)
    )
    registry = ProviderRegistry()
    registry.register(provider)
    gateway = ModelGateway(
        registry,
        routing_policy=policy,
        routing_strategy=config,
        routing_evidence=evidence,
        event_handler=None if events is None else events.append,
    )
    return gateway, provider


def auto_request(*, required: frozenset[ModelCapability] = frozenset()) -> ModelRequest:
    return ModelRequest(
        request_id=uuid4(),
        model_id="unused",
        messages=(user_message(),),
        required_capabilities=required,
    )


async def test_approved_strategy_ranks_evidence_before_static_order() -> None:
    config = strategy()
    request = auto_request(required=frozenset({ModelCapability.TOOL_CALLING}))
    events: list[GatewayEvent] = []
    gateway, provider = build(
        policy=approved_policy(bound=config),
        request=request,
        evidence=frozen_evidence(),
        config=config,
        events=events,
    )

    result = await gateway.complete(request, model="auto")

    assert result.selected_model == f"{PROVIDER}/fast"
    assert result.routing_decision.strategy_version == "2026-05-a"
    assert result.routing_decision.strategy_digest == strategy_digest(config)
    assert result.routing_decision.reason.startswith("evidence-ranked")
    assert provider.requests[0].model_id == "fast"
    assert all("fixture://" not in (event.reason or "") for event in events)
    assert all("cohort-a" not in (event.reason or "") for event in events)


async def test_high_scoring_incompatible_model_is_never_selected() -> None:
    config = strategy()
    request = auto_request(required=frozenset({ModelCapability.TOOL_CALLING}))
    gateway, provider = build(
        policy=approved_policy(bound=config),
        request=request,
        evidence=frozen_evidence(),
        config=config,
    )

    # Without the capability filter the incompatible model would rank first.
    unconstrained = rank_eligible_routes(
        eligible=MODELS,
        evidence=frozen_evidence(),
        strategy=config,
    )
    assert unconstrained.ordered_references[0] == f"{PROVIDER}/tool-less"

    result = await gateway.complete(request, model="auto")

    assert result.selected_model == f"{PROVIDER}/fast"
    assert all(entry.model_id != "tool-less" for entry in provider.requests)


async def test_stale_strategy_digest_rejects_before_any_invocation() -> None:
    approved = strategy(version="2026-05-a")
    stale = strategy(version="2026-05-b")
    provider = RoutingMock()
    registry = ProviderRegistry()
    registry.register(provider)

    with pytest.raises(RoutingPolicyError, match="strategy"):
        ModelGateway(
            registry,
            routing_policy=approved_policy(bound=approved),
            routing_strategy=stale,
        )
    assert provider.requests == ()


async def test_policy_rebinding_after_construction_rejects_before_invoke() -> None:
    config = strategy()
    request = auto_request()
    gateway, provider = build(
        policy=approved_policy(bound=config),
        request=request,
        evidence=frozen_evidence(),
        config=config,
    )
    gateway.routing_policy = approved_policy()

    with pytest.raises(RoutingPolicyError, match="does not bind"):
        await gateway.complete(request, model="auto")
    assert provider.requests == ()


async def test_unapproved_policy_rejects_strategy_and_evidence() -> None:
    config = strategy()
    unapproved = ModelRoutingPolicy(
        automatic_enabled=True,
        automatic_model_order=STATIC_ORDER,
        strategy_digest=strategy_digest(config),
    )
    registry = ProviderRegistry()
    registry.register(RoutingMock())

    with pytest.raises(RoutingPolicyError, match="approval"):
        ModelGateway(registry, routing_policy=unapproved, routing_strategy=config)
    with pytest.raises(RoutingPolicyError, match="requires an approved routing strategy"):
        ModelGateway(registry, routing_policy=approved_policy(), routing_evidence=frozen_evidence())


async def test_missing_comparable_evidence_uses_configured_static_order() -> None:
    config = strategy()
    request = auto_request()
    gateway, provider = build(
        policy=approved_policy(bound=config),
        request=request,
        evidence=None,
        config=config,
    )

    result = await gateway.complete(request, model="auto")

    assert result.selected_model == f"{PROVIDER}/slow"
    assert result.routing_decision.strategy_version == "2026-05-a"
    assert "static order" in result.routing_decision.reason
    assert provider.requests[0].model_id == "slow"


async def test_insufficient_evidence_falls_back_to_static_order() -> None:
    config = strategy()
    request = auto_request()
    thin = RoutingEvidence(
        task_class="code-edit",
        cohort="cohort-a",
        entries=(
            evidence_entry(
                f"{PROVIDER}/fast",
                quality=0.99,
                latency=100.0,
                cost=0.001,
                held_out=3,
                successes=3,
            ),
        ),
    )
    gateway, _ = build(
        policy=approved_policy(bound=config),
        request=request,
        evidence=thin,
        config=config,
    )

    result = await gateway.complete(request, model="auto")

    assert result.selected_model == f"{PROVIDER}/slow"


def test_legacy_exact_approval_fingerprint_is_unchanged() -> None:
    legacy = ModelRoutingPolicy(
        approved_providers=frozenset({"alpha", "beta"}),
        approved_models=frozenset({"alpha/fast", "beta/slow"}),
        automatic_enabled=True,
        automatic_model_order=("beta/slow", "alpha/fast"),
    ).approve()

    assert legacy.approval_digest == (
        "e8541ac6d0990c32088abaa6151da928fabf4681750cec2f72342ab775e58382"
    )
    assert legacy.strategy_digest is None

    bound = legacy.model_copy(update={"strategy_digest": strategy_digest(strategy())})
    assert bound.approval_fingerprint() != legacy.approval_fingerprint()
    assert not bound.optional_routing_approved
    assert bound.approve().optional_routing_approved


def test_known_token_limit_violations_are_excluded() -> None:
    small_context = FAST.model_copy(
        update={"model_id": "small-context", "context_window_tokens": 1_000}
    )
    small_output = FAST.model_copy(update={"model_id": "small-output", "max_output_tokens": 64})
    unknown_limits = ModelCatalogEntry(
        provider_id=PROVIDER,
        model_id="unknown-limits",
        capabilities=ProviderCapabilities(tool_calling=True),
    )
    policy = ModelRoutingPolicy(
        approved_providers=frozenset({PROVIDER}),
        automatic_enabled=True,
        automatic_model_order=tuple(
            entry.reference for entry in (small_context, small_output, unknown_limits, FAST)
        ),
    ).approve()

    eligible = policy.choose_automatic(
        (small_context, small_output, unknown_limits, FAST),
        required_capabilities=frozenset({ModelCapability.TOOL_CALLING}),
        is_local_by_provider={},
        estimated_input_tokens=900,
        max_output_tokens=200,
    )

    assert [entry.model_id for entry in eligible] == ["unknown-limits", "fast"]


async def test_manual_route_rejects_known_context_overflow_before_invocation() -> None:
    request = auto_request().model_copy(update={"estimated_input_tokens": 1_001})
    gateway, provider = build(policy=approved_policy(), request=request)
    provider.models = (FAST.model_copy(update={"context_window_tokens": 1_000}),)
    await gateway.catalog.list_models(PROVIDER)
    with pytest.raises(UnsupportedCapabilityError, match="known token limits"):
        await gateway.complete(request, model=FAST.reference)
    assert provider.requests == ()
