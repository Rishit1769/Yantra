"""v1 run-state emission from the scheduler-backed engine path (dream_build 4.2-4.4).

Every test drives the real engine with offline providers, an in-process
admission scheduler and event-controlled gates. Nothing samples the host.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest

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
)
from yantra.runtime.admission import (
    AdmissionRequest,
    AdmissionScheduler,
    ResourceVector,
)
from yantra.tools import ToolRegistry


def user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def config_for(
    *,
    timeout_seconds: float = 30.0,
    token_budget: int | None = None,
    max_tool_calls: int = 16,
    tool_names: tuple[str, ...] = (),
    run_id: UUID | None = None,
) -> AgentRunConfig:
    values: dict[str, object] = {
        "model": "test/model",
        "messages": (user_message(),),
        "timeout_seconds": timeout_seconds,
        "token_budget": token_budget,
        "max_tool_calls": max_tool_calls,
        "tool_names": tool_names,
    }
    if run_id is not None:
        values["run_id"] = run_id
    return AgentRunConfig(**values)  # type: ignore[arg-type]


class ScriptedProvider:
    """Return pre-built responses in order; calls are recorded for assertions."""

    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True, cancellation=True)

    def __init__(self, *responses: Callable[[ModelRequest], ModelResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return self._responses.pop(0)(request)


def text_response(request: ModelRequest, text: str = "done") -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="test",
        model_id=request.model_id,
        message=Message(role=MessageRole.ASSISTANT, content=(TextContent(text=text),)),
        finish_reason=FinishReason.STOP,
        usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
    )


def tool_response(request: ModelRequest, usage: TokenUsage | None = None) -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="test",
        model_id=request.model_id,
        message=Message(
            role=MessageRole.ASSISTANT,
            tool_calls=(ToolCall(call_id="call-1", name="not.enabled", arguments={}),),
        ),
        finish_reason=FinishReason.TOOL_CALLS,
        usage=usage,
    )


def engine_for(
    provider: ScriptedProvider, scheduler: AdmissionScheduler | None
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        admission=scheduler,
    )


async def wait_for_queue(scheduler: AdmissionScheduler, *, expected: int = 1) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + 5.0
    while (await scheduler.snapshot()).queued != expected:
        if loop.time() >= end:
            raise AssertionError("scheduler queue condition was not reached")
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_scheduler_backed_trace_goes_ready_wait_ready_run() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    engine = engine_for(ScriptedProvider(text_response), scheduler)

    result = await engine.run(config_for())

    assert result.state == RunState.COMPLETED
    observed = [(entry.event, entry.state) for entry in result.trace]
    assert observed == [
        ("run_ready", RunState.READY),
        ("execution_lease_acquired", RunState.READY),
        ("run_started", RunState.RUNNING),
        ("model_waiting", RunState.WAITING_FOR_MODEL),
        ("execution_lease_released", RunState.WAITING_FOR_MODEL),
        ("model_settled", RunState.READY),
        ("execution_lease_acquired", RunState.READY),
        ("model_received", RunState.RUNNING),
        ("model_response", RunState.RUNNING),
        ("run_completed", RunState.COMPLETED),
    ]


@pytest.mark.asyncio
async def test_scheduler_backed_tool_settlement_returns_through_ready() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = ScriptedProvider(
        lambda request: tool_response(
            request, TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2)
        ),
        text_response,
    )
    engine = engine_for(provider, scheduler)

    result = await engine.run(config_for(tool_names=("not.enabled",)))

    assert result.state == RunState.COMPLETED
    events = [entry.event for entry in result.trace]
    first_model = events.index("model_received")
    assert events[
        events.index("tools_waiting") : events.index("model_received", first_model + 1) + 1
    ] == [
        "tools_waiting",
        "execution_lease_released",
        "execution_lease_acquired",
        "tool_result",
        "tools_settled",
        "tools_completed",
        "model_waiting",
        "execution_lease_released",
        "model_settled",
        "execution_lease_acquired",
        "model_received",
    ]
    states = {entry.event: entry.state for entry in result.trace}
    assert states["tools_waiting"] == RunState.WAITING_FOR_TOOL
    assert states["tools_settled"] == RunState.READY
    assert states["tools_completed"] == RunState.RUNNING


@pytest.mark.asyncio
async def test_queued_scheduler_backed_run_records_resource_blocked() -> None:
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
    provider = ScriptedProvider(text_response)
    engine = engine_for(provider, scheduler)
    run = asyncio.create_task(engine.run(config_for()))

    await wait_for_queue(scheduler)
    assert provider.calls == []

    assert await blocker.release() is True
    result = await asyncio.wait_for(run, timeout=5)

    assert result.state == RunState.COMPLETED
    assert result.trace[0].event == "run_ready"
    assert result.trace[0].state == RunState.READY
    assert result.trace[1].event == "resource_blocked"
    assert result.trace[1].state == RunState.RESOURCE_BLOCKED
    assert result.trace[2].event == "resource_available"
    assert result.trace[2].state == RunState.READY
    assert result.trace[3].event == "execution_lease_acquired"
    assert result.trace[3].state == RunState.READY
    assert result.trace[4].event == "run_started"
    assert result.trace[4].state == RunState.RUNNING


@pytest.mark.asyncio
async def test_scheduler_backed_deadline_settles_deadline_exceeded() -> None:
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
    provider = ScriptedProvider(text_response)
    engine = engine_for(provider, scheduler)

    result = await asyncio.wait_for(engine.run(config_for(timeout_seconds=0.05)), timeout=5)

    assert result.state == RunState.DEADLINE_EXCEEDED
    assert result.termination_reason == AgentTerminationReason.TIMEOUT
    assert result.error_code == "run_timeout"
    assert result.trace[-1].event == "run_timeout"
    assert result.trace[-1].state == RunState.DEADLINE_EXCEEDED
    assert provider.calls == []
    assert (await scheduler.snapshot()).queued == 0
    assert await blocker.release() is True


@pytest.mark.asyncio
async def test_scheduler_backed_budget_settles_budget_exhausted() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = ScriptedProvider(
        lambda request: tool_response(
            request, TokenUsage(input_tokens=2, output_tokens=2, total_tokens=4)
        )
    )
    engine = engine_for(provider, scheduler)

    result = await engine.run(config_for(token_budget=2))

    assert result.state == RunState.BUDGET_EXHAUSTED
    assert result.termination_reason == AgentTerminationReason.TOKEN_BUDGET
    assert result.error_code == "token_budget_exhausted"
    assert result.trace[-1].event == "token_budget_exhausted"
    assert result.trace[-1].state == RunState.BUDGET_EXHAUSTED
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_scheduler_backed_infeasible_demand_fails_consistently() -> None:
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    provider = ScriptedProvider(text_response)
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    engine = AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        admission=scheduler,
        admission_demand=ResourceVector(execution=2),
    )

    result = await engine.run(config_for())

    assert result.state == RunState.FAILED
    assert result.error_code == "demand_not_satisfiable"
    assert result.trace[-1].state == result.state
    assert provider.calls == []


@pytest.mark.asyncio
async def test_unscheduled_results_keep_legacy_states_and_trace() -> None:
    provider = ScriptedProvider(
        lambda request: tool_response(
            request, TokenUsage(input_tokens=2, output_tokens=2, total_tokens=4)
        )
    )
    engine = engine_for(provider, None)

    result = await engine.run(config_for(token_budget=2))

    assert result.state == RunState.FAILED
    assert result.termination_reason == AgentTerminationReason.TOKEN_BUDGET
    assert result.trace[0].event == "run_queued"
    assert result.trace[0].state == RunState.QUEUED
    assert result.trace[-1].event == "token_budget_exhausted"
    assert result.trace[-1].state == RunState.FAILED
