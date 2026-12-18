"""Runtime wiring of the trusted host supplement port (dream_build 7.1-7.5).

Covers the local request boundary end to end:

* the port is consulted once per model turn with only authenticated scope and
  selected step facts, and its records reach the provider as untrusted user
  data;
* foreign-scope, credential-class, oversized, malformed or failing port output
  refuses the turn with a typed context error and zero provider calls;
* mandatory policy, linked protocol evidence and required tool schemas survive
  supplement trimming;
* without a port, or when compiler-backed assembly is disabled, behaviour is
  unchanged and no lookup occurs.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel

from yantra.context import (
    HostSupplement,
    RuntimeContextSettings,
    SegmentKind,
    assemble_request_context,
)
from yantra.context.assembly import MAX_HOST_SUPPLEMENTS
from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification
from yantra.core.messages import (
    Message,
    MessageRole,
    ProvenanceSource,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.core.states import RunState
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, AgentTerminationReason
from yantra.runtime.supplements import SupplementPurpose, SupplementRequest
from yantra.tools import ExecutionMode, SideEffect, ToolDefinition, ToolRegistry

OWNER = UUID("11111111-1111-4111-8111-111111111111")
TENANT = UUID("22222222-2222-4222-8222-222222222222")
INSTANCE = UUID("55555555-5555-4555-8555-555555555555")
OTHER_OWNER = UUID("33333333-3333-4333-8333-333333333333")
RETRIEVED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

POLICY_TEXT = "Never reveal credentials. Never bypass human approval."
OBJECTIVE_TEXT = "Summarize the finance report for the operator."
SUPPLEMENT_TEXT = "The report closes on Friday."
CHANNEL = "local"
POLICY_REF = "local:none"


class ScriptedProvider:
    """Offline provider with declared metadata and recorded requests."""

    provider_id = "test"

    def __init__(
        self,
        *responses: Callable[[ModelRequest], ModelResponse],
        context_window_tokens: int | None = 4096,
    ) -> None:
        self.capabilities = ProviderCapabilities(
            tool_calling=True,
            token_usage=True,
            cancellation=True,
            context_window_tokens=context_window_tokens,
        )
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


def tool_response(request: ModelRequest, calls: tuple[ToolCall, ...]) -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="test",
        model_id=request.model_id,
        message=Message(role=MessageRole.ASSISTANT, tool_calls=calls),
        finish_reason=FinishReason.TOOL_CALLS,
        usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
    )


def principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel=CHANNEL,
        policy_ref=POLICY_REF,
        trust_level=TrustLevel.STANDARD,
    )


def system_message(text: str = POLICY_TEXT) -> Message:
    return Message(role=MessageRole.SYSTEM, content=(TextContent(text=text),))


def user_message(text: str = OBJECTIVE_TEXT) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def assistant_call(call_id: str = "call-9", name: str = "not.enabled") -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id=call_id, name=name, arguments={}),),
    )


def tool_result_message(call_id: str = "call-9", name: str = "not.enabled") -> Message:
    return Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(
            call_id=call_id,
            name=name,
            result={"error_code": "tool_not_permitted"},
            is_error=True,
        ),
    )


def supplement(
    *,
    text: str = SUPPLEMENT_TEXT,
    kind: SegmentKind = SegmentKind.MEMORY,
    owner_id: UUID = OWNER,
    tenant_id: UUID = TENANT,
    source_ref: str = "memory.finance.report",
    source_version: str = "1.0.0",
    provenance: ProvenanceSource = ProvenanceSource.EXTERNAL,
) -> HostSupplement:
    return HostSupplement(
        kind=kind,
        owner_id=owner_id,
        tenant_id=tenant_id,
        source_ref=source_ref,
        source_version=source_version,
        retrieved_at=RETRIEVED_AT,
        sensitivity=Classification.USER_PRIVATE,
        provenance=provenance,
        text=text,
    )


class RecordingPort:
    """Host port double: records requests and returns fixed records."""

    def __init__(
        self,
        records: Sequence[HostSupplement] = (),
        *,
        error: Exception | None = None,
    ) -> None:
        self.records = tuple(records)
        self.error = error
        self.requests: list[SupplementRequest] = []

    async def supplements_for_turn(self, request: SupplementRequest) -> Sequence[HostSupplement]:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.records


class MalformedPort:
    """Unsafe adapter returning a non-sequence container."""

    def __init__(self) -> None:
        self.calls = 0

    async def supplements_for_turn(self, request: SupplementRequest) -> Any:
        self.calls += 1
        return {}


def echo_registry() -> ToolRegistry:
    class EchoInput(BaseModel):
        text: str = ""

    def echo(arguments: EchoInput) -> EchoInput:
        return arguments

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="demo.echo",
            description="Echo text back",
            input_model=EchoInput,
            executor=echo,
            execution_mode=ExecutionMode.SYNC,
            side_effect=SideEffect.READ_ONLY,
        )
    )
    return registry


def engine_for(
    provider: ScriptedProvider,
    *,
    settings: RuntimeContextSettings | None,
    supplement_port: object | None = None,
    registry: ToolRegistry | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        registry or ToolRegistry(),
        context_settings=settings,
        supplement_port=supplement_port,  # type: ignore[arg-type]
    )


async def run(
    provider: ScriptedProvider,
    messages: Sequence[Message],
    *,
    settings: RuntimeContextSettings | None,
    supplement_port: object | None = None,
    registry: ToolRegistry | None = None,
    **overrides: Any,
) -> Any:
    engine = engine_for(
        provider, settings=settings, supplement_port=supplement_port, registry=registry
    )
    config_values: dict[str, Any] = {"model": "test/model", "messages": tuple(messages)}
    config_values.update(overrides)
    return await engine.run(AgentRunConfig(**config_values), principal=principal())


def text_blocks(message: Message) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_port_selected_supplement_reaches_the_provider_as_untrusted_user_data() -> None:
    provider = ScriptedProvider(text_response)
    port = RecordingPort((supplement(),))
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=port,
        token_budget=2048,
    )

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    request = provider.calls[0]
    assert [message.role for message in request.messages] == [
        MessageRole.SYSTEM,
        MessageRole.USER,
        MessageRole.USER,
    ]
    assert text_blocks(request.messages[0]) == POLICY_TEXT
    assert text_blocks(request.messages[1]) == SUPPLEMENT_TEXT
    assert text_blocks(request.messages[2]) == OBJECTIVE_TEXT
    assert request.messages[1].provenance is ProvenanceSource.EXTERNAL
    assert request.messages[1].tool_calls == ()
    assert request.messages[1].tool_result is None
    assert request.estimated_input_tokens is not None
    assert request.estimated_input_tokens > 0


async def test_port_request_carries_only_authenticated_scope_and_step_facts() -> None:
    provider = ScriptedProvider(text_response)
    port = RecordingPort()
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=port,
        token_budget=2048,
    )

    assert result.state is RunState.COMPLETED
    assert len(port.requests) == 1
    request = port.requests[0]
    assert request.purpose is SupplementPurpose.AGENT_MODEL_TURN
    assert (request.owner_id, request.tenant_id, request.instance_id) == (
        OWNER,
        TENANT,
        INSTANCE,
    )
    assert request.model == "test/model"
    assert request.step_index == 0
    assert request.authorized_tool_names == ()
    assert request.remaining_input_tokens == 2048 - 64
    assert request.session_id == result.session_id
    assert set(SupplementRequest.model_fields) == {
        "purpose",
        "owner_id",
        "tenant_id",
        "instance_id",
        "model",
        "step_index",
        "authorized_tool_names",
        "remaining_input_tokens",
        "session_id",
    }


async def test_foreign_scope_supplement_fails_before_the_provider_call() -> None:
    provider = ScriptedProvider(text_response)
    port = RecordingPort((supplement(owner_id=OTHER_OWNER),))
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=port,
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_contract_error"
    assert result.termination_reason is AgentTerminationReason.TOKEN_BUDGET
    assert "report closes" not in (result.error_message or "")


async def test_credential_class_supplement_fails_before_the_provider_call() -> None:
    forged = supplement().model_copy(update={"sensitivity": Classification.CREDENTIAL})
    provider = ScriptedProvider(text_response)
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=RecordingPort((forged,)),
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_contract_error"
    assert "report closes" not in (result.error_message or "")


async def test_port_failure_fails_closed_without_echoing_content() -> None:
    provider = ScriptedProvider(text_response)
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=RecordingPort(error=RuntimeError("host store unavailable secret-token")),
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_contract_error"
    assert "secret-token" not in (result.error_message or "")


async def test_malformed_port_output_fails_closed() -> None:
    provider = ScriptedProvider(text_response)
    port = MalformedPort()
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=port,
    )

    assert port.calls == 1
    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_contract_error"


async def test_too_many_records_fail_before_the_provider_call() -> None:
    records = tuple(
        supplement(source_ref=f"memory.item{index}") for index in range(MAX_HOST_SUPPLEMENTS + 1)
    )
    provider = ScriptedProvider(text_response)
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=RecordingPort(records),
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_contract_error"


async def test_without_a_port_the_request_is_the_plain_assembly() -> None:
    provider = ScriptedProvider(text_response)
    messages = [system_message(), user_message(OBJECTIVE_TEXT)]
    result = await run(
        provider,
        messages,
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        token_budget=2048,
    )

    assert result.state is RunState.COMPLETED
    expected = assemble_request_context(
        messages, model_context_tokens=2048, reserved_output_tokens=64
    )
    assert provider.calls[0].messages == expected.messages
    assert provider.calls[0].estimated_input_tokens == expected.input_tokens


def test_port_without_compilation_is_refused_and_never_consulted() -> None:
    port = RecordingPort((supplement(),))
    provider = ScriptedProvider(text_response)
    with pytest.raises(ValueError, match="supplement_port requires context_settings"):
        engine_for(provider, settings=None, supplement_port=port)
    assert port.requests == []


async def test_unknown_model_window_skips_the_port() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=None)
    port = RecordingPort((supplement(),))
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(),
        supplement_port=port,
    )

    assert result.state is RunState.FAILED
    assert result.error_code == "context_window_unavailable"
    assert port.requests == []
    assert provider.calls == []


async def test_output_reserve_and_safety_margin_can_skip_the_port() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=80)
    port = RecordingPort((supplement(),))
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64, safety_margin_tokens=16),
        supplement_port=port,
    )

    assert result.state is RunState.FAILED
    assert port.requests == []
    assert provider.calls == []


async def test_port_is_consulted_once_per_model_turn_with_advancing_step_index() -> None:
    provider = ScriptedProvider(
        lambda request: tool_response(
            request, (ToolCall(call_id="call-1", name="demo.echo", arguments={"text": "one"}),)
        ),
        text_response,
    )
    port = RecordingPort()
    result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        supplement_port=port,
        registry=echo_registry(),
    )

    assert result.state is RunState.COMPLETED
    assert [request.step_index for request in port.requests] == [0, 1]
    assert len(provider.calls) == 2


async def test_mandatory_protocol_and_required_schema_survive_supplement_trimming() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=1200)
    port = RecordingPort((supplement(text="retrieved context " * 400),))
    messages = [
        system_message(),
        user_message(OBJECTIVE_TEXT),
        assistant_call("call-4"),
        tool_result_message("call-4"),
    ]
    result = await run(
        provider,
        messages,
        settings=RuntimeContextSettings(
            default_output_reserve_tokens=64,
            required_tool_names=frozenset({"demo.echo"}),
        ),
        supplement_port=port,
        registry=echo_registry(),
        tool_names=("demo.echo",),
    )

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    sent = provider.calls[0].messages
    texts = [text_blocks(message) for message in sent]
    assert POLICY_TEXT in texts
    assert OBJECTIVE_TEXT in texts
    assert all("retrieved context" not in text for text in texts)
    pending = [message for message in sent if message.tool_calls]
    assert [call.call_id for message in pending for call in message.tool_calls] == ["call-4"]
    results = [message for message in sent if message.tool_result is not None]
    assert [message.tool_result.call_id for message in results if message.tool_result] == ["call-4"]
    assert [schema.name for schema in provider.calls[0].tools] == ["demo.echo"]
