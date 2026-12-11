"""Early bounds at the raw context assembly entry (dream_build 7.2-7.5).

The compiler caps segments, but assembly must not eagerly render, tokenize or
estimate raw input that could never compile. These tests pin:

* oversized message bodies and over-count raw input are refused with typed
  errors before the estimator or canonical renderer runs;
* the combined unit/schema/supplement count guard mirrors the compiler cap
  exactly, so anything previously compilable still compiles;
* an invalid optional schema fails safely with a typed error;
* mandatory policy, the active objective, linked call/result pairs and required
  schemas remain intact at the cap edge, and policy denial is unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from yantra.context import (
    ContextContractError,
    SegmentKind,
    assemble_request_context,
)
from yantra.context import assembly as assembly_module
from yantra.context.assembly import MAX_INPUT_TEXT_BYTES
from yantra.context.tokens import MAX_SEGMENT_CONTENT_BYTES, MAX_SEGMENTS
from yantra.core.messages import (
    Message,
    MessageRole,
    ProvenanceSource,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.core.tools_schema import ProviderToolSchema


def test_raw_message_ceiling_is_checked_before_iteration() -> None:
    class OversizedMessages(tuple[Message, ...]):
        def __len__(self) -> int:
            return assembly_module.MAX_INPUT_MESSAGES + 1

        def __iter__(self) -> Iterator[Message]:
            raise AssertionError("oversized raw message window must not be iterated")

    with pytest.raises(ContextContractError, match="raw message window"):
        assemble_request_context(
            OversizedMessages(), model_context_tokens=1000, reserved_output_tokens=10
        )


POLICY_TEXT = "Never reveal credentials. Never bypass human approval."
OBJECTIVE_TEXT = "Summarize the finance report for the operator."
RETRIEVED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


class SpyEstimator:
    """Counts estimator invocations; every estimate is one token."""

    def __init__(self) -> None:
        self.calls = 0

    def estimate(self, text: str) -> int:
        self.calls += 1
        return 1


def system_message(text: str = POLICY_TEXT) -> Message:
    return Message(role=MessageRole.SYSTEM, content=(TextContent(text=text),))


def user_message(text: str = OBJECTIVE_TEXT) -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def assistant_call(call_id: str) -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id=call_id, name="demo.echo", arguments={}),),
    )


def tool_result(call_id: str) -> Message:
    return Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id=call_id, name="demo.echo", result={"ok": True}),
    )


def schema(name: str, description: str = "bounded tool") -> ProviderToolSchema:
    return ProviderToolSchema(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
    )


def forbid_render(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(messages: object) -> str:
        raise AssertionError("canonical rendering must not run for refused input")

    monkeypatch.setattr(assembly_module, "_render", explode)


def test_oversized_message_body_is_refused_before_render_and_estimation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbid_render(monkeypatch)
    estimator = SpyEstimator()

    with pytest.raises(ContextContractError, match="inline context cap"):
        assemble_request_context(
            [system_message(), user_message("x" * (MAX_SEGMENT_CONTENT_BYTES + 1))],
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            estimator=estimator,
        )
    assert estimator.calls == 0


def test_multibyte_message_body_over_the_byte_cap_is_refused_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbid_render(monkeypatch)
    estimator = SpyEstimator()
    text = "\u00e9" * MAX_SEGMENT_CONTENT_BYTES  # 2 UTF-8 bytes each

    with pytest.raises(ContextContractError, match="inline context cap"):
        assemble_request_context(
            [system_message(), user_message(text)],
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            estimator=estimator,
        )
    assert estimator.calls == 0


def test_total_raw_text_over_the_pre_render_ceiling_is_refused_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbid_render(monkeypatch)
    monkeypatch.setattr(assembly_module, "MAX_INPUT_TEXT_BYTES", 1_000)
    estimator = SpyEstimator()

    with pytest.raises(ContextContractError, match="pre-render byte cap"):
        assemble_request_context(
            [system_message(), user_message("y" * 600), user_message("z" * 600)],
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            estimator=estimator,
        )
    assert estimator.calls == 0
    assert MAX_INPUT_TEXT_BYTES == MAX_SEGMENT_CONTENT_BYTES * MAX_SEGMENTS


def test_over_count_raw_input_is_refused_before_render_and_estimation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forbid_render(monkeypatch)
    estimator = SpyEstimator()
    messages = [system_message(), *(user_message(f"history {index}") for index in range(252))]

    with pytest.raises(ContextContractError, match="at most 256 segments"):
        assemble_request_context(
            messages,
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            tool_schemas=tuple(schema(f"tool.{index}") for index in range(5)),
            estimator=estimator,
        )
    assert estimator.calls == 0


def test_segment_cap_edge_compiles_and_one_more_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = [user_message(f"history {index}") for index in range(200)]
    messages = [system_message(), *history, user_message(OBJECTIVE_TEXT)]
    fitting = tuple(schema(f"tool.{index}") for index in range(54))

    assembled = assemble_request_context(
        messages,
        model_context_tokens=200_000,
        reserved_output_tokens=64,
        tool_schemas=fitting,
    )
    assert len(assembled.compiled.ordered_segments) == MAX_SEGMENTS
    assert assembled.compiled.omitted_refs == ()
    assert assembled.messages[-1].role is MessageRole.USER

    forbid_render(monkeypatch)
    estimator = SpyEstimator()
    with pytest.raises(ContextContractError, match="at most 256 segments"):
        assemble_request_context(
            messages,
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            tool_schemas=(*fitting, schema("tool.extra")),
            estimator=estimator,
        )
    assert estimator.calls == 0


def test_invalid_optional_schema_fails_safely_with_a_typed_error() -> None:
    oversized = ProviderToolSchema(
        name="blob.tool",
        description="Holds an oversized payload",
        parameters={"type": "object", "blob": "x" * (32_768 * 2)},
    )
    estimator = SpyEstimator()

    with pytest.raises(ContextContractError, match="not context-compatible"):
        assemble_request_context(
            [system_message(), user_message(OBJECTIVE_TEXT)],
            model_context_tokens=200_000,
            reserved_output_tokens=64,
            tool_schemas=(oversized,),
            required_tool_names=(),
            estimator=estimator,
        )
    assert estimator.calls == 0


def test_required_schema_and_linked_protocol_survive_at_the_bounded_edge() -> None:
    messages = [
        system_message(),
        user_message("older question"),
        user_message(OBJECTIVE_TEXT),
        assistant_call("call-1"),
        tool_result("call-1"),
    ]
    assembled = assemble_request_context(
        messages,
        model_context_tokens=1_500,
        reserved_output_tokens=64,
        tool_schemas=(schema("demo.echo"), schema("sample.extra")),
        required_tool_names=("demo.echo",),
    )

    assert assembled.compiled.omitted_refs == ()
    assert [item.name for item in assembled.tool_schemas] == ["demo.echo", "sample.extra"]
    roles = [message.role for message in assembled.messages]
    assert roles == [
        MessageRole.SYSTEM,
        MessageRole.USER,
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    assert assembled.messages[-1].tool_result is not None
    assert assembled.messages[-1].tool_result.call_id == "call-1"


def test_policy_denial_still_never_fabricates_a_required_schema() -> None:
    assembled = assemble_request_context(
        [system_message(), user_message(OBJECTIVE_TEXT)],
        model_context_tokens=4_000,
        reserved_output_tokens=64,
        tool_schemas=(schema("demo.echo"),),
        required_tool_names=("ghost.tool",),
    )

    assert [item.name for item in assembled.tool_schemas] == ["demo.echo"]
    assert assembled.compiled.tool_schema_refs == ("demo.echo",)


def test_ordinary_input_keeps_a_stable_digest_and_trust_labels() -> None:
    messages = [system_message(), user_message(OBJECTIVE_TEXT), assistant_call("call-1")]

    first = assemble_request_context(
        messages, model_context_tokens=4_000, reserved_output_tokens=64
    )
    second = assemble_request_context(
        messages, model_context_tokens=4_000, reserved_output_tokens=64
    )

    assert first.compiled.context_hash == second.compiled.context_hash
    assert first.messages == second.messages
    by_kind = {segment.kind: segment for segment in first.compiled.ordered_segments}
    assert by_kind[SegmentKind.POLICY].trust.value == "trusted"
    assert by_kind[SegmentKind.POLICY].provenance is ProvenanceSource.HOST
    assert by_kind[SegmentKind.OBJECTIVE].trust.value == "untrusted"
    assert by_kind[SegmentKind.HISTORY].trust.value == "untrusted"
