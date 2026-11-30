"""Gateway use of provider attempt admission and token/cost reservation (5.5-5.6).

Every provider call is mocked and every wait is event-driven, so the suite is
offline, deterministic and free of live credentials or paid inference.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from decimal import Decimal
from time import monotonic
from typing import cast
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import (
    ConfigurationError,
    ProviderError,
    ProviderProtocolError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.providers.attempt_budget import (
    AttemptBudgetConfig,
    AttemptBudgetReservation,
    AttemptBudgetUnestimableError,
    AttemptSettlement,
    ProviderAttemptBudget,
    UnknownSettlementReason,
)
from yantra.providers.attempt_gate import (
    AttemptGateConfig,
    AttemptOutcome,
    ProviderAttemptGate,
    ProviderEndpointKey,
)
from yantra.providers.base import (
    FinishReason,
    GenerationSettings,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
)
from yantra.providers.catalog import ModelCatalog, ModelCatalogEntry, ModelPricing
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.providers.retries import RetryPolicy
from yantra.routing.policy import ModelRoutingPolicy

REQUEST_ID: UUID = uuid4()


def request(
    model: str = "model-a",
    *,
    estimated_input_tokens: int | None = 4,
    max_output_tokens: int | None = 8,
    timeout_seconds: float = 30.0,
) -> ModelRequest:
    return ModelRequest(
        request_id=REQUEST_ID,
        model_id=model,
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
        generation=GenerationSettings(max_output_tokens=max_output_tokens),
        estimated_input_tokens=estimated_input_tokens,
        timeout_seconds=timeout_seconds,
    )


def usage(*, input_tokens: int = 2, output_tokens: int = 1) -> TokenUsage:
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


def text_response(model_request: ModelRequest, *, provider_id: str) -> ModelResponse:
    return MockProvider.text_response(
        model_request, "answer", provider_id=provider_id, usage=usage()
    )


def gate(**overrides: object) -> ProviderAttemptGate:
    settings: dict[str, object] = {"global_capacity": 8, "per_key_capacity": 4}
    settings.update(overrides)
    return ProviderAttemptGate(AttemptGateConfig(**settings))  # type: ignore[arg-type]


def budget(**overrides: object) -> ProviderAttemptBudget:
    settings: dict[str, object] = {"global_token_limit": 1_000, "account_token_limit": 500}
    settings.update(overrides)
    return ProviderAttemptBudget(AttemptBudgetConfig(**settings))  # type: ignore[arg-type]


def key(provider_id: str, *, account: str = "acct-alpha") -> ProviderEndpointKey:
    return ProviderEndpointKey(provider_id, "api-v1", account)


class ControlledProvider:
    """Deterministic adapter double that can hold a call open under test control."""

    def __init__(
        self,
        provider_id: str,
        *,
        responses: Sequence[ModelResponse | ProviderError] = (),
        models: Sequence[ModelCatalogEntry] = (),
        gated: bool = False,
        stream_script: Callable[[ModelRequest], AsyncIterator[ModelStreamEvent]] | None = None,
    ) -> None:
        self._provider_id = provider_id
        self._responses = list(responses)
        self._models = tuple(models)
        self._gated = gated
        self._stream_script = stream_script
        self.calls = 0
        self.stream_calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.stream_closed = False

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            tool_calling=True,
            structured_output=True,
            token_usage=True,
            cancellation=True,
            streaming=bool(self._stream_script),
        )

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        return self._models

    async def complete(self, model_request: ModelRequest) -> ModelResponse:
        self.calls += 1
        if self._gated:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.started.set()
            try:
                await self.release.wait()
            finally:
                self.in_flight -= 1
        outcome = self._responses.pop(0)
        if isinstance(outcome, ProviderError):
            raise outcome.clone()
        return outcome

    async def stream(self, model_request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        self.stream_calls += 1
        if self._stream_script is None:
            raise AssertionError("this provider double has no stream script")
        try:
            async for event in self._stream_script(model_request):
                yield event
        finally:
            self.stream_closed = True


def event(
    event_type: ModelStreamEventType,
    model_request: ModelRequest,
    *,
    provider_id: str,
    text_delta: str | None = None,
    usage_event: TokenUsage | None = None,
) -> ModelStreamEvent:
    return ModelStreamEvent(
        event_type=event_type,
        request_id=model_request.request_id,
        provider_id=provider_id,
        model_id=model_request.model_id,
        text_delta=text_delta,
        usage=usage_event,
        finish_reason=(
            FinishReason.STOP if event_type is ModelStreamEventType.RESPONSE_COMPLETED else None
        ),
    )


def gateway_for(
    *providers: ControlledProvider,
    attempt_gate: ProviderAttemptGate | None = None,
    attempt_budget: ProviderAttemptBudget | None = None,
    attempt_keys: dict[str, ProviderEndpointKey] | None = None,
    catalog: ModelCatalog | None = None,
    policy: ModelRoutingPolicy | None = None,
    retry_policy: RetryPolicy | None = None,
) -> ModelGateway:
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return ModelGateway(
        registry,
        catalog=catalog,
        routing_policy=policy or ModelRoutingPolicy(),
        retry_policy=retry_policy,
        attempt_gate=attempt_gate,
        attempt_budget=attempt_budget,
        attempt_keys=attempt_keys,
    )


async def wait_for_pending(attempt_gate: ProviderAttemptGate, expected: int) -> None:
    for _ in range(500):
        if (await attempt_gate.snapshot()).pending == expected:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"gate never reported {expected} pending attempt(s)")


# -- configuration gate -------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_endpoint_key_is_rejected_before_provider_invocation() -> None:
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")]
    )
    gateway = gateway_for(provider, attempt_gate=gate(), attempt_keys={})

    with pytest.raises(ConfigurationError, match="attempt endpoint key"):
        await gateway.complete(request(), model="primary/model-a")

    assert provider.calls == 0


@pytest.mark.asyncio
async def test_mismatched_endpoint_key_is_rejected_before_provider_invocation() -> None:
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")]
    )
    gateway = gateway_for(
        provider,
        attempt_gate=gate(),
        attempt_keys={"primary": key("secondary")},
    )

    with pytest.raises(ConfigurationError, match="does not match"):
        await gateway.complete(request(), model="primary/model-a")

    assert provider.calls == 0


def test_configured_admission_requires_a_key_mapping() -> None:
    registry = ProviderRegistry()
    with pytest.raises(ConfigurationError, match="key mapping"):
        ModelGateway(registry, attempt_gate=gate())


# -- admission capacity -------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_same_key_attempts_are_serialized_by_the_gate() -> None:
    provider = ControlledProvider(
        "primary",
        responses=[
            text_response(request(), provider_id="primary"),
            text_response(request(), provider_id="primary"),
        ],
        gated=True,
    )
    attempt_gate = gate(per_key_capacity=1)
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_keys={"primary": key("primary")},
    )

    first = asyncio.create_task(gateway.complete(request(), model="primary/model-a"))
    await provider.started.wait()
    second = asyncio.create_task(gateway.complete(request(), model="primary/model-a"))
    await wait_for_pending(attempt_gate, 1)

    assert provider.calls == 1
    assert (await attempt_gate.snapshot()).in_flight == 1

    provider.release.set()
    await asyncio.gather(first, second)

    snapshot = await attempt_gate.snapshot()
    assert provider.max_in_flight == 1
    assert snapshot.in_flight == 0
    assert snapshot.attempts_started_total == 2
    assert snapshot.attempts_settled_total == 2


@pytest.mark.asyncio
async def test_distinct_accounts_are_admitted_independently() -> None:
    alpha = ControlledProvider(
        "alpha", responses=[text_response(request(), provider_id="alpha")], gated=True
    )
    beta = ControlledProvider(
        "beta", responses=[text_response(request(), provider_id="beta")], gated=True
    )
    attempt_gate = gate(per_key_capacity=1)
    gateway = gateway_for(
        alpha,
        beta,
        attempt_gate=attempt_gate,
        attempt_keys={
            "alpha": key("alpha", account="acct-1"),
            "beta": key("beta", account="acct-2"),
        },
    )

    first = asyncio.create_task(gateway.complete(request(), model="alpha/model-a"))
    second = asyncio.create_task(gateway.complete(request(), model="beta/model-a"))
    await asyncio.gather(alpha.started.wait(), beta.started.wait())

    assert (await attempt_gate.snapshot()).in_flight == 2

    alpha.release.set()
    beta.release.set()
    await asyncio.gather(first, second)
    assert (await attempt_gate.snapshot()).in_flight == 0


# -- budget reservation -------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_budget_rejects_before_provider_dispatch() -> None:
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")]
    )
    attempt_gate = gate()
    ledger = budget()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
    )

    with pytest.raises(AttemptBudgetUnestimableError):
        await gateway.complete(request(estimated_input_tokens=None), model="primary/model-a")

    assert provider.calls == 0
    assert (await attempt_gate.snapshot()).in_flight == 0
    snapshot = await ledger.snapshot()
    assert snapshot.unestimable_rejections_total == 1
    assert snapshot.in_flight == 0


@pytest.mark.asyncio
async def test_preflight_reserves_estimated_tokens_and_catalog_maximum_cost() -> None:
    model_request = request()
    entry = ModelCatalogEntry(
        provider_id="primary",
        model_id="model-a",
        pricing=ModelPricing(
            input_usd_per_million=Decimal("1"), output_usd_per_million=Decimal("2")
        ),
    )
    provider = ControlledProvider(
        "primary",
        responses=[text_response(model_request, provider_id="primary")],
        models=[entry],
        gated=True,
    )
    registry = ProviderRegistry()
    registry.register(provider)
    catalog = ModelCatalog(registry)
    await catalog.list_models("primary")
    ledger = budget(account_token_limit=None, global_cost_limit_usd=Decimal("1"))
    attempt_gate = gate()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
        catalog=catalog,
    )

    task = asyncio.create_task(gateway.complete(model_request, model="primary/model-a"))
    await provider.started.wait()

    snapshot = await ledger.snapshot()
    assert snapshot.reserved_tokens == 12
    assert snapshot.reserved_cost_usd == Decimal("0.00002")

    provider.release.set()
    await task

    settled = await ledger.snapshot()
    assert settled.reserved_tokens == 0
    assert settled.observed_tokens == 3


@pytest.mark.asyncio
async def test_retry_attempts_are_separate_reservations() -> None:
    provider = ControlledProvider(
        "primary",
        responses=[
            ProviderUnavailableError("temporary", provider_id="primary", retryable=True),
            text_response(request(), provider_id="primary"),
        ],
    )
    attempt_gate = gate()
    ledger = budget()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
        policy=ModelRoutingPolicy(max_attempts_per_provider=2).approve(),
        retry_policy=RetryPolicy(max_attempts=2, base_delay_seconds=0.4, max_delay_seconds=0.4),
    )

    task = asyncio.create_task(gateway.complete(request(), model="primary/model-a"))
    while provider.calls < 1:
        await asyncio.sleep(0)
    # The failed attempt is settled before the retry sleeps.
    await asyncio.sleep(0.05)
    assert (await attempt_gate.snapshot()).in_flight == 0
    assert not task.done()

    result = await task

    assert result.response.message.content[0].text == "answer"
    gate_snapshot = await attempt_gate.snapshot()
    assert gate_snapshot.attempts_started_total == 2
    assert gate_snapshot.outcomes[AttemptOutcome.TRANSIENT_FAILURE] == 1
    assert gate_snapshot.outcomes[AttemptOutcome.SUCCESS] == 1
    ledger_snapshot = await ledger.snapshot()
    assert ledger_snapshot.settlements_total == 1
    assert ledger_snapshot.released_pre_dispatch_total == 1
    assert ledger_snapshot.observed_tokens == 3


@pytest.mark.asyncio
async def test_fallback_is_a_separate_reservation() -> None:
    primary = ControlledProvider(
        "primary",
        responses=[ProviderUnavailableError("down", provider_id="primary", retryable=True)],
    )
    fallback = ControlledProvider(
        "fallback", responses=[text_response(request("model-b"), provider_id="fallback")]
    )
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        approved_models=frozenset({"primary/model-a", "fallback/model-b"}),
        fallback_chain=("fallback/model-b",),
    ).approve()
    attempt_gate = gate()
    ledger = budget()
    gateway = gateway_for(
        primary,
        fallback,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={
            "primary": key("primary", account="acct-alpha"),
            "fallback": key("fallback", account="acct-beta"),
        },
        policy=policy,
    )

    result = await gateway.complete(request(), model="primary/model-a")

    assert result.selected_model == "fallback/model-b"
    assert (await attempt_gate.snapshot()).attempts_started_total == 2
    assert primary.calls == 1
    assert fallback.calls == 1
    ledger_snapshot = await ledger.snapshot()
    accounts = {account.provider_id: account for account in ledger_snapshot.accounts}
    assert accounts["primary"].released_pre_dispatch == 1
    assert accounts["primary"].spent_tokens == 0
    assert accounts["fallback"].observed_tokens == 3


# -- ambiguous lifetime -------------------------------------------------------


@pytest.mark.asyncio
async def test_deadline_after_dispatch_retains_conservative_exposure() -> None:
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")], gated=True
    )
    ledger = budget()
    attempt_gate = gate()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
    )

    with pytest.raises(ProviderTimeoutError):
        await gateway.complete(request(timeout_seconds=0.05), model="primary/model-a")

    snapshot = await ledger.snapshot()
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.spent_tokens == 12
    assert snapshot.observed_tokens == 0
    assert snapshot.retained_tokens == 12
    assert (await attempt_gate.snapshot()).in_flight == 0


@pytest.mark.asyncio
async def test_caller_cancellation_after_dispatch_retains_conservative_exposure() -> None:
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")], gated=True
    )
    ledger = budget()
    attempt_gate = gate()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
    )

    task = asyncio.create_task(gateway.complete(request(), model="primary/model-a"))
    await provider.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    snapshot = await ledger.snapshot()
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.spent_tokens == 12
    assert (await attempt_gate.snapshot()).in_flight == 0


@pytest.mark.asyncio
async def test_repeated_cancellation_cannot_leak_attempt_counters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started_settlement = asyncio.Event()
    release_settlement = asyncio.Event()
    settle_unknown = AttemptBudgetReservation.settle_unknown

    async def delayed_settlement(
        reservation: AttemptBudgetReservation, reason: UnknownSettlementReason
    ) -> AttemptSettlement:
        started_settlement.set()
        await release_settlement.wait()
        return await settle_unknown(reservation, reason)

    monkeypatch.setattr(AttemptBudgetReservation, "settle_unknown", delayed_settlement)
    provider = ControlledProvider(
        "primary", responses=[text_response(request(), provider_id="primary")], gated=True
    )
    ledger = budget()
    attempt_gate = gate()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
    )

    task = asyncio.create_task(gateway.complete(request(), model="primary/model-a"))
    try:
        await asyncio.wait_for(provider.started.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(started_settlement.wait(), timeout=1)
        task.cancel()
    finally:
        release_settlement.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (await ledger.snapshot()).in_flight == 0
    assert (await attempt_gate.snapshot()).in_flight == 0
    assert (await ledger.snapshot()).retained_tokens == 12


# -- streaming ----------------------------------------------------------------


def streaming_gateway(
    provider: ControlledProvider,
    *,
    attempt_gate: ProviderAttemptGate | None = None,
    ledger: ProviderAttemptBudget | None = None,
    timeout_seconds: float = 30.0,
) -> ModelGateway:
    return gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={provider.provider_id: key(provider.provider_id)},
    )


@pytest.mark.asyncio
async def test_stream_settles_observed_usage_and_reported_cost() -> None:
    model_request = request(timeout_seconds=30.0)
    observed = TokenUsage(
        input_tokens=2,
        output_tokens=1,
        total_tokens=3,
        provider_reported_cost_usd=Decimal("0.0002"),
    )

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(ModelStreamEventType.USAGE, req, provider_id="primary", usage_event=observed)
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget()
    attempt_gate = gate()
    events = [
        item
        async for item in streaming_gateway(
            provider, attempt_gate=attempt_gate, ledger=ledger
        ).stream(model_request, model="primary/model-a")
    ]

    assert events[-1].event_type is ModelStreamEventType.RESPONSE_COMPLETED
    snapshot = await ledger.snapshot()
    assert snapshot.observed_tokens == 3
    assert snapshot.observed_cost_usd == Decimal("0.0002")
    assert snapshot.unknown_settlements_total == 0
    gate_snapshot = await attempt_gate.snapshot()
    assert gate_snapshot.in_flight == 0
    assert gate_snapshot.outcomes[AttemptOutcome.SUCCESS] == 1


@pytest.mark.asyncio
async def test_stream_without_usage_keeps_conservative_exposure() -> None:
    model_request = request()

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget()
    async for _ in streaming_gateway(provider, ledger=ledger).stream(
        model_request, model="primary/model-a"
    ):
        pass

    snapshot = await ledger.snapshot()
    assert snapshot.observed_tokens == 0
    assert snapshot.spent_tokens == 12
    assert snapshot.retained_tokens == 12
    assert snapshot.unknown_settlements_total == 1


@pytest.mark.asyncio
async def test_stream_early_close_releases_attempt_and_retains_exposure() -> None:
    model_request = request()

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(
            ModelStreamEventType.TEXT_DELTA, req, provider_id="primary", text_delta="partial"
        )
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget(account_token_limit=None)
    attempt_gate = gate()
    stream = streaming_gateway(provider, attempt_gate=attempt_gate, ledger=ledger).stream(
        model_request, model="primary/model-a"
    )

    assert (await stream.__anext__()).event_type is ModelStreamEventType.RESPONSE_STARTED
    assert (await stream.__anext__()).text_delta == "partial"
    await cast(AsyncIterator[ModelStreamEvent], stream).aclose()

    assert provider.stream_closed
    snapshot = await ledger.snapshot()
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.spent_tokens == 12
    assert snapshot.observed_tokens == 0
    assert (await attempt_gate.snapshot()).in_flight == 0


@pytest.mark.asyncio
async def test_stream_deadline_is_enforced_while_the_provider_stalls() -> None:
    model_request = request(timeout_seconds=0.05)

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        await asyncio.sleep(10)
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget(account_token_limit=None)
    attempt_gate = gate()
    started_at = monotonic()
    with pytest.raises(ProviderTimeoutError):
        async for _ in streaming_gateway(provider, attempt_gate=attempt_gate, ledger=ledger).stream(
            model_request, model="primary/model-a"
        ):
            pass

    assert monotonic() - started_at < 5
    snapshot = await ledger.snapshot()
    assert snapshot.unknown_settlements_total == 1
    assert snapshot.spent_tokens == 12
    assert (await attempt_gate.snapshot()).in_flight == 0


@pytest.mark.asyncio
async def test_stream_deadline_does_not_time_out_consumer_code_between_yields() -> None:
    model_request = request(timeout_seconds=0.05)

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    stream = streaming_gateway(provider).stream(model_request, model="primary/model-a")

    assert (await stream.__anext__()).event_type is ModelStreamEventType.RESPONSE_STARTED
    await asyncio.sleep(0.1)
    with pytest.raises(ProviderTimeoutError):
        await stream.__anext__()

    assert provider.stream_closed


@pytest.mark.asyncio
async def test_retry_after_is_shared_by_requests_using_the_same_account() -> None:
    provider = ControlledProvider(
        "primary",
        responses=[
            ProviderRateLimitError("throttled", provider_id="primary", retry_after_seconds=600),
            text_response(request(), provider_id="primary"),
        ],
    )
    attempt_gate = gate()
    ledger = budget()
    gateway = gateway_for(
        provider,
        attempt_gate=attempt_gate,
        attempt_budget=ledger,
        attempt_keys={"primary": key("primary")},
    )
    with pytest.raises(ProviderRateLimitError):
        await gateway.complete(request(), model="primary/model-a")
    with pytest.raises(ProviderRateLimitError) as stopped:
        await gateway.complete(request(), model="primary/model-a")

    assert stopped.value.retry_after_seconds is not None
    assert stopped.value.retry_after_seconds > 590
    assert provider.calls == 1
    assert (await ledger.snapshot()).released_pre_dispatch_total == 1


@pytest.mark.asyncio
async def test_malformed_provider_response_retains_possible_exposure() -> None:
    provider = ControlledProvider(
        "primary", responses=[ProviderProtocolError("malformed response", provider_id="primary")]
    )
    ledger = budget()
    gateway = gateway_for(provider, attempt_budget=ledger, attempt_keys={"primary": key("primary")})
    with pytest.raises(ProviderProtocolError) as caught:
        await gateway.complete(request(), model="primary/model-a")

    assert caught.value.accepted
    snapshot = await ledger.snapshot()
    assert snapshot.retained_tokens == 12
    assert snapshot.in_flight == 0


@pytest.mark.asyncio
async def test_stream_terminal_settles_before_the_consumer_requests_another_event() -> None:
    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget()
    attempt_gate = gate()
    items = streaming_gateway(provider, attempt_gate=attempt_gate, ledger=ledger).stream(
        request(), model="primary/model-a"
    )
    try:
        await anext(items)
        assert (await anext(items)).event_type is ModelStreamEventType.RESPONSE_COMPLETED
        assert (await ledger.snapshot()).in_flight == 0
        assert (await attempt_gate.snapshot()).outcomes[AttemptOutcome.SUCCESS] == 1
    finally:
        await cast("AsyncGenerator[ModelStreamEvent, None]", items).aclose()


@pytest.mark.asyncio
async def test_stream_close_preserves_usage_already_reported() -> None:
    observed = TokenUsage(
        input_tokens=2,
        output_tokens=1,
        total_tokens=3,
        provider_reported_cost_usd=Decimal("0.0002"),
    )

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="primary")
        yield event(ModelStreamEventType.USAGE, req, provider_id="primary", usage_event=observed)
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, provider_id="primary")

    provider = ControlledProvider("primary", stream_script=script)
    ledger = budget()
    items = streaming_gateway(provider, ledger=ledger).stream(request(), model="primary/model-a")
    await anext(items)
    await anext(items)
    await cast("AsyncGenerator[ModelStreamEvent, None]", items).aclose()

    snapshot = await ledger.snapshot()
    assert snapshot.observed_tokens == 3
    assert snapshot.observed_cost_usd == Decimal("0.0002")
    assert snapshot.in_flight == 0
