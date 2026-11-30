"""Normalized stream lifecycle and bounded tool-fragment validation (YANTRA 5.4-5.6)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import TokenUsage
from yantra.providers.base import (
    FinishReason,
    ModelStreamEvent,
    ModelStreamEventType,
    ToolCallDelta,
)
from yantra.providers.stream_validation import (
    StreamValidationError,
    StreamValidationLimits,
    StreamViolation,
    ValidatedStream,
    validate_stream,
)

REQUEST_ID: UUID = uuid4()
PROVIDER_ID = "openai"


def event(
    event_type: ModelStreamEventType,
    *,
    request_id: UUID = REQUEST_ID,
    provider_id: str = PROVIDER_ID,
    model_id: str = "gpt-x",
    text_delta: str | None = None,
    tool_call_delta: ToolCallDelta | None = None,
    usage: TokenUsage | None = None,
    finish_reason: FinishReason | None = None,
) -> ModelStreamEvent:
    return ModelStreamEvent(
        event_type=event_type,
        request_id=request_id,
        provider_id=provider_id,
        model_id=model_id,
        text_delta=text_delta,
        tool_call_delta=tool_call_delta,
        usage=usage,
        finish_reason=finish_reason,
    )


def start(*, model_id: str = "gpt-x") -> ModelStreamEvent:
    return event(ModelStreamEventType.RESPONSE_STARTED, model_id=model_id)


def text(delta: str) -> ModelStreamEvent:
    return event(ModelStreamEventType.TEXT_DELTA, text_delta=delta)


def tool(
    index: int = 0,
    *,
    arguments: str = "",
    call_id: str | None = None,
    name: str | None = None,
) -> ModelStreamEvent:
    return event(
        ModelStreamEventType.TOOL_CALL_DELTA,
        tool_call_delta=ToolCallDelta(
            index=index, call_id=call_id, name_delta=name, arguments_delta=arguments
        ),
    )


def usage(input_tokens: int = 3, output_tokens: int = 5) -> ModelStreamEvent:
    return event(
        ModelStreamEventType.USAGE,
        usage=TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
    )


def completed(finish: FinishReason = FinishReason.STOP) -> ModelStreamEvent:
    return event(ModelStreamEventType.RESPONSE_COMPLETED, finish_reason=finish)


def failed() -> ModelStreamEvent:
    return event(ModelStreamEventType.RESPONSE_FAILED, finish_reason=FinishReason.UNKNOWN)


async def replay(events: Sequence[ModelStreamEvent]) -> AsyncIterator[ModelStreamEvent]:
    for item in events:
        yield item


async def collect(
    events: Sequence[ModelStreamEvent],
    *,
    limits: StreamValidationLimits | None = None,
    request_id: UUID = REQUEST_ID,
    provider_id: str = PROVIDER_ID,
) -> tuple[list[ModelStreamEvent], ValidatedStream]:
    stream = ValidatedStream(
        replay(events), request_id=request_id, provider_id=provider_id, limits=limits
    )
    received = [item async for item in stream]
    return received, stream


async def test_valid_text_stream_passes_and_preserves_refined_model_id() -> None:
    events = [start(model_id="gpt-x"), text("he"), text("llo"), usage(), completed()]

    received, stream = await collect(events)

    assert received == events
    summary = stream.summary
    assert summary is not None
    assert summary.request_id == REQUEST_ID
    assert summary.provider_id == PROVIDER_ID
    assert summary.observed_model_ids == ("gpt-x",)
    assert summary.event_count == 5
    assert summary.finish_reason is FinishReason.STOP
    assert summary.failed is False
    assert summary.arguments_validated is False


async def test_provider_refined_model_id_is_preserved_not_rejected() -> None:
    events = [
        start(model_id="gpt-x"),
        event(ModelStreamEventType.TEXT_DELTA, text_delta="hi", model_id="gpt-x-2026-01-01"),
        event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            finish_reason=FinishReason.STOP,
            model_id="gpt-x-2026-01-01",
        ),
    ]

    _, stream = await collect(events)

    summary = stream.summary
    assert summary is not None
    assert summary.model_id == "gpt-x-2026-01-01"
    assert summary.observed_model_ids == ("gpt-x", "gpt-x-2026-01-01")


async def test_foreign_request_identity_is_rejected() -> None:
    events = [start(), event(ModelStreamEventType.TEXT_DELTA, text_delta="x", request_id=uuid4())]

    with pytest.raises(StreamValidationError) as raised:
        await collect(events)

    assert raised.value.violation is StreamViolation.IDENTITY_MISMATCH


async def test_foreign_provider_identity_is_rejected() -> None:
    events = [start(), event(ModelStreamEventType.TEXT_DELTA, text_delta="x", provider_id="other")]

    with pytest.raises(StreamValidationError) as raised:
        await collect(events)

    assert raised.value.violation is StreamViolation.IDENTITY_MISMATCH


async def test_delta_before_start_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([text("x"), completed()])

    assert raised.value.violation is StreamViolation.EVENT_ORDER


async def test_duplicate_start_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), text("x"), start()])

    assert raised.value.violation is StreamViolation.EVENT_ORDER


async def test_second_terminal_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), completed(), completed()])

    assert raised.value.violation is StreamViolation.POST_TERMINAL_EVENT


async def test_event_after_terminal_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), completed(), text("late")])

    assert raised.value.violation is StreamViolation.POST_TERMINAL_EVENT


async def test_exhaustion_before_terminal_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), text("partial")])

    assert raised.value.violation is StreamViolation.MISSING_TERMINAL


async def test_empty_stream_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([])

    assert raised.value.violation is StreamViolation.MISSING_TERMINAL


async def test_event_count_limit_is_enforced() -> None:
    limits = StreamValidationLimits(max_events=2)

    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), text("a"), completed()], limits=limits)

    assert raised.value.violation is StreamViolation.EVENT_LIMIT


async def test_tool_index_limit_is_enforced() -> None:
    limits = StreamValidationLimits(max_tool_index=1)

    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), tool(index=5)], limits=limits)

    assert raised.value.violation is StreamViolation.TOOL_INDEX_LIMIT


async def test_tool_count_limit_is_enforced() -> None:
    limits = StreamValidationLimits(max_tool_calls=1)

    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), tool(index=0), tool(index=1)], limits=limits)

    assert raised.value.violation is StreamViolation.TOOL_COUNT_LIMIT


async def test_argument_bytes_are_counted_as_utf8_before_retention() -> None:
    limits = StreamValidationLimits(max_argument_bytes_per_call=4, max_total_argument_bytes=16)

    with pytest.raises(StreamValidationError) as raised:
        await collect(
            [start(), tool(arguments="é"), tool(arguments="é"), tool(arguments="é")],
            limits=limits,
        )

    assert raised.value.violation is StreamViolation.ARGUMENT_SIZE_LIMIT
    assert "é" not in str(raised.value)


async def test_total_argument_bytes_limit_spans_tool_calls() -> None:
    limits = StreamValidationLimits(
        max_argument_bytes_per_call=4,
        max_total_argument_bytes=6,
        max_tool_calls=2,
    )

    with pytest.raises(StreamValidationError) as raised:
        await collect(
            [
                start(),
                tool(index=0, arguments="éé"),
                tool(index=1, arguments="éé"),
            ],
            limits=limits,
        )

    assert raised.value.violation is StreamViolation.ARGUMENT_SIZE_LIMIT


async def test_split_tool_json_is_assembled_for_validation_only() -> None:
    events = [
        start(),
        tool(index=0, call_id="call_1", name="read_file", arguments='{"path": "a.txt", "mode": '),
        tool(index=0, arguments='"read"}'),
        completed(FinishReason.TOOL_CALLS),
    ]

    received, stream = await collect(events)

    assert received == events
    summary = stream.summary
    assert summary is not None
    assert summary.arguments_validated is True
    assert summary.finish_reason is FinishReason.TOOL_CALLS
    assert len(summary.tool_calls) == 1
    proposal = summary.tool_calls[0]
    assert proposal.index == 0
    assert proposal.call_id == "call_1"
    assert proposal.name == "read_file"
    assert proposal.fully_identified is True
    assert proposal.arguments == {"path": "a.txt", "mode": "read"}
    assert proposal.argument_bytes == len('{"path": "a.txt", "mode": "read"}')


async def test_truncated_proposal_cannot_assert_tool_call_completion() -> None:
    events = [
        start(),
        tool(index=0, call_id="call_1", name="read_file", arguments='{"path": "secret-value",'),
        tool(index=0, arguments=' "mode": '),
        completed(FinishReason.TOOL_CALLS),
    ]

    with pytest.raises(StreamValidationError) as raised:
        await collect(events)

    assert raised.value.violation is StreamViolation.INVALID_TOOL_ARGUMENTS
    assert raised.value.code == "provider_protocol_error"
    assert "secret-value" not in str(raised.value)


async def test_non_object_tool_arguments_are_rejected() -> None:
    events = [
        start(),
        tool(index=0, call_id="call_1", name="read_file", arguments="[1, 2]"),
        completed(FinishReason.TOOL_CALLS),
    ]

    with pytest.raises(StreamValidationError) as raised:
        await collect(events)

    assert raised.value.violation is StreamViolation.INVALID_TOOL_ARGUMENTS


async def test_unidentified_proposal_cannot_claim_tool_call_completion() -> None:
    events = [start(), tool(name="read_file", arguments="{}"), completed(FinishReason.TOOL_CALLS)]
    with pytest.raises(StreamValidationError) as raised:
        await collect(events)
    assert raised.value.violation is StreamViolation.INVALID_TOOL_ARGUMENTS


async def test_duplicate_tool_ids_across_indices_are_rejected() -> None:
    events = [
        start(),
        tool(index=0, call_id="duplicate", name="read_file", arguments="{}"),
        tool(index=1, call_id="duplicate", name="read_file", arguments="{}"),
        completed(FinishReason.TOOL_CALLS),
    ]
    with pytest.raises(StreamValidationError) as raised:
        await collect(events)
    assert raised.value.violation is StreamViolation.TOOL_IDENTITY_CONFLICT


async def test_length_truncated_proposal_is_partial_evidence_not_completion() -> None:
    events = [
        start(),
        tool(index=0, call_id="call_1", name="read_file", arguments='{"path": "a.txt",'),
        completed(FinishReason.LENGTH),
    ]

    _, stream = await collect(events)

    summary = stream.summary
    assert summary is not None
    assert summary.finish_reason is FinishReason.LENGTH
    assert summary.arguments_validated is False
    assert summary.failed is False
    proposal = summary.tool_calls[0]
    assert proposal.fully_identified is True
    assert proposal.arguments is None
    assert proposal.argument_bytes > 0


async def test_failed_stream_retains_presentation_deltas_without_completion() -> None:
    events = [start(), text("partial"), tool(index=0, arguments='{"a":'), failed()]

    received, stream = await collect(events)

    assert received == events
    summary = stream.summary
    assert summary is not None
    assert summary.failed is True
    assert summary.arguments_validated is False
    assert summary.text_chars == len("partial")
    assert summary.tool_calls[0].arguments is None


async def test_tool_delta_without_payload_is_rejected() -> None:
    with pytest.raises(StreamValidationError) as raised:
        await collect([start(), event(ModelStreamEventType.TOOL_CALL_DELTA)])

    assert raised.value.violation is StreamViolation.INVALID_EVENT_PAYLOAD


async def test_conflicting_call_identity_is_rejected() -> None:
    events = [
        start(),
        tool(index=0, call_id="call_1", name="read_file"),
        tool(index=0, call_id="call_2"),
    ]

    with pytest.raises(StreamValidationError) as raised:
        await collect(events)

    assert raised.value.violation is StreamViolation.TOOL_IDENTITY_CONFLICT


async def test_invalid_limits_are_rejected() -> None:
    with pytest.raises(ValueError):
        StreamValidationLimits(max_events=0)
    with pytest.raises(ValueError):
        StreamValidationLimits(max_argument_bytes_per_call=8, max_total_argument_bytes=4)


async def test_cancellation_closes_owned_iterator() -> None:
    closed = asyncio.Event()

    async def source() -> AsyncIterator[ModelStreamEvent]:
        try:
            yield start()
            await asyncio.sleep(3600)
        finally:
            closed.set()

    stream = ValidatedStream(source(), request_id=REQUEST_ID, provider_id=PROVIDER_ID)
    assert (await stream.__anext__()).event_type is ModelStreamEventType.RESPONSE_STARTED

    pending = asyncio.create_task(stream.__anext__())
    await asyncio.sleep(0.05)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert closed.is_set()
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()


async def test_aclose_closes_unfinished_source_without_asserting_completion() -> None:
    closed = False

    async def source() -> AsyncIterator[ModelStreamEvent]:
        nonlocal closed
        try:
            yield start()
            yield text("x")
        finally:
            closed = True

    stream = ValidatedStream(source(), request_id=REQUEST_ID, provider_id=PROVIDER_ID)
    async for _ in stream:
        break

    await stream.aclose()

    assert closed is True
    assert stream.summary is None
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()


async def test_validate_stream_returns_summary_after_terminal() -> None:
    summary = await validate_stream(
        replay([start(), text("ok"), completed()]),
        request_id=REQUEST_ID,
        provider_id=PROVIDER_ID,
    )

    assert summary.event_count == 3
    assert summary.finish_reason is FinishReason.STOP
