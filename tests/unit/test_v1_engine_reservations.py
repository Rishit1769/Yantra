"""P02 tests for retained-memory and service-permit accounting in the engine.

Every case drives the real engine with an injected deterministic provider or
the fixed offline worker handler. No network is used and every wait is an
event the test controls, so the ledger assertions are reproducible.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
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
from yantra.tools import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    PolicyContext,
    SideEffect,
    SubprocessExecutionBoundary,
    ToolDefinition,
    ToolExecutionBoundaryMode,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.execution import ExecutionResult

MIB = 1024 * 1024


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


def _marker(request: ModelRequest) -> str:
    for message in request.messages:
        for content in message.content:
            if isinstance(content, TextContent):
                return content.text
    raise AssertionError("request carried no user text")


class BlockingProvider:
    """Answer a named marker only once the test releases it; count concurrency."""

    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True, cancellation=True)

    def __init__(self, *, blocked: tuple[str, ...] = ()) -> None:
        self.blocked = frozenset(blocked)
        self._started: dict[str, asyncio.Event] = {}
        self._release: dict[str, asyncio.Event] = {}
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def started(self, marker: str) -> asyncio.Event:
        return self._started.setdefault(marker, asyncio.Event())

    def release(self, marker: str) -> None:
        self._release.setdefault(marker, asyncio.Event()).set()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        marker = _marker(request)
        self.calls.append(marker)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if marker in self.blocked:
                self.started(marker).set()
                await self._release.setdefault(marker, asyncio.Event()).wait()
        finally:
            self.in_flight -= 1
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

    @property
    def demands(self) -> list[ResourceVector]:
        return [request.demand for request in self.requests]


def engine_for(
    provider: BlockingProvider,
    scheduler: AdmissionScheduler,
    **options: object,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        admission=scheduler,
        **options,  # type: ignore[arg-type]
    )


async def test_cancellation_after_provider_permit_grant_settles_every_lease() -> None:
    class CancellingScheduler(AdmissionScheduler):
        async def acquire(self, request: AdmissionRequest) -> AdmissionLease:
            lease = await super().acquire(request)
            if request.demand.provider_requests:
                asyncio.get_running_loop().call_soon(run.cancel)
            return lease

    scheduler = CancellingScheduler(
        ResourceVector(execution=1, provider_requests=1, memory_bytes=MIB)
    )
    provider = BlockingProvider()
    engine = engine_for(provider, scheduler, provider_admission=True, retained_memory_bytes=MIB)
    run = asyncio.create_task(engine.run(config_for("alpha")))
    with pytest.raises(asyncio.CancelledError):
        await run
    snapshot = await scheduler.snapshot()
    assert snapshot.active_leases == 0
    assert snapshot.reserved.is_zero()


async def tick(rounds: int = 25) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def test_retained_memory_and_service_admission_require_a_scheduler() -> None:
    providers = ProviderRegistry()
    providers.register(BlockingProvider(), is_local=True)
    gateway = ModelGateway(providers)

    with pytest.raises(ValueError):
        AgentExecutionEngine(gateway, ToolRegistry(), retained_memory_bytes=1)
    with pytest.raises(ValueError):
        AgentExecutionEngine(gateway, ToolRegistry(), provider_admission=True)
    with pytest.raises(ValueError):
        AgentExecutionEngine(gateway, ToolRegistry(), worker_admission=True)
    with pytest.raises(ValueError):
        AgentExecutionEngine(
            gateway,
            ToolRegistry(),
            admission=AdmissionScheduler(ResourceVector(execution=1)),
            retained_memory_bytes=-1,
        )
    with pytest.raises(ValueError):
        AgentExecutionEngine(
            gateway,
            ToolRegistry(),
            admission=AdmissionScheduler(ResourceVector(execution=1)),
            retained_memory_bytes=True,  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_retained_memory_is_its_own_lease_while_the_execution_slot_is_free() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1, memory_bytes=16 * MIB))
    provider = BlockingProvider(blocked=("alpha",))
    retaining = engine_for(provider, scheduler, retained_memory_bytes=8 * MIB)
    plain = engine_for(provider, scheduler)

    alpha = asyncio.create_task(retaining.run(config_for("alpha")))
    await asyncio.wait_for(provider.started("alpha").wait(), timeout=5)

    # The execution permit is gone; only the retained memory stays reserved.
    waiting = await scheduler.snapshot()
    assert waiting.reserved == ResourceVector(memory_bytes=8 * MIB)
    assert waiting.active_leases == 1
    assert waiting.available == ResourceVector(execution=1, memory_bytes=8 * MIB)

    # A run with no retained demand still obtains the free execution slot.
    beta = await asyncio.wait_for(plain.run(config_for("beta")), timeout=5)
    assert beta.state == RunState.COMPLETED
    assert beta.output == "done beta"

    provider.release("alpha")
    settled = await asyncio.wait_for(alpha, timeout=5)
    assert settled.state == RunState.COMPLETED

    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0
    assert final.queued == 0


@pytest.mark.asyncio
async def test_initial_grant_includes_retained_memory_and_later_slices_do_not() -> None:
    scheduler = RecordingScheduler(ResourceVector(execution=1, memory_bytes=8 * MIB))
    engine = engine_for(BlockingProvider(), scheduler, retained_memory_bytes=4 * MIB)

    result = await engine.run(config_for("alpha"))

    assert result.state == RunState.COMPLETED
    assert scheduler.demands[0] == ResourceVector(execution=1, memory_bytes=4 * MIB)
    assert scheduler.demands[1:] == [ResourceVector(execution=1)]
    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0


@pytest.mark.asyncio
async def test_provider_admission_allows_one_request_across_two_runs() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=2, provider_requests=1))
    provider = BlockingProvider(blocked=("alpha", "beta"))
    engine = engine_for(provider, scheduler, provider_admission=True)

    alpha = asyncio.create_task(engine.run(config_for("alpha")))
    await asyncio.wait_for(provider.started("alpha").wait(), timeout=5)
    during = await scheduler.snapshot()
    assert during.reserved == ResourceVector(provider_requests=1)

    beta = asyncio.create_task(engine.run(config_for("beta")))
    await tick()
    # Beta has been admitted for execution but may not reach the gateway.
    assert provider.calls == ["alpha"]
    assert (await scheduler.snapshot()).queued == 1

    provider.release("alpha")
    await asyncio.wait_for(provider.started("beta").wait(), timeout=5)
    sb = await scheduler.snapshot()
    assert sb.reserved == ResourceVector(provider_requests=1)

    provider.release("beta")
    assert (await asyncio.wait_for(alpha, timeout=5)).state == RunState.COMPLETED
    assert (await asyncio.wait_for(beta, timeout=5)).state == RunState.COMPLETED
    assert provider.max_in_flight == 1
    assert provider.calls == ["alpha", "beta"]

    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.queued == 0
    assert final.active_leases == 0


@pytest.mark.asyncio
async def test_provider_permit_is_disabled_by_default() -> None:
    scheduler = RecordingScheduler(ResourceVector(execution=1))
    engine = engine_for(BlockingProvider(), scheduler)

    assert (await engine.run(config_for("alpha"))).state == RunState.COMPLETED

    assert all(demand.provider_requests == 0 for demand in scheduler.demands)
    assert all(demand.worker_slots == 0 for demand in scheduler.demands)


@pytest.mark.asyncio
async def test_cancellation_during_the_provider_wait_settles_every_grant() -> None:
    scheduler = AdmissionScheduler(
        ResourceVector(execution=1, memory_bytes=8 * MIB, provider_requests=1)
    )
    provider = BlockingProvider(blocked=("alpha",))
    engine = engine_for(
        provider,
        scheduler,
        retained_memory_bytes=8 * MIB,
        provider_admission=True,
    )
    token = CancellationToken()

    run = asyncio.create_task(engine.run(config_for("alpha"), cancellation=token))
    await asyncio.wait_for(provider.started("alpha").wait(), timeout=5)
    during = await scheduler.snapshot()
    assert during.reserved == ResourceVector(memory_bytes=8 * MIB, provider_requests=1)

    token.cancel()
    result = await asyncio.wait_for(run, timeout=5)

    assert result.state == RunState.CANCELLED
    assert result.termination_reason == AgentTerminationReason.CANCELLED
    after = await scheduler.snapshot()
    assert after.reserved.is_zero()
    assert after.active_leases == 0
    assert after.queued == 0


@pytest.mark.asyncio
async def test_deadline_during_the_provider_wait_settles_every_grant() -> None:
    scheduler = AdmissionScheduler(
        ResourceVector(execution=1, memory_bytes=8 * MIB, provider_requests=1)
    )
    provider = BlockingProvider(blocked=("alpha",))
    engine = engine_for(
        provider,
        scheduler,
        retained_memory_bytes=8 * MIB,
        provider_admission=True,
    )

    result = await asyncio.wait_for(
        engine.run(config_for("alpha", timeout_seconds=0.05)), timeout=5
    )

    assert result.termination_reason == AgentTerminationReason.TIMEOUT
    assert result.error_code == "run_timeout"
    after = await scheduler.snapshot()
    assert after.reserved.is_zero()
    assert after.active_leases == 0
    assert after.queued == 0


@pytest.mark.asyncio
async def test_outer_task_cancellation_settles_the_retained_lease() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1, memory_bytes=8 * MIB))
    provider = BlockingProvider(blocked=("alpha",))
    engine = engine_for(provider, scheduler, retained_memory_bytes=8 * MIB)

    run = asyncio.create_task(engine.run(config_for("alpha")))
    await asyncio.wait_for(provider.started("alpha").wait(), timeout=5)
    assert (await scheduler.snapshot()).reserved == ResourceVector(memory_bytes=8 * MIB)

    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run

    after = await scheduler.snapshot()
    assert after.reserved.is_zero()
    assert after.active_leases == 0


class ConcatInput(BaseModel):
    left: str
    right: str


class ConcatOutput(BaseModel):
    value: str


class EmptyInput(BaseModel):
    pass


def worker_tool(*, risk_level: ToolRiskLevel = ToolRiskLevel.LOW) -> ToolDefinition:
    return ToolDefinition(
        name="worker.concat",
        input_model=ConcatInput,
        output_model=ConcatOutput,
        execution_boundary=ToolExecutionBoundaryMode.SUBPROCESS,
        worker_handler_id="yantra.demo.concat",
        permission_scopes=frozenset({"demo.concat"}),
        risk_level=risk_level,
        side_effect=SideEffect.READ_ONLY,
    )


class OneCallModel:
    provider_id = "boundary-test"
    capabilities = ProviderCapabilities(tool_calling=True)

    def __init__(self, call: ToolCall) -> None:
        self.call = call

    async def complete(self, request: ModelRequest) -> ModelResponse:
        saw_result = any(message.role == MessageRole.TOOL for message in request.messages)
        message = (
            Message(role=MessageRole.ASSISTANT, content=(TextContent(text="done"),))
            if saw_result
            else Message(role=MessageRole.ASSISTANT, tool_calls=(self.call,))
        )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=message,
            finish_reason=FinishReason.STOP if saw_result else FinishReason.TOOL_CALLS,
        )


def worker_config(context: PolicyContext, *, timeout: float = 5.0) -> AgentRunConfig:
    return AgentRunConfig(
        model="boundary-test/model",
        messages=(user_message("run"),),
        max_steps=2,
        max_tool_calls=1,
        timeout_seconds=timeout,
        tool_names=("worker.concat",),
        permission_context=context,
    )


def worker_engine(
    call: ToolCall,
    registry: ToolRegistry,
    scheduler: AdmissionScheduler,
    *,
    boundary: SubprocessExecutionBoundary | None = None,
    approvals: object | None = None,
    **options: object,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(OneCallModel(call), is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        registry,
        subprocess_boundary=boundary,
        approval_provider=approvals,  # type: ignore[arg-type]
        admission=scheduler,
        **options,  # type: ignore[arg-type]
    )


class GatedBoundary(SubprocessExecutionBoundary):
    """Pause immediately before the real worker spawn."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.dispatched = asyncio.Event()
        self.release = asyncio.Event()

    async def execute(
        self,
        definition: ToolDefinition,
        arguments: Any,
        *,
        invocation_id: UUID,
        timeout_seconds: float | None,
    ) -> ExecutionResult:
        self.calls += 1
        self.dispatched.set()
        await self.release.wait()
        return await super().execute(
            definition,
            arguments,
            invocation_id=invocation_id,
            timeout_seconds=timeout_seconds,
        )


class GatedApprovalProvider:
    def __init__(self) -> None:
        self.pending = asyncio.Event()
        self.approve = asyncio.Event()

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.pending.set()
        await self.approve.wait()
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED,
            authorization_sha256=request.authorization_sha256,
        )


async def test_worker_permit_rechecks_the_approved_argument_digest() -> None:
    call = ToolCall(call_id="mutated", name="worker.concat", arguments={"left": "a", "right": "b"})

    class MutatingScheduler(AdmissionScheduler):
        async def acquire(self, request: AdmissionRequest) -> AdmissionLease:
            lease = await super().acquire(request)
            if request.demand.worker_slots:
                call.arguments["left"] = "changed"
            return lease

    scheduler = MutatingScheduler(ResourceVector(execution=1, worker_slots=1))
    registry = ToolRegistry()
    registry.register(worker_tool(risk_level=ToolRiskLevel.HIGH))
    boundary = GatedBoundary()
    boundary.release.set()
    approvals = GatedApprovalProvider()
    approvals.approve.set()
    engine = worker_engine(
        call, registry, scheduler, boundary=boundary, approvals=approvals, worker_admission=True
    )
    context = PolicyContext(
        granted_scopes={"demo.concat"},
        approval_required_risks=frozenset({ToolRiskLevel.HIGH}),
    )
    result = await engine.run(worker_config(context))
    assert result.tool_results[0].is_error
    assert boundary.calls == 0
    assert (await scheduler.snapshot()).reserved.is_zero()


@pytest.mark.asyncio
async def test_worker_slot_is_taken_only_at_authorized_dispatch() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1, worker_slots=1))
    definition = worker_tool(risk_level=ToolRiskLevel.HIGH)
    registry = ToolRegistry()
    registry.register(definition)
    call = ToolCall(call_id="approval", name="worker.concat", arguments={"left": "a", "right": "b"})
    boundary = GatedBoundary()
    approvals = GatedApprovalProvider()
    engine = worker_engine(
        call,
        registry,
        scheduler,
        boundary=boundary,
        approvals=approvals,
        worker_admission=True,
    )
    context = PolicyContext(
        granted_scopes={"demo.concat"},
        approval_required_risks=frozenset({ToolRiskLevel.HIGH}),
    )

    run = asyncio.create_task(engine.run(worker_config(context)))
    await asyncio.wait_for(approvals.pending.wait(), timeout=5)
    # Waiting for approval holds no execution, worker or retained reservation.
    pending = await scheduler.snapshot()
    assert pending.reserved.is_zero()
    assert boundary.calls == 0

    approvals.approve.set()
    await asyncio.wait_for(boundary.dispatched.wait(), timeout=5)
    dispatching = await scheduler.snapshot()
    assert dispatching.reserved == ResourceVector(worker_slots=1)

    boundary.release.set()
    result = await asyncio.wait_for(run, timeout=5)
    assert result.state == RunState.COMPLETED
    assert result.tool_results[0].result == {"value": "ab"}
    assert boundary.calls == 1
    assert boundary.active_worker_count == 0

    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0


@pytest.mark.asyncio
async def test_denied_worker_tool_never_takes_a_worker_slot() -> None:
    scheduler = RecordingScheduler(ResourceVector(execution=1, worker_slots=1))
    registry = ToolRegistry()
    registry.register(worker_tool())
    call = ToolCall(call_id="denied", name="worker.concat", arguments={"left": "a", "right": "b"})
    boundary = GatedBoundary()
    boundary.release.set()
    engine = worker_engine(call, registry, scheduler, boundary=boundary, worker_admission=True)

    result = await engine.run(worker_config(PolicyContext(granted_scopes=frozenset())))

    assert result.state == RunState.COMPLETED
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
    assert boundary.calls == 0
    assert all(demand.worker_slots == 0 for demand in scheduler.demands)
    assert (await scheduler.snapshot()).reserved.is_zero()


@pytest.mark.asyncio
async def test_cancelled_worker_dispatch_settles_the_worker_slot() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1, worker_slots=1))
    registry = ToolRegistry()
    registry.register(worker_tool())
    call = ToolCall(
        call_id="cancelled", name="worker.concat", arguments={"left": "a", "right": "b"}
    )
    boundary = GatedBoundary()
    engine = worker_engine(call, registry, scheduler, boundary=boundary, worker_admission=True)
    token = CancellationToken()
    context = PolicyContext(granted_scopes={"demo.concat"})

    run = asyncio.create_task(engine.run(worker_config(context), cancellation=token))
    await asyncio.wait_for(boundary.dispatched.wait(), timeout=5)
    assert (await scheduler.snapshot()).reserved == ResourceVector(worker_slots=1)

    token.cancel()
    boundary.release.set()
    result = await asyncio.wait_for(run, timeout=5)

    assert result.state == RunState.CANCELLED
    assert result.termination_reason == AgentTerminationReason.CANCELLED
    after = await scheduler.snapshot()
    assert after.reserved.is_zero()
    assert after.active_leases == 0
    assert after.queued == 0
    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_retained_memory_survives_a_denied_tool_and_is_released_at_settlement() -> None:
    scheduler = RecordingScheduler(ResourceVector(execution=1, memory_bytes=4 * MIB))
    registry = ToolRegistry()
    registry.register(worker_tool())
    call = ToolCall(call_id="denied", name="worker.concat", arguments={"left": "a", "right": "b"})
    boundary = GatedBoundary()
    boundary.release.set()
    engine = worker_engine(
        call,
        registry,
        scheduler,
        boundary=boundary,
        retained_memory_bytes=4 * MIB,
    )

    result = await engine.run(worker_config(PolicyContext(granted_scopes=frozenset())))

    assert result.state == RunState.COMPLETED
    assert scheduler.demands[0] == ResourceVector(execution=1, memory_bytes=4 * MIB)
    final = await scheduler.snapshot()
    assert final.reserved.is_zero()
    assert final.active_leases == 0
