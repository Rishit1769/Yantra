"""Deterministic offline single-agent fixture workload.

One mock model provider and one synchronous calculator tool; no network,
credentials or external services are involved.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from uuid import UUID, uuid5

from pydantic import BaseModel

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import (
    AgentExecutionEngine,
    AgentRunConfig,
    AgentRunResult,
    AgentTerminationReason,
)
from yantra.tools import ExecutionMode, SideEffect, ToolDefinition, ToolRegistry

_PRINCIPAL_NAMESPACE = UUID("6b6f2b1e-6a3d-4f40-9a80-2db6f3c0c001")


def benchmark_principal() -> Principal:
    """Return a deterministic owner-scoped principal for benchmark databases."""
    owner = uuid5(_PRINCIPAL_NAMESPACE, "owner")
    return Principal(
        owner_id=owner,
        tenant_id=owner,
        instance_id=uuid5(_PRINCIPAL_NAMESPACE, "instance"),
        channel="benchmark",
        policy_ref="benchmark:none",
        trust_level=TrustLevel.STANDARD,
    )


class CalculatorInput(BaseModel):
    left: int
    right: int


class CalculatorOutput(BaseModel):
    total: int


class FixtureProvider:
    """Deterministic model fixture: propose one calculator call then answer."""

    provider_id = "benchmark-fixture"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self) -> None:
        # Count only: retaining every request would measure fixture bookkeeping,
        # not the runtime under test.
        self.request_count = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.request_count += 1
        observations = [
            message.tool_result
            for message in request.messages
            if message.role == MessageRole.TOOL and message.tool_result is not None
        ]
        if not observations:
            return ModelResponse(
                request_id=request.request_id,
                provider_id=self.provider_id,
                model_id=request.model_id,
                message=Message(
                    role=MessageRole.ASSISTANT,
                    tool_calls=(
                        ToolCall(
                            call_id="benchmark-add-1",
                            name="calculator.add",
                            arguments={"left": 12, "right": 8},
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
                usage=TokenUsage(input_tokens=8, output_tokens=3, total_tokens=11),
            )
        observation = observations[-1]
        result = observation.result
        total = result["total"] if isinstance(result, Mapping) else 0
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text=f"12 + 8 = {total}. The sum is {total}."),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=12, output_tokens=9, total_tokens=21),
        )


FIXTURE_SPEC: dict[str, object] = {
    "kind": "deterministic-offline-mock",
    "provider_id": "benchmark-fixture",
    "model": "benchmark-fixture/calculator",
    "objective": "Calculate 12 + 8 and explain the result.",
    "tool": "calculator.add",
    "tool_input": {"left": 12, "right": 8},
    "expected_total": 20,
    "max_steps": 3,
    "max_tool_calls": 1,
    "network_access": False,
    "external_services": 0,
}


def create_fixture_engine(
    principal: Principal | None = None,
) -> tuple[AgentExecutionEngine, FixtureProvider]:
    """Create the deterministic fixture engine, optionally bound to a principal."""
    provider = FixtureProvider()
    providers = ProviderRegistry()
    providers.register(provider, display_name="Benchmark fixture", is_local=True)
    gateway = ModelGateway(providers, default_model="benchmark-fixture/calculator")
    tools = ToolRegistry()

    def add(arguments: CalculatorInput) -> CalculatorOutput:
        return CalculatorOutput(total=arguments.left + arguments.right)

    tools.register(
        ToolDefinition(
            name="calculator.add",
            description="Add two integers.",
            input_model=CalculatorInput,
            output_model=CalculatorOutput,
            executor=add,
            execution_mode=ExecutionMode.SYNC,
            side_effect=SideEffect.READ_ONLY,
        )
    )
    return AgentExecutionEngine(gateway, tools, principal=principal), provider


def _run_config() -> AgentRunConfig:
    return AgentRunConfig(
        model="benchmark-fixture/calculator",
        messages=(
            Message(
                role=MessageRole.USER,
                content=(TextContent(text=str(FIXTURE_SPEC["objective"])),),
            ),
        ),
        max_steps=3,
        max_tool_calls=1,
        timeout_seconds=5,
        tool_names=("calculator.add",),
    )


async def run_single_agent(principal: Principal | None = None) -> AgentRunResult:
    """Run one complete mock-model/fixture-tool task."""
    engine, _provider = create_fixture_engine(principal)
    return await engine.run(_run_config())


async def run_active_workload(seconds: float) -> dict[str, object]:
    """Repeat the deterministic single-agent task for ``seconds``."""
    engine, _provider = create_fixture_engine()
    deadline = time.monotonic() + max(seconds, 0.0)
    iterations = 0
    ok = True
    last_output = ""
    while iterations == 0 or time.monotonic() < deadline:
        result = await engine.run(_run_config())
        iterations += 1
        last_output = result.output or ""
        if result.termination_reason != AgentTerminationReason.FINAL_RESPONSE:
            ok = False
        if "20" not in last_output:
            ok = False
        if time.monotonic() >= deadline:
            break
    return {
        "iterations": iterations,
        "ok": ok,
        "last_output": last_output,
    }
