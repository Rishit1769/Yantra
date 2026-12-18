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
from pydantic import BaseModel, ValidationError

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
from yantra.tools import (
    ExecutionMode,
    SideEffect,
    ToolDefinition,
    ToolRegistry,
)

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


# ---------------------------------------------------------------------------
# Selective schema disclosure (dream_build 7.2 / 7.5)
# ---------------------------------------------------------------------------


class FixedSchemaCostEstimator:
    """Deterministic estimator keyed by the exact schema name in canonical JSON."""

    def __init__(self, costs: dict[str, int]) -> None:
        self._costs = costs

    def estimate(self, text: str) -> int:
        for name, cost in self._costs.items():
            if f'"{name}"' in text:
                return cost
        return 1


def tool_schema(name: str, description: str) -> ProviderToolSchema:
    return ProviderToolSchema(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
    )


def optional_schemas() -> tuple[ProviderToolSchema, ...]:
    report = tool_schema("report.read", "Read a report")
    shell = tool_schema(
        "shell.exec",
        "Execute a shell command to summarize the finance report for the operator",
    )
    mail = tool_schema("mail.send", "Send mail")
    return (report, shell, mail)


def test_standalone_assembly_keeps_the_required_default() -> None:
    schemas = (
        tool_schema("a.one", "alpha"),
        tool_schema("b.two", "beta"),
        tool_schema("c.three", "gamma"),
    )
    estimator = FixedSchemaCostEstimator({"a.one": 10, "b.two": 10, "c.three": 10})

    # Input capacity is 20: mandatory policy/objective (2) plus three required
    # schemas (30) cannot fit, so the legacy call fails closed.
    with pytest.raises(ContextBudgetExceededError):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=25,
            reserved_output_tokens=5,
            tool_schemas=schemas,
            estimator=estimator,
        )

    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=25,
        reserved_output_tokens=5,
        tool_schemas=schemas,
        required_tool_names=(),
        estimator=estimator,
    )
    assert [schema.name for schema in assembled.tool_schemas] == ["a.one"]
    assert len(assembled.compiled.omitted_refs) == 2


def test_optional_schema_selection_is_deterministic_and_match_first() -> None:
    schemas = optional_schemas()
    estimator = FixedSchemaCostEstimator({"report.read": 20, "shell.exec": 5, "mail.send": 5})
    kwargs: dict[str, Any] = {
        "model_context_tokens": 40,
        "reserved_output_tokens": 10,
        "tool_schemas": schemas,
        "required_tool_names": ("report.read",),
        "estimator": estimator,
    }

    first = assemble_request_context([system_message(), user_message(OBJECTIVE_TEXT)], **kwargs)
    second = assemble_request_context([system_message(), user_message(OBJECTIVE_TEXT)], **kwargs)

    # report.read is mandatory; shell.exec matches the objective (four shared
    # words) so it outranks the equally cheap but unmatched mail.send.
    assert [schema.name for schema in first.tool_schemas] == ["report.read", "shell.exec"]
    assert first.compiled.omitted_refs == ("s0001",)
    assert first.compiled.context_hash == second.compiled.context_hash
    assert first.tool_schemas == second.tool_schemas


def test_authorized_capability_tag_match_changes_optional_rank_under_budget() -> None:
    alpha = tool_schema("alpha.tool", "Generic helper")
    beta = tool_schema("beta.tool", "Other helper")
    estimator = FixedSchemaCostEstimator({"alpha.tool": 10, "beta.tool": 10})
    objective = "summarize finance report"
    kwargs: dict[str, Any] = {
        "model_context_tokens": 25,
        "reserved_output_tokens": 5,
        "tool_schemas": (alpha, beta),
        "required_tool_names": (),
        "estimator": estimator,
    }

    baseline = assemble_request_context([system_message(), user_message(objective)], **kwargs)
    tagged = assemble_request_context(
        [system_message(), user_message(objective)],
        settings=RuntimeContextSettings(tool_capability_tags={"beta.tool": ("Finance", "report")}),
        **kwargs,
    )
    reordered = assemble_request_context(
        [system_message(), user_message(objective)],
        settings=RuntimeContextSettings(tool_capability_tags={"beta.tool": ("report", "FINANCE")}),
        **kwargs,
    )

    assert [schema.name for schema in baseline.tool_schemas] == ["alpha.tool"]
    assert [schema.name for schema in tagged.tool_schemas] == ["beta.tool"]
    assert tagged.tool_schemas == (beta,)
    assert tagged.compiled.context_hash != baseline.compiled.context_hash
    assert reordered.tool_schemas == tagged.tool_schemas
    assert reordered.compiled.context_hash == tagged.compiled.context_hash
    wire = tagged.tool_schemas[0].model_dump_json()
    assert "finance" not in wire and "capability" not in wire


def test_capability_tags_refine_optional_rank_without_replacing_required_schemas() -> None:
    required = tool_schema("report.read", "Read a report")
    alpha = tool_schema("alpha.tool", "Generic helper")
    beta = tool_schema("beta.tool", "Other helper")
    estimator = FixedSchemaCostEstimator({"report.read": 5, "alpha.tool": 10, "beta.tool": 10})
    assembled = assemble_request_context(
        [system_message(), user_message("summarize finance report")],
        model_context_tokens=31,
        reserved_output_tokens=5,
        tool_schemas=(required, alpha, beta),
        required_tool_names=("report.read",),
        settings=RuntimeContextSettings(
            tool_capability_tags={
                "beta.tool": ("finance", "report"),
                "alpha.tool": ("summarize",),
            }
        ),
        estimator=estimator,
    )

    assert [schema.name for schema in assembled.tool_schemas] == ["report.read", "beta.tool"]
    assert assembled.tool_schemas[0] == required
    assert set(assembled.compiled.tool_schema_refs) == {"report.read", "beta.tool"}
    assert "alpha.tool" not in assembled.compiled.tool_schema_refs


def test_unauthorized_or_missing_capability_tags_disclose_nothing() -> None:
    alpha = tool_schema("alpha.tool", "Generic helper")
    beta = tool_schema("beta.tool", "Other helper")
    estimator = FixedSchemaCostEstimator({"alpha.tool": 10, "beta.tool": 10})
    kwargs: dict[str, Any] = {
        "model_context_tokens": 25,
        "reserved_output_tokens": 5,
        "tool_schemas": (alpha, beta),
        "required_tool_names": (),
        "estimator": estimator,
    }
    baseline = assemble_request_context(
        [system_message(), user_message("summarize finance report")], **kwargs
    )
    tagged = assemble_request_context(
        [system_message(), user_message("summarize finance report")],
        settings=RuntimeContextSettings(
            tool_capability_tags={
                "shell.exec": ("finance", "report"),
                "unknown.tool": ("summarize",),
            }
        ),
        **kwargs,
    )

    assert baseline.tool_schemas == (alpha,)
    assert tagged.tool_schemas == baseline.tool_schemas
    assert tagged.compiled.context_hash == baseline.compiled.context_hash
    assert "shell.exec" not in tagged.compiled.tool_schema_refs
    assert "unknown.tool" not in tagged.compiled.tool_schema_refs


def test_absent_capability_tags_preserve_established_ranking() -> None:
    schemas = optional_schemas()
    estimator = FixedSchemaCostEstimator({"report.read": 20, "shell.exec": 5, "mail.send": 5})
    kwargs: dict[str, Any] = {
        "model_context_tokens": 40,
        "reserved_output_tokens": 10,
        "tool_schemas": schemas,
        "required_tool_names": ("report.read",),
        "estimator": estimator,
    }
    plain = assemble_request_context([system_message(), user_message(OBJECTIVE_TEXT)], **kwargs)
    default_settings = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(),
        **kwargs,
    )
    empty_settings = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        settings=RuntimeContextSettings(tool_capability_tags={}),
        **kwargs,
    )

    assert plain.tool_schemas == default_settings.tool_schemas == empty_settings.tool_schemas
    assert (
        plain.compiled.context_hash
        == default_settings.compiled.context_hash
        == empty_settings.compiled.context_hash
    )
    assert [schema.name for schema in plain.tool_schemas] == ["report.read", "shell.exec"]
    assert plain.compiled.omitted_refs == ("s0001",)


@pytest.mark.parametrize(
    "tags",
    [
        ["not", "a", "mapping"],
        {"not a tool": ("finance",)},
        {"alpha.tool": "finance"},
        {"alpha.tool": ("bad tag",)},
        {"alpha.tool": ("",)},
        {"alpha.tool": ("x" * 65,)},
        {"alpha.tool": (123,)},
        {"alpha.tool": tuple(f"tag{index}" for index in range(17))},
        {f"tool{index}": ("finance",) for index in range(129)},
    ],
)
def test_invalid_or_excessive_capability_tag_metadata_is_refused(tags: object) -> None:
    with pytest.raises(ValidationError):
        RuntimeContextSettings(tool_capability_tags=tags)  # type: ignore[arg-type]


def test_context_rechecks_capability_tags_after_settings_are_copied() -> None:
    settings = RuntimeContextSettings().model_copy(
        update={"tool_capability_tags": {"alpha.tool": ("x" * 65,)}}
    )
    with pytest.raises(ContextContractError, match="host metadata contract"):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=100,
            reserved_output_tokens=10,
            tool_schemas=(tool_schema("alpha.tool", "Generic helper"),),
            required_tool_names=(),
            settings=settings,
        )


def test_optional_schema_rank_survives_the_priority_ceiling() -> None:
    preferred = tuple(tool_schema(f"a.tool{index:03}", "") for index in range(100))
    better = tool_schema("b.tool", "")
    worse = tool_schema("z.tool", "")
    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=109,
        reserved_output_tokens=5,
        tool_schemas=(worse, better, *preferred),
        required_tool_names=(),
        estimator=FixedSchemaCostEstimator({"b.tool": 2, "z.tool": 2}),
    )
    assert better in assembled.tool_schemas
    assert worse not in assembled.tool_schemas


def test_required_schema_that_does_not_fit_fails_before_selection() -> None:
    report = tool_schema("report.read", "Read a report")
    shell = tool_schema("shell.exec", "Execute a command")
    estimator = FixedSchemaCostEstimator({"report.read": 50, "shell.exec": 1})

    with pytest.raises(ContextBudgetExceededError):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=40,
            reserved_output_tokens=10,
            tool_schemas=(report, shell),
            required_tool_names=("report.read",),
            estimator=estimator,
        )


def test_required_name_excluded_by_policy_is_never_exposed() -> None:
    report = tool_schema("report.read", "Read the finance report")
    mail = tool_schema("mail.send", "Send mail")
    estimator = FixedSchemaCostEstimator({"report.read": 20, "mail.send": 5})

    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=40,
        reserved_output_tokens=10,
        tool_schemas=(report, mail),
        required_tool_names=("shell.exec",),
        estimator=estimator,
    )

    assert "shell.exec" not in assembled.compiled.tool_schema_refs
    assert {schema.name for schema in assembled.tool_schemas} == {"report.read", "mail.send"}


def test_invalid_required_names_are_refused() -> None:
    with pytest.raises(ContextContractError):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=2000,
            reserved_output_tokens=64,
            tool_schemas=(tool_schema("report.read", "Read"),),
            required_tool_names=("not a tool name",),
        )
    with pytest.raises(ValidationError):
        RuntimeContextSettings(required_tool_names=frozenset({"not a tool name"}))


def registry_with(*definitions: tuple[str, str]) -> ToolRegistry:
    class Input(BaseModel):
        text: str = ""

    def handler(arguments: Input) -> Input:
        return arguments

    registry = ToolRegistry()
    for name, description in definitions:
        registry.register(
            ToolDefinition(
                name=name,
                description=description,
                input_model=Input,
                executor=handler,
                execution_mode=ExecutionMode.SYNC,
                side_effect=SideEffect.READ_ONLY,
            )
        )
    return registry


async def test_runtime_forwards_required_and_ranked_optional_schemas() -> None:
    provider = ScriptedProvider(text_response)
    engine = AgentExecutionEngine(
        ModelGateway(_registry(provider)),
        registry_with(
            ("report.read", "Read the finance report"),
            ("mail.send", "Send an email"),
            ("shell.exec", "Execute a shell command"),
        ),
        context_settings=RuntimeContextSettings(
            default_output_reserve_tokens=64,
            required_tool_names=frozenset({"report.read"}),
        ),
    )
    result = await engine.run(
        config_for(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            tool_names=("report.read", "mail.send"),
        )
    )

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    names = {schema.name for schema in provider.calls[0].tools}
    assert names == {"report.read", "mail.send"}
    assert "shell.exec" not in names
    assert provider.calls[0].estimated_input_tokens is not None


async def test_runtime_required_schema_overflow_makes_zero_provider_calls() -> None:
    provider = ScriptedProvider(text_response, context_window_tokens=300)
    engine = AgentExecutionEngine(
        ModelGateway(_registry(provider)),
        registry_with(("big.tool", "x" * 2000)),
        context_settings=RuntimeContextSettings(
            default_output_reserve_tokens=64,
            required_tool_names=frozenset({"big.tool"}),
        ),
    )
    result = await engine.run(
        config_for([system_message(), user_message(OBJECTIVE_TEXT)], tool_names=("big.tool",))
    )

    assert provider.calls == []
    assert result.state is RunState.FAILED
    assert result.error_code == "context_budget_exceeded"
    assert result.termination_reason is AgentTerminationReason.TOKEN_BUDGET


def _registry(provider: ScriptedProvider) -> ProviderRegistry:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return providers
