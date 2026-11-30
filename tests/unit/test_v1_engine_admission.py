"""Focused tests for P02 execution-slice admission in the agent loop.

These tests drive the real engine with injected, deterministic providers. No
network, filesystem or clock sampling is involved: every wait is an event the
test controls, so the ordering assertions are reproducible.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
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
    AdmissionSnapshot,
    ResourceVector,
)
from yantra.runtime.host_capacity import (
    HostCapacityController,
    HostCapacityPolicy,
    HostCapacitySnapshot,
    HostSample,
    MemoryPressure,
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
    host_capacity: HostCapacityController | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        admission=scheduler,
        principal=principal,
        host_capacity=host_capacity,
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
        "run_ready",
        "execution_lease_acquired",
        "run_started",
        "model_waiting",
        "execution_lease_released",
        "model_settled",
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

    assert result.state == RunState.DEADLINE_EXCEEDED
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


MIB = 1024 * 1024
GIB = 1024 * MIB


class CapacityRecordingProvider(KeyedProvider):
    """Provider that captures the scheduler's effective capacity at dispatch."""

    def __init__(self, scheduler: AdmissionScheduler) -> None:
        super().__init__()
        self.scheduler = scheduler
        self.seen_capacity: list[int] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.seen_capacity.append(self.scheduler.capacity.execution)
        return await super().complete(request)


class InjectedSampler:
    """Deterministic sampler; a stored exception simulates a probe failure."""

    def __init__(self, state: HostSample | Exception) -> None:
        self.state = state
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


class ControllableSampler:
    """Sampler whose pressure evidence the test changes between ticks."""

    def __init__(self) -> None:
        self.pressure = MemoryPressure.NORMAL
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        return HostSample(
            total_memory_bytes=8 * GIB,
            available_memory_bytes=6 * GIB,
            cpu_count=2,
            disk_free_bytes=100 * GIB,
            pressure=self.pressure,
        )


class GatedSampler:
    """Sampler that blocks its worker thread until the test releases it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.gate = threading.Event()
        self.calls = 0

    def sample(self) -> HostSample:
        self.calls += 1
        self.started.set()
        if not self.gate.wait(10):
            raise RuntimeError("gated sampler was never released")
        return HostSample(
            total_memory_bytes=8 * GIB,
            available_memory_bytes=6 * GIB,
            cpu_count=1,
            disk_free_bytes=100 * GIB,
            pressure=MemoryPressure.NORMAL,
        )


def healthy_sample(cpu_count: int = 2) -> HostSample:
    return HostSample(
        total_memory_bytes=8 * GIB,
        available_memory_bytes=6 * GIB,
        cpu_count=cpu_count,
        disk_free_bytes=100 * GIB,
        pressure=MemoryPressure.NORMAL,
    )


async def wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate():
        if loop.time() >= end:
            raise AssertionError("condition was not reached before the test deadline")
        await asyncio.sleep(0.005)


async def wait_for_scheduler(
    scheduler: AdmissionScheduler,
    predicate: Callable[[AdmissionSnapshot], bool],
    *,
    timeout: float = 5.0,
) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not predicate(await scheduler.snapshot()):
        if loop.time() >= end:
            raise AssertionError("scheduler condition was not reached before the deadline")
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_injected_capacity_is_applied_before_the_first_provider_effect() -> None:
    sampler = InjectedSampler(healthy_sample(cpu_count=2))
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=60.0)
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=8))
    provider = CapacityRecordingProvider(scheduler)
    engine = engine_with(provider, scheduler, host_capacity=controller)

    result = await engine.run(config_for("alpha"))

    assert result.state == RunState.COMPLETED
    # The initial host snapshot replaced the host-supplied eight slots before
    # the provider callback saw the scheduler.
    assert provider.seen_capacity == [2]
    assert result.trace[0].event == "run_ready"
    snapshot = await scheduler.snapshot()
    assert snapshot.capacity.execution == 2
    assert sampler.calls >= 1


@pytest.mark.asyncio
async def test_sampling_failure_falls_back_to_a_single_light_slot() -> None:
    sampler = InjectedSampler(RuntimeError("probe unavailable"))
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=60.0)
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=4))
    provider = CapacityRecordingProvider(scheduler)
    engine = engine_with(provider, scheduler, host_capacity=controller)

    result = await engine.run(config_for("alpha"))

    assert result.state == RunState.COMPLETED
    assert provider.seen_capacity == [1]
    snapshot = await scheduler.snapshot()
    assert snapshot.capacity == ResourceVector(execution=1)
    assert controller.last_sample_error == "RuntimeError"
    diagnostics = engine.host_capacity_diagnostics
    assert diagnostics is not None
    assert diagnostics["source"] == "sample_error"
    assert diagnostics["sample_count"] == sampler.calls
    assert "probe unavailable" not in repr(diagnostics)


@pytest.mark.asyncio
async def test_capacity_saturation_refresh_never_reclaims_an_existing_lease() -> None:
    sampler = ControllableSampler()
    controller = HostCapacityController(
        sampler=sampler,
        policy=HostCapacityPolicy(
            sample_interval_seconds=0.01,
            recovery_ratio=0.79,
            recovery_hold_seconds=0.0,
        ),
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=2))
    holder = uuid4()
    blocker = await scheduler.acquire(
        AdmissionRequest(
            task_id=holder,
            root_id=holder,
            owner_id=uuid4(),
            demand=ResourceVector(execution=1),
        )
    )
    provider = KeyedProvider(blocked_marker="alpha")
    engine = engine_with(provider, scheduler, host_capacity=controller)

    run = asyncio.create_task(engine.run(config_for("alpha")))
    await asyncio.wait_for(provider.started.wait(), timeout=5)

    sampler.pressure = MemoryPressure.CRITICAL
    await wait_until(
        lambda: controller.pressure is MemoryPressure.CRITICAL and scheduler.capacity.execution == 0
    )

    saturated = await scheduler.snapshot()
    assert saturated.active_leases == 1
    assert saturated.reserved == ResourceVector(execution=1)
    assert blocker.released is False

    sampler.pressure = MemoryPressure.NORMAL
    await wait_until(lambda: scheduler.capacity.execution >= 1)
    provider.release.set()
    settled = await asyncio.wait_for(run, timeout=5)
    assert settled.state == RunState.COMPLETED

    assert blocker.released is False
    assert await blocker.release() is True
    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0


@pytest.mark.asyncio
async def test_deadline_interrupts_the_caller_wait_but_not_the_shared_probe() -> None:
    sampler = GatedSampler()
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=60.0)
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = KeyedProvider()
    engine = engine_with(provider, scheduler, host_capacity=controller)

    result = await asyncio.wait_for(
        engine.run(config_for("alpha", timeout_seconds=0.03)), timeout=5
    )

    assert result.state == RunState.DEADLINE_EXCEEDED
    assert result.termination_reason == AgentTerminationReason.TIMEOUT
    assert provider.calls == []
    assert sampler.calls == 1
    assert sampler.started.is_set()

    # The caller's deadline ended its wait, but the single OS probe is still the
    # shared in-flight sample: a later refresh reuses it instead of re-probing.
    sampler.gate.set()
    snapshot = await asyncio.wait_for(controller.refresh(scheduler), timeout=5)
    assert sampler.calls == 1
    assert controller.sample_count == 1
    assert snapshot.capacity.execution == 1
    assert provider.calls == []


@pytest.mark.asyncio
async def test_external_cancellation_returns_without_waiting_for_the_probe() -> None:
    sampler = GatedSampler()
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=60.0)
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = KeyedProvider()
    engine = engine_with(provider, scheduler, host_capacity=controller)

    run = asyncio.create_task(engine.run(config_for("alpha")))
    await wait_until(sampler.started.is_set)
    loop = asyncio.get_running_loop()
    cancelled_at = loop.time()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=0.5)

    assert loop.time() - cancelled_at < 0.5
    assert provider.calls == []
    assert engine._maintenance_task is None  # pyright: ignore[reportPrivateUsage]

    sampler.gate.set()
    await asyncio.wait_for(controller.refresh(scheduler), timeout=5)
    assert sampler.calls == 1


@pytest.mark.asyncio
async def test_cancelled_run_does_not_start_a_provider_effect() -> None:
    sampler = InjectedSampler(healthy_sample(cpu_count=1))
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=60.0)
    )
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
    engine = engine_with(provider, scheduler, host_capacity=controller)
    token = CancellationToken()

    run = asyncio.create_task(engine.run(config_for("gamma"), cancellation=token))
    await wait_for_scheduler(scheduler, lambda snapshot: snapshot.queued == 1)
    token.cancel()
    result = await asyncio.wait_for(run, timeout=5)

    assert result.state == RunState.CANCELLED
    assert provider.calls == []
    assert sampler.calls >= 1
    assert await blocker.release() is True
    assert (await scheduler.snapshot()).reserved.is_zero()


async def test_cancel_token_interrupts_the_completion_refresh() -> None:
    refresh_started = asyncio.Event()

    class WaitingController(HostCapacityController):
        async def on_completion(
            self, scheduler: AdmissionScheduler | None = None
        ) -> HostCapacitySnapshot:
            refresh_started.set()
            await asyncio.Future()
            raise AssertionError("completion refresh unexpectedly finished")

    controller = WaitingController(sampler=InjectedSampler(healthy_sample()))
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    engine = engine_with(KeyedProvider(), scheduler, host_capacity=controller)
    token = CancellationToken()
    run = asyncio.create_task(engine.run(config_for("alpha"), cancellation=token))
    try:
        async with asyncio.timeout(1):
            await refresh_started.wait()
            token.cancel()
            result = await run
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
    assert result.state == RunState.COMPLETED
    assert (await scheduler.snapshot()).reserved.is_zero()


@pytest.mark.asyncio
async def test_one_shared_maintenance_task_is_reclaimed_when_all_runs_settle() -> None:
    sampler = InjectedSampler(healthy_sample(cpu_count=4))
    controller = HostCapacityController(
        sampler=sampler, policy=HostCapacityPolicy(sample_interval_seconds=0.01)
    )
    scheduler = AdmissionScheduler(ResourceVector(execution=4))
    provider = KeyedProvider(blocked_marker="alpha")
    engine = engine_with(provider, scheduler, host_capacity=controller)

    alpha = asyncio.create_task(engine.run(config_for("alpha")))
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await tick()
    maintenance = engine._maintenance_task  # pyright: ignore[reportPrivateUsage]
    assert maintenance is not None and not maintenance.done()

    beta = await asyncio.wait_for(engine.run(config_for("beta")), timeout=5)
    assert beta.state == RunState.COMPLETED
    # The second run shares the engine's single maintenance loop.
    assert engine._maintenance_task is maintenance  # pyright: ignore[reportPrivateUsage]

    provider.release.set()
    settled = await asyncio.wait_for(alpha, timeout=5)
    assert settled.state == RunState.COMPLETED
    await wait_until(
        lambda: engine._maintenance_task is None  # pyright: ignore[reportPrivateUsage]
    )
    assert not any(
        task.get_name() == "yantra-host-capacity-maintenance" for task in asyncio.all_tasks()
    )
    assert sampler.calls >= 2
    assert engine.host_capacity_diagnostics is not None
