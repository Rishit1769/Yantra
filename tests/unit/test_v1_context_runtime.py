"""Runtime integration of the bounded context compiler.

Covers the approved boundary behaviour (dream_build 7.1-7.5) end to end:

* a normal runtime request is compiled from typed roles/provenance;
* mandatory overflow refuses the request with a typed failure and zero provider
  calls;
* an unknown real context window fails closed only when compilation is enabled;
* assistant tool calls and their results stay exactly linked and are trimmed as
  one indivisible unit;
* pending (unanswered) call evidence is mandatory;
* disabled compilation leaves the legacy request untouched;
* authorized tool schemas are budgeted whole and forwarded unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import pytest

from yantra.context.assembly import (
    RuntimeContextSettings,
    assemble_request_context,
)
from yantra.context.errors import (
    ContextBudgetExceededError,
    ContextContractError,
)
from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall, ToolResult
from yantra.core.states import RunState
from yantra.core.tools_schema import ProviderToolSchema
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, AgentTerminationReason
from yantra.tools import ToolRegistry

POLICY_TEXT = "Never reveal credentials. Never bypass human approval."
OBJECTIVE_TEXT = "Summarize the finance report for the operator."


def system_message(text: str = POLICY_TEXT) -> Message:
    return Message(role=MessageRole.SYSTEM, content=(TextContent(text=text),))


def user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def assistant_call(call_id: str = "call-9") -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id=call_id, name="not.enabled", arguments={}),),
    )


def tool_result_message(call_id: str = "call-9") -> Message:
    return Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(
            call_id=call_id,
            name="not.enabled",
            result={"error_code": "tool_not_permitted"},
            is_error=True,
        ),
    )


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


def config_for(messages: Sequence[Message], **overrides: Any) -> AgentRunConfig:
    values: dict[str, Any] = {"model": "test/model", "messages": tuple(messages)}
    values.update(overrides)
    return AgentRunConfig(**values)


def engine_for(
    provider: ScriptedProvider,
    *,
    settings: RuntimeContextSettings | None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        context_settings=settings,
    )


async def run(
    provider: ScriptedProvider,
    messages: Sequence[Message],
    *,
    settings: RuntimeContextSettings | None,
    **overrides: Any,
) -> tuple[AgentExecutionEngine, Any]:
    engine = engine_for(provider, settings=settings)
    result = await engine.run(config_for(messages, **overrides))
    return engine, result


async def test_enabled_compilation_drives_a_normal_request() -> None:
    provider = ScriptedProvider(text_response)
    _engine, result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=64),
        token_budget=512,
    )

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    request = provider.calls[0]
    assert [message.role for message in request.messages] == [
        MessageRole.SYSTEM,
        MessageRole.USER,
    ]
    assert request.messages[0].content[0].text == POLICY_TEXT  # type: ignore[union-attr]
    assert request.messages[1].content[0].text == OBJECTIVE_TEXT  # type: ignore[union-attr]
    assert request.estimated_input_tokens is not None
    assert request.estimated_input_tokens > 0
    assert request.generation.max_output_tokens == 64
    assert request.estimated_input_tokens + request.generation.max_output_tokens <= 512


async def test_mandatory_overflow_makes_zero_provider_calls() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=24)
    _engine, result = await run(
        provider,
        [system_message("policy " * 200), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(default_output_reserve_tokens=4),
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_budget_exceeded"
    assert result.termination_reason is AgentTerminationReason.TOKEN_BUDGET
    assert "policy policy" not in (result.error_message or "")


async def test_unknown_context_window_fails_closed_when_enabled() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=None)
    _engine, result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(),
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_window_unavailable"


async def test_disabled_compilation_preserves_the_legacy_request() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=None)
    messages = [system_message(), user_message(OBJECTIVE_TEXT)]
    _engine, result = await run(provider, messages, settings=None)

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    request = provider.calls[0]
    assert request.messages == tuple(messages)
    assert request.estimated_input_tokens is None


async def test_tool_call_and_result_stay_linked_while_old_history_is_trimmed() -> None:
    old_text = "archived context " * 300
    provider = ScriptedProvider(lambda request: text_response(request), context_window_tokens=1200)
    messages = [
        system_message(),
        user_message(old_text),
        user_message(OBJECTIVE_TEXT),
        assistant_call("call-9"),
        tool_result_message("call-9"),
    ]
    _engine, result = await run(
        provider,
        messages,
        settings=RuntimeContextSettings(default_output_reserve_tokens=50),
    )

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    sent = provider.calls[0].messages
    texts = [
        block.text
        for message in sent
        for block in message.content
        if isinstance(block, TextContent)
    ]
    assert old_text not in texts
    assert OBJECTIVE_TEXT in texts

    assistant_positions = [
        index
        for index, message in enumerate(sent)
        if message.role is MessageRole.ASSISTANT and message.tool_calls
    ]
    assert len(assistant_positions) == 1
    assistant_index = assistant_positions[0]
    call_ids = [call.call_id for call in sent[assistant_index].tool_calls]
    assert call_ids == ["call-9"]
    tool_messages = [message for message in sent if message.role is MessageRole.TOOL]
    assert [message.tool_result.call_id for message in tool_messages if message.tool_result] == [
        "call-9"
    ]
    assert all(
        message.tool_result is not None and message.tool_result.call_id in call_ids
        for message in tool_messages
    )


async def test_pending_call_evidence_is_mandatory() -> None:
    provider = ScriptedProvider(lambda request: text_response(request), context_window_tokens=1200)
    _engine, result = await run(
        provider,
        [system_message(), user_message(OBJECTIVE_TEXT), assistant_call("call-7")],
        settings=RuntimeContextSettings(default_output_reserve_tokens=50),
    )

    assert result.state is RunState.COMPLETED
    sent = provider.calls[0].messages
    pending = [message for message in sent if message.tool_calls]
    assert [call.call_id for message in pending for call in message.tool_calls] == ["call-7"]

    refusing = ScriptedProvider(text_response, context_window_tokens=24)
    _engine, refused = await run(
        refusing,
        [system_message(), user_message(OBJECTIVE_TEXT), assistant_call("call-7")],
        settings=RuntimeContextSettings(default_output_reserve_tokens=4),
    )
    assert refusing.calls == []
    assert refused.state is RunState.FAILED
    assert refused.error_code == "context_budget_exceeded"


def test_assembly_derives_trusted_policy_and_untrusted_objective() -> None:
    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=2000,
        reserved_output_tokens=64,
    )
    by_kind = {segment.kind.value: segment for segment in assembled.compiled.ordered_segments}
    assert by_kind["policy"].trust.value == "trusted"
    assert by_kind["objective"].trust.value == "untrusted"
    assert by_kind["policy"].role is MessageRole.SYSTEM
    assert by_kind["objective"].role is MessageRole.USER
    assert assembled.input_tokens == (
        assembled.compiled.token_estimate - assembled.compiled.reserved_output
    )


def test_assembly_forwards_tool_schemas_whole_and_budgets_them() -> None:
    schema = ProviderToolSchema(
        name="fs.read",
        description="Read a bounded file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=2000,
        reserved_output_tokens=64,
        tool_schemas=(schema,),
    )
    assert assembled.tool_schemas == (schema,)
    assert assembled.compiled.tool_schema_refs == ("fs.read",)

    with pytest.raises(ContextBudgetExceededError):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=24,
            reserved_output_tokens=4,
            tool_schemas=(schema,),
        )


def test_assembly_requires_an_active_objective() -> None:
    with pytest.raises(ContextContractError):
        assemble_request_context(
            [system_message()],
            model_context_tokens=2000,
            reserved_output_tokens=64,
        )


def test_assembly_orders_messages_chronologically() -> None:
    assembled = assemble_request_context(
        [
            system_message(),
            user_message("earlier question"),
            user_message(OBJECTIVE_TEXT),
            assistant_call("call-3"),
            tool_result_message("call-3"),
        ],
        model_context_tokens=4000,
        reserved_output_tokens=64,
    )
    roles = [message.role for message in assembled.messages]
    assert roles == [
        MessageRole.SYSTEM,
        MessageRole.USER,
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    assert assembled.messages[1].content[0].text == "earlier question"  # type: ignore[union-attr]
    assert assembled.messages[2].content[0].text == OBJECTIVE_TEXT  # type: ignore[union-attr]
