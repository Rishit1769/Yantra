"""P02 tests: lazy provider activation through the registry, gateway and engine.

Everything is deterministic and offline. The factory, closer and admission contexts are
instrumented doubles, so the assertions cover single-flight creation, exactly-one startup
reservation, lease release on cancellation and host-owned shutdown.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import ProviderError, UnsupportedCapabilityError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState
from yantra.providers.base import (
    FinishReason,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
)
from yantra.providers.gateway import ModelGateway
from yantra.providers.lazy import LazyProviderAdapter, build_resource_key
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.runtime.resources import ResourceKey, ResourceState
from yantra.tools import ToolRegistry

PROVIDER_ID = "lazy-test"
CAPABILITIES = ProviderCapabilities(
    tool_calling=True,
    streaming=True,
    token_usage=True,
    cancellation=True,
)
KEY = ResourceKey(
    account_ref="account-ref-opaque",
    trust_domain="local",
    transport="https",
    config_version="cfg-1",
)


def user_message(text: str) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def request_for(text: str = "hello") -> ModelRequest:
    return ModelRequest(model_id=f"{PROVIDER_ID}/model", messages=(user_message(text),))


class Gate:
    """Instrumented async context manager counting entries and exits."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0
        self.active = 0
        self.peak = 0

    def __call__(self) -> Gate:
        return self

    async def __aenter__(self) -> None:
        self.active += 1
        self.entered += 1
        self.peak = max(self.peak, self.active)

    async def __aexit__(self, *_: object) -> None:
        self.active -= 1
        self.exited += 1


class ScriptedProvider:
    """Deterministic provider that can block inside a stream until released."""

    def __init__(self, provider_id: str = PROVIDER_ID) -> None:
        self.provider_id = provider_id
        self.capabilities = CAPABILITIES
        self.completions: list[str] = []
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.completions.append(request.request_id.hex)
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="lazy answer"),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.RESPONSE_STARTED,
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
        )
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.TEXT_DELTA,
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            text_delta="lazy",
        )
        self.blocked.set()
        await self.release.wait()
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.RESPONSE_COMPLETED,
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            finish_reason=FinishReason.STOP,
        )


class Factory:
    """Records creations and optionally holds the first one until released."""

    def __init__(
        self,
        *,
        provider_id: str = PROVIDER_ID,
        gate: asyncio.Event | None = None,
        impostor_first: bool = False,
    ) -> None:
        self.provider_id = provider_id
        self.gate = gate
        self.impostor_first = impostor_first
        self.calls = 0
        self.started = asyncio.Event()
        self.created: list[ScriptedProvider] = []

    async def __call__(self, key: ResourceKey) -> ScriptedProvider:
        assert key == KEY
        self.calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        identity = "impostor" if self.impostor_first and self.calls == 1 else self.provider_id
        provider = ScriptedProvider(provider_id=identity)
        self.created.append(provider)
        return provider


class Closer:
    """Records every closed provider instance."""

    def __init__(self) -> None:
        self.calls = 0
        self.closed: list[ScriptedProvider] = []

    async def __call__(self, provider: ScriptedProvider) -> None:
        self.calls += 1
        self.closed.append(provider)


async def test_one_slot_suffices_for_initialization_and_one_request() -> None:
    admission = asyncio.Semaphore(1)
    adapter = LazyProviderAdapter(
        provider_id=PROVIDER_ID,
        capabilities=CAPABILITIES,
        key=KEY,
        factory=Factory(),
        close=Closer(),
        admission=lambda: admission,
    )
    async with asyncio.timeout(1):
        response = await adapter.complete(request_for())
    assert response.provider_id == PROVIDER_ID
    await adapter.shutdown()


def make_adapter(
    *,
    factory: Factory | None = None,
    closer: Closer | None = None,
    admission: Gate | None = None,
    capacity: Gate | None = None,
    retry_cooldown: float = 5.0,
    capabilities: ProviderCapabilities = CAPABILITIES,
) -> tuple[LazyProviderAdapter, Factory, Closer, Gate, Gate]:
    factory = factory or Factory()
    closer = closer or Closer()
    admission = admission or Gate()
    capacity = capacity or Gate()
    adapter = LazyProviderAdapter(
        provider_id=PROVIDER_ID,
        capabilities=capabilities,
        key=KEY,
        factory=factory,
        close=closer,
        admission=admission,
        capacity=capacity,
        retry_cooldown=retry_cooldown,
    )
    return adapter, factory, closer, admission, capacity


async def tick(rounds: int = 25) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_registry_exposes_capabilities_before_activation() -> None:
    adapter, factory, closer, _, _ = make_adapter()
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)

    assert registry.get(PROVIDER_ID).capabilities is CAPABILITIES
    assert adapter.provider_id == PROVIDER_ID
    assert factory.calls == 0
    assert adapter.snapshot() == {}
    assert closer.calls == 0

    gateway = ModelGateway(registry)
    response = await gateway.complete(request_for())
    assert response.response.message.content[0] == TextContent(text="lazy answer")
    assert factory.calls == 1
    assert adapter.snapshot() == {KEY: ResourceState.READY}


@pytest.mark.asyncio
async def test_concurrent_gateway_calls_share_one_creation_and_one_reservation() -> None:
    gate = asyncio.Event()
    factory = Factory(gate=gate)
    admission = Gate()
    capacity = Gate()
    adapter, factory, closer, admission, capacity = make_adapter(
        factory=factory,
        admission=admission,
        capacity=capacity,
    )
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)
    gateway = ModelGateway(registry)

    calls = [asyncio.create_task(gateway.complete(request_for(f"m{index}"))) for index in range(3)]
    await asyncio.wait_for(factory.started.wait(), timeout=5)
    await tick()
    assert capacity.entered == 1  # one startup reservation while the factory is pending
    gate.set()
    results = await asyncio.wait_for(asyncio.gather(*calls), timeout=5)

    assert len(results) == 3
    assert factory.calls == 1
    assert len(factory.created) == 1
    assert capacity.entered == 1
    assert capacity.exited == 1
    assert admission.entered == 3
    assert admission.exited == 3
    assert len(factory.created[0].completions) == 3
    assert closer.calls == 0
    assert adapter.snapshot() == {KEY: ResourceState.READY}


@pytest.mark.asyncio
async def test_unused_provider_stays_uninitialized_and_shuts_down_cleanly() -> None:
    adapter, factory, closer, _, _ = make_adapter()

    assert adapter.capabilities is CAPABILITIES
    assert factory.calls == 0
    report = await adapter.shutdown()
    assert report.closed == ()
    assert report.unresolved == ()
    assert report.cancelled_initializations == 0
    assert closer.calls == 0
    assert adapter.closed is True


@pytest.mark.asyncio
async def test_identity_mismatch_closes_output_and_never_caches_it() -> None:
    factory = Factory(impostor_first=True)
    adapter, factory, closer, _, _ = make_adapter(factory=factory, retry_cooldown=0.0)

    with pytest.raises(ProviderError) as failure:
        await adapter.complete(request_for())
    assert "lazy provider resource is unavailable" in str(failure.value)
    assert "impostor" not in str(failure.value)
    assert closer.calls == 1
    assert closer.closed[0] is factory.created[0]
    assert ResourceState.READY not in set(adapter.snapshot().values())

    response = await adapter.complete(request_for())
    assert response.provider_id == PROVIDER_ID
    assert factory.calls == 2
    assert factory.created[1].completions
    assert closer.calls == 1
    assert adapter.snapshot() == {KEY: ResourceState.READY}


@pytest.mark.asyncio
async def test_stream_cancellation_releases_the_lease() -> None:
    adapter, factory, closer, _, _ = make_adapter()
    events = adapter.stream(request_for())
    assert (await events.__anext__()).event_type is ModelStreamEventType.RESPONSE_STARTED
    assert (await events.__anext__()).event_type is ModelStreamEventType.TEXT_DELTA

    pending = asyncio.create_task(events.__anext__())
    await asyncio.wait_for(factory.created[0].blocked.wait(), timeout=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    report = await adapter.shutdown()
    assert report.closed == (KEY,)
    assert report.unresolved == ()
    assert closer.calls == 1
    assert adapter.snapshot() == {}


@pytest.mark.asyncio
async def test_gateway_stream_delegates_and_releases_its_lease() -> None:
    adapter, factory, closer, _, _ = make_adapter()
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)
    gateway = ModelGateway(registry)

    stream = gateway.stream(request_for())
    first = await stream.__anext__()
    assert first.event_type is ModelStreamEventType.RESPONSE_STARTED
    factory.created[0].release.set()
    kinds = [first.event_type]
    async for event in stream:
        kinds.append(event.event_type)

    assert kinds == [
        ModelStreamEventType.RESPONSE_STARTED,
        ModelStreamEventType.TEXT_DELTA,
        ModelStreamEventType.RESPONSE_COMPLETED,
    ]
    report = await adapter.shutdown()
    assert report.closed == (KEY,)
    assert report.unresolved == ()
    assert closer.calls == 1


@pytest.mark.asyncio
async def test_undeclared_streaming_is_rejected_without_activation() -> None:
    plain = ProviderCapabilities(tool_calling=True, streaming=False)
    adapter, factory, _, _, _ = make_adapter(capabilities=plain)

    with pytest.raises(UnsupportedCapabilityError):
        await adapter.stream(request_for()).__anext__()
    assert factory.calls == 0


@pytest.mark.asyncio
async def test_normal_engine_run_activates_once_and_releases() -> None:
    adapter, factory, closer, _, _ = make_adapter()
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)
    engine = AgentExecutionEngine(ModelGateway(registry), ToolRegistry())
    config = AgentRunConfig(
        model=f"{PROVIDER_ID}/model",
        messages=(user_message("engine"),),
        timeout_seconds=30.0,
        run_id=uuid4(),
    )

    result = await asyncio.wait_for(engine.run(config), timeout=10)
    assert result.state == RunState.COMPLETED
    assert result.output == "lazy answer"
    assert factory.calls == 1
    assert len(factory.created[0].completions) == 1

    report = await adapter.shutdown()
    assert report.closed == (KEY,)
    assert report.unresolved == ()
    assert closer.calls == 1


def test_resource_key_fields_are_bounded() -> None:
    oversized = "x" * 129
    with pytest.raises(ValueError):
        build_resource_key(
            account_ref=oversized,
            trust_domain="local",
            transport="https",
            config_version="cfg-1",
        )
    assert (
        build_resource_key(
            account_ref="account-ref-opaque",
            trust_domain="local",
            transport="https",
            config_version="cfg-1",
        )
        == KEY
    )
