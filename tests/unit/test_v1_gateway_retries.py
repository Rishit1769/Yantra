"""Retry deadline, Retry-After, and ambiguous-acceptance semantics for the model gateway."""

import asyncio
import math
from collections.abc import Sequence
from uuid import UUID

import pytest

from yantra.core.errors import (
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.observability.gateway_events import GatewayEvent, GatewayEventType
from yantra.providers.base import ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.providers.retries import RetryPolicy
from yantra.routing.policy import ModelRoutingPolicy


def user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def registry_with(*providers: MockProvider) -> ProviderRegistry:
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return registry


def retry_policy(**overrides: object) -> RetryPolicy:
    values: dict[str, object] = {
        "max_attempts": 2,
        "base_delay_seconds": 0.0,
        "max_delay_seconds": 0.0,
    }
    values.update(overrides)
    return RetryPolicy(**values)  # type: ignore[arg-type]


class DelayedMockProvider(MockProvider):
    """Mock provider that consumes wall-clock time before each attempt."""

    def __init__(
        self,
        responses: Sequence[ModelResponse | ProviderError],
        *,
        delay: float,
        provider_id: str = "retry-mock",
    ) -> None:
        super().__init__(responses, provider_id=provider_id)
        self.delay = delay
        self.started = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.started += 1
        await asyncio.sleep(self.delay)
        return await super().complete(request)


def collect_events() -> tuple[list[GatewayEvent], object]:
    events: list[GatewayEvent] = []

    def handler(event: GatewayEvent) -> None:
        events.append(event)

    return events, handler


@pytest.mark.asyncio
async def test_server_retry_after_is_a_minimum_not_truncated_by_local_cap() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),), timeout_seconds=5)
    provider = MockProvider(
        [
            ProviderRateLimitError("throttled", provider_id="retry-mock", retry_after_seconds=0.15),
            MockProvider.text_response(request, "recovered", provider_id="retry-mock"),
        ],
        provider_id="retry-mock",
    )
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        # The local cap is far below the server's Retry-After and must not shorten it.
        retry_policy=retry_policy(base_delay_seconds=0.01, max_delay_seconds=0.02),
    )
    loop = asyncio.get_running_loop()

    started = loop.time()
    result = await gateway.complete(request, model="retry-mock/model-a")
    elapsed = loop.time() - started

    assert result.response.message.content[0].text == "recovered"
    assert len(provider.requests) == 2
    assert elapsed >= 0.15


@pytest.mark.asyncio
async def test_retry_after_beyond_remaining_deadline_is_not_retried() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),), timeout_seconds=0.05)
    provider = MockProvider(
        [
            ProviderRateLimitError("throttled", provider_id="retry-mock", retry_after_seconds=5.0),
            MockProvider.text_response(request, "must not be consumed", provider_id="retry-mock"),
        ],
        provider_id="retry-mock",
    )
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(),
    )
    loop = asyncio.get_running_loop()

    started = loop.time()
    with pytest.raises(ProviderRateLimitError, match="throttled"):
        await gateway.complete(request, model="retry-mock/model-a")

    assert loop.time() - started < 0.5
    assert len(provider.requests) == 1
    assert provider.remaining_responses == 1


@pytest.mark.asyncio
async def test_elapsed_attempt_time_prevents_second_callback() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),), timeout_seconds=0.02)
    provider = DelayedMockProvider(
        [
            ProviderUnavailableError("slow outage", provider_id="retry-mock", retryable=True),
            MockProvider.text_response(request, "must not be consumed", provider_id="retry-mock"),
        ],
        delay=0.05,
    )
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(),
    )

    with pytest.raises(ProviderTimeoutError, match="gateway request exceeded its deadline"):
        await gateway.complete(request, model="retry-mock/model-a")

    assert provider.started == 1
    assert provider.requests == ()


@pytest.mark.asyncio
async def test_attempts_record_unique_invocations_with_shared_request_correlation() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),))
    provider = MockProvider(
        [
            ProviderUnavailableError("temporary outage", provider_id="retry-mock", retryable=True),
            MockProvider.text_response(request, "recovered", provider_id="retry-mock"),
        ],
        provider_id="retry-mock",
    )
    events, handler = collect_events()
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(),
        event_handler=handler,  # type: ignore[arg-type]
    )

    await gateway.complete(request, model="retry-mock/model-a")

    attempt_events = [
        event
        for event in events
        if event.event_type in (GatewayEventType.REQUEST_STARTED, GatewayEventType.RETRY)
    ]
    assert [event.attempt for event in attempt_events] == [1, 2]
    invocations = [event.invocation_id for event in attempt_events]
    assert all(isinstance(invocation, UUID) for invocation in invocations)
    assert len(set(invocations)) == 2
    assert {event.request_id for event in attempt_events} == {request.request_id}
    completed = next(
        event for event in events if event.event_type is GatewayEventType.REQUEST_COMPLETED
    )
    assert completed.invocation_id == invocations[-1]
    assert completed.request_id == request.request_id


@pytest.mark.asyncio
async def test_ambiguous_timeout_is_not_retried_by_default() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),))
    provider = MockProvider(
        [
            ProviderTimeoutError(
                "deadline after submission", provider_id="retry-mock", retryable=True
            ),
            MockProvider.text_response(request, "must not be consumed", provider_id="retry-mock"),
        ],
        provider_id="retry-mock",
    )
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(),
    )

    with pytest.raises(ProviderTimeoutError, match="deadline after submission"):
        await gateway.complete(request, model="retry-mock/model-a")

    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_ambiguous_timeout_retries_only_when_explicitly_authorized() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),))
    provider = MockProvider(
        [
            ProviderTimeoutError(
                "deadline after submission", provider_id="retry-mock", retryable=True
            ),
            MockProvider.text_response(request, "recovered", provider_id="retry-mock"),
        ],
        provider_id="retry-mock",
    )
    events, handler = collect_events()
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(retry_accepted=True),
        event_handler=handler,  # type: ignore[arg-type]
    )

    result = await gateway.complete(request, model="retry-mock/model-a")

    assert result.response.message.content[0].text == "recovered"
    assert len(provider.requests) == 2
    invocations = {
        event.invocation_id
        for event in events
        if event.event_type in (GatewayEventType.REQUEST_STARTED, GatewayEventType.RETRY)
    }
    assert len(invocations) == 2


@pytest.mark.asyncio
async def test_retry_policy_rejects_non_finite_or_negative_delays() -> None:
    for value in (math.inf, math.nan, -0.1):
        with pytest.raises(ValueError, match="finite"):
            RetryPolicy(base_delay_seconds=value)
        with pytest.raises(ValueError, match="finite"):
            RetryPolicy(max_delay_seconds=value)


@pytest.mark.asyncio
async def test_attempt_timeout_is_clamped_to_remaining_deadline() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),), timeout_seconds=0.4)
    provider = DelayedMockProvider(
        [
            ProviderUnavailableError("temporary outage", provider_id="retry-mock", retryable=True),
            MockProvider.text_response(request, "recovered", provider_id="retry-mock"),
        ],
        delay=0.02,
    )
    gateway = ModelGateway(
        registry_with(provider),
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=retry_policy(base_delay_seconds=0.02, max_delay_seconds=0.02),
    )

    await gateway.complete(request, model="retry-mock/model-a")

    assert len(provider.requests) == 2
    first, second = provider.requests
    # (start + 0.4) - start can round a hair above 0.4 when the clock has not ticked.
    assert 0 < first.timeout_seconds <= 0.4 + 1e-9
    assert 0 < second.timeout_seconds < first.timeout_seconds


@pytest.mark.asyncio
async def test_fallback_is_skipped_when_deadline_is_exhausted() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),), timeout_seconds=0.02)
    primary = DelayedMockProvider(
        [ProviderUnavailableError("primary outage", provider_id="primary", retryable=True)],
        delay=0.05,
        provider_id="primary",
    )
    fallback = MockProvider(
        [MockProvider.text_response(request, "must not be consumed", provider_id="fallback")],
        provider_id="fallback",
    )
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        approved_models=frozenset({"primary/model-a", "fallback/model-b"}),
        fallback_chain=("fallback/model-b",),
    ).approve()
    gateway = ModelGateway(registry_with(primary, fallback), routing_policy=policy)

    with pytest.raises(ProviderTimeoutError, match="gateway request exceeded its deadline"):
        await gateway.complete(request, model="primary/model-a")

    assert primary.started == 1
    assert primary.requests == ()
    assert fallback.requests == ()
    assert fallback.remaining_responses == 1


async def test_ambiguous_transport_failure_does_not_fallback() -> None:
    request = ModelRequest(model_id="model-a", messages=(user_message(),))
    primary = MockProvider(
        [ProviderUnavailableError("acceptance unknown", accepted=True, retryable=True)],
        provider_id="primary",
    )
    fallback = MockProvider(
        [MockProvider.text_response(request, "must not be consumed", provider_id="fallback")],
        provider_id="fallback",
    )
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        fallback_chain=("fallback/model-b",),
    ).approve()
    gateway = ModelGateway(registry_with(primary, fallback), routing_policy=policy)
    with pytest.raises(ProviderUnavailableError, match="acceptance unknown"):
        await gateway.complete(request, model="primary/model-a")
    assert fallback.requests == ()
