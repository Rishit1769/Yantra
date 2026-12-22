"""Provider unavailability never reroutes to another provider without policy."""

from __future__ import annotations

import pytest

from yantra.core.errors import ProviderUnavailableError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.providers.base import ModelRequest
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.routing.policy import ModelRoutingPolicy


def _request() -> ModelRequest:
    return ModelRequest(
        model_id="model-a",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
    )


async def test_provider_unavailable_does_not_fall_back_without_policy() -> None:
    request = _request()
    primary = MockProvider(
        [ProviderUnavailableError("offline", provider_id="alpha", retryable=True)],
        provider_id="alpha",
    )
    fallback = MockProvider(
        [MockProvider.text_response(request, "must not be called", provider_id="beta")],
        provider_id="beta",
    )
    registry = ProviderRegistry()
    registry.register(primary)
    registry.register(fallback)
    gateway = ModelGateway(
        registry,
        routing_policy=ModelRoutingPolicy().approve(),
    )

    with pytest.raises(ProviderUnavailableError):
        await gateway.complete(request, model="alpha/model-a")

    assert len(primary.requests) == 1
    assert fallback.requests == ()
    assert fallback.remaining_responses == 1


async def test_unapproved_fallback_chain_is_not_used_when_primary_is_unavailable() -> None:
    request = _request()
    primary = MockProvider(
        [ProviderUnavailableError("offline", provider_id="alpha", retryable=True)],
        provider_id="alpha",
    )
    fallback = MockProvider(
        [MockProvider.text_response(request, "must not be called", provider_id="beta")],
        provider_id="beta",
    )
    registry = ProviderRegistry()
    registry.register(primary)
    registry.register(fallback)
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        fallback_chain=("beta/model-b",),
    )
    # Deliberately not approved: optional routing requires exact policy approval.
    gateway = ModelGateway(registry, routing_policy=policy)

    with pytest.raises(Exception) as excinfo:
        await gateway.complete(request, model="alpha/model-a")
    assert excinfo.value.__class__.__name__ in {
        "RoutingPolicyError",
        "ProviderUnavailableError",
    }
    assert fallback.requests == ()
    assert len(primary.requests) <= 1
