"""Focused tests for P02 execution-slice admission in the agent loop.

These tests drive the real engine with injected, deterministic providers. No
network, filesystem or clock sampling is involved: every wait is an event the
test controls, so the ordering assertions are reproducible.
"""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import (
    AgentExecutionEngine,
    AgentRunConfig,
    AgentTerminationReason,
    CancellationToken,
)
from yantra.runtime.admission import (
    AdmissionLease,
    AdmissionRequest,
    AdmissionScheduler,
    ResourceVector,
)
from yantra.tools import ToolRegistry


def user_message(text: str) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def config_for(
    marker: str, *, timeout_seconds: float = 30.0, run_id: UUID | None = None
) -> AgentRunConfig:
    values: dict[str, object] = {
        "model": "test/model",
        "messages": (user_message(marker),),
        "timeout_seconds": timeout_seconds,
    }
    if run_id is not None:
        values["run_id"] = run_id
    return AgentRunConfig(**values)  # type: ignore[arg-type]


def principal_for(owner_id: UUID) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test-host",
        policy_ref="policy:test",
        trust_level=TrustLevel.STANDARD,
    )


def _marker(request: ModelRequest) -> str:
    for message in request.messages:
        for content in message.content:
            if isinstance(content, TextContent):
                return content.text
    raise AssertionError("request carried no user text")


class KeyedProvider:
    """Answer immediately, but suspend one chosen marker until released."""

    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True, cancellation=True)

    def __init__(self, *, blocked_marker: str | None = None) -> None:
        self.blocked_marker = blocked_marker
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[str] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        marker = _marker(request)
        self.calls.append(marker)
        if marker == self.blocked_marker:
            self.started.set()
            await self.release.wait()
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text=f"done {marker}"),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )


class RecordingScheduler(AdmissionScheduler):
    """Scheduler that keeps every admission attempt for assertions."""

    def __init__(self, capacity: ResourceVector) -> None:
        super().__init__(capacity)
        self.requests: list[AdmissionRequest] = []

    async def acquire(self, request: AdmissionRequest) -> AdmissionLease:
        self.requests.append(request)
        return await super().acquire(request)


def engine_with(
    provider: KeyedProvider,
    scheduler: AdmissionScheduler | None,
    *,
    principal: Principal | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        admission=scheduler,
        principal=principal,
    )


async def tick(rounds: int = 25) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_provider_wait_releases_the_only_execution_slot() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = KeyedProvider(blocked_marker="alpha")
    engine = engine_with(provider, scheduler)

    alpha = asyncio.create_task(engine.run(config_for("alpha")))
    await asyncio.wait_for(provider.started.wait(), timeout=5)

    # While alpha waits on the provider it must not hold the execution slot.
    waiting = await scheduler.snapshot()
    assert waiting.reserved.is_zero()
    assert waiting.active_leases == 0
    assert waiting.queued == 0

    beta = await asyncio.wait_for(engine.run(config_for("beta")), timeout=5)
    assert beta.state == RunState.COMPLETED
    assert beta.output == "done beta"
    assert provider.calls == ["alpha", "beta"]

    provider.release.set()
    settled = await asyncio.wait_for(alpha, timeout=5)
    assert settled.state == RunState.COMPLETED

    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0
    assert final.queued == 0


@pytest.mark.asyncio
async def test_parent_task_cancellation_after_grant_releases_the_lease() -> None:
    class CancellingScheduler(AdmissionScheduler):
        async def acquire(self, request: AdmissionRequest) -> AdmissionLease:
            lease = await super().acquire(request)
            asyncio.get_running_loop().call_soon(run.cancel)
            return lease

    scheduler = CancellingScheduler(ResourceVector(execution=1))
    engine = engine_with(KeyedProvider(), scheduler)
    run = asyncio.create_task(engine.run(config_for("alpha")))
    with pytest.raises(asyncio.CancelledError):
        await run
    state = await scheduler.snapshot()
    assert state.grants_total == 1
    assert state.active_leases == 0
    assert state.reserved.is_zero()


@pytest.mark.asyncio
async def test_admission_request_carries_the_trusted_host_principal() -> None:
    owner = uuid4()
    scheduler = RecordingScheduler(ResourceVector(execution=1))
    provider = KeyedProvider()
    engine = engine_with(provider, scheduler, principal=principal_for(owner))

    result = await engine.run(config_for("alpha"))

    assert result.state == RunState.COMPLETED
    # One admission for the opening slice and one to process the response.
    assert [request.owner_id for request in scheduler.requests] == [owner, owner]
    assert [request.task_id for request in scheduler.requests] == [result.run_id, result.run_id]
    assert scheduler.requests[0].demand == ResourceVector(execution=1)


@pytest.mark.asyncio
async def test_legacy_call_reuses_one_engine_local_principal() -> None:
    scheduler = RecordingScheduler(ResourceVector(execution=1))
    engine = engine_with(KeyedProvider(), scheduler)

    first = await engine.run(config_for("alpha"))
    second = await engine.run(config_for("beta"))

    assert first.state == RunState.COMPLETED
    assert second.state == RunState.COMPLETED
    owners = {request.owner_id for request in scheduler.requests}
    assert len(scheduler.requests) == 4
    assert len(owners) == 1


@pytest.mark.asyncio
async def test_trace_orders_lease_around_the_model_wait() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    result = await engine_with(KeyedProvider(), scheduler).run(config_for("alpha"))

    assert [entry.event for entry in result.trace] == [
        "run_queued",
        "execution_lease_acquired",
        "run_started",
        "model_waiting",
        "execution_lease_released",
        "execution_lease_acquired",
        "model_received",
        "model_response",
        "run_completed",
    ]


@pytest.mark.asyncio
async def test_queued_run_cancelled_before_grant_never_calls_provider() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    holder = uuid4()
    blocker = await scheduler.acquire(
        AdmissionRequest(
            task_id=holder,
            root_id=holder,
            owner_id=uuid4(),
            demand=ResourceVector(execution=1),
        )
    )
    provider = KeyedProvider()
    engine = engine_with(provider, scheduler)
    token = CancellationToken()

    run = asyncio.create_task(engine.run(config_for("gamma"), cancellation=token))
    await tick()
    queued = await scheduler.snapshot()
    assert queued.queued == 1
    assert queued.active_leases == 1

    token.cancel()
    result = await asyncio.wait_for(run, timeout=5)

    assert result.state == RunState.CANCELLED
    assert result.termination_reason == AgentTerminationReason.CANCELLED
    assert provider.calls == []

    after_cancel = await scheduler.snapshot()
    assert after_cancel.queued == 0
    assert after_cancel.active_leases == 1
    assert after_cancel.reserved == ResourceVector(execution=1)

    assert await blocker.release() is True
    freed = await scheduler.snapshot()
    assert freed.reserved.is_zero()
    assert freed.active_leases == 0
    assert freed.grants_total == 1
    assert freed.releases_total == 1


@pytest.mark.asyncio
async def test_queued_run_past_deadline_never_calls_provider_and_leaks_nothing() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    holder = uuid4()
    blocker = await scheduler.acquire(
        AdmissionRequest(
            task_id=holder,
            root_id=holder,
            owner_id=uuid4(),
            demand=ResourceVector(execution=1),
        )
    )
    provider = KeyedProvider()
    engine = engine_with(provider, scheduler)

    result = await asyncio.wait_for(
        engine.run(config_for("delta", timeout_seconds=0.05)), timeout=5
    )

    assert result.state == RunState.FAILED
    assert result.termination_reason == AgentTerminationReason.TIMEOUT
    assert result.error_code == "run_timeout"
    assert provider.calls == []

    snapshot = await scheduler.snapshot()
    assert snapshot.queued == 0
    assert snapshot.active_leases == 1
    assert snapshot.reserved == ResourceVector(execution=1)

    await blocker.release()


@pytest.mark.asyncio
async def test_await_rejects_elapsed_deadline_before_starting_the_operation() -> None:
    engine = engine_with(KeyedProvider(), None)
    started = False

    async def operation() -> None:
        nonlocal started
        started = True

    elapsed = asyncio.get_running_loop().time() - 1.0
    with pytest.raises(TimeoutError):
        await engine._await(operation, None, deadline=elapsed)  # pyright: ignore[reportPrivateUsage]
    assert started is False


@pytest.mark.asyncio
async def test_no_provider_call_after_the_run_deadline_elapses() -> None:
    provider = KeyedProvider(blocked_marker="epsilon")
    engine = engine_with(provider, AdmissionScheduler(ResourceVector(execution=1)))

    run = asyncio.create_task(engine.run(config_for("epsilon", timeout_seconds=0.05)))
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    # The blocked provider call is cancelled by the run deadline; a second
    # request must never start afterwards.
    result = await asyncio.wait_for(run, timeout=5)

    assert result.termination_reason == AgentTerminationReason.TIMEOUT
    assert provider.calls == ["epsilon"]
