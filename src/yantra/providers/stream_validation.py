"""Bounded validation of normalized provider stream lifecycles (specification 5.4-5.6).

``ValidatedStream`` wraps a provider adapter's ``AsyncIterator[ModelStreamEvent]``
and enforces the normalized lifecycle before a consumer sees an event: a single
``response_started`` precedes every delta, exactly one terminal completion or
failure ends the stream, no event follows it, and tool-call fragments stay
inside byte, count and index bounds.

Fragments are assembled only to validate canonical JSON arguments for a
completed ``tool_calls`` finish. The validator never dispatches tools, and its
diagnostics report counts and indices only, never stream payloads.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, NoReturn, cast
from uuid import UUID

from pydantic import JsonValue

from yantra.core.errors import ProviderProtocolError
from yantra.core.serialization import CanonicalJSONError, canonical_json_loads
from yantra.providers.base import (
    FinishReason,
    ModelStreamEvent,
    ModelStreamEventType,
    ToolCallDelta,
)

_TERMINAL_EVENTS: Final[frozenset[ModelStreamEventType]] = frozenset(
    {ModelStreamEventType.RESPONSE_COMPLETED, ModelStreamEventType.RESPONSE_FAILED}
)


class StreamViolation(StrEnum):
    """Stable validation categories; each maps to one protocol rule."""

    IDENTITY_MISMATCH = "identity_mismatch"
    EVENT_ORDER = "event_order"
    MISSING_TERMINAL = "missing_terminal"
    POST_TERMINAL_EVENT = "post_terminal_event"
    INVALID_EVENT_PAYLOAD = "invalid_event_payload"
    EVENT_LIMIT = "event_limit"
    TOOL_INDEX_LIMIT = "tool_index_limit"
    TOOL_COUNT_LIMIT = "tool_count_limit"
    TOOL_IDENTITY_CONFLICT = "tool_identity_conflict"
    ARGUMENT_SIZE_LIMIT = "argument_size_limit"
    INVALID_TOOL_ARGUMENTS = "invalid_tool_arguments"


class StreamValidationError(ProviderProtocolError):
    """Protocol violation carrying a bounded, payload-free category and message."""

    def __init__(
        self,
        message: str,
        *,
        violation: StreamViolation,
        provider_id: str | None = None,
    ) -> None:
        self.violation = violation
        super().__init__(message, provider_id=provider_id)


@dataclass(frozen=True, slots=True)
class StreamValidationLimits:
    """Hard bounds applied before events or fragments are retained."""

    max_events: int = 4096
    max_tool_calls: int = 64
    max_tool_index: int = 255
    max_argument_bytes_per_call: int = 131_072
    max_total_argument_bytes: int = 524_288
    max_arguments_depth: int = 32
    max_arguments_items: int = 10_000

    def __post_init__(self) -> None:
        for name in (
            "max_events",
            "max_tool_calls",
            "max_argument_bytes_per_call",
            "max_total_argument_bytes",
            "max_arguments_depth",
            "max_arguments_items",
        ):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_tool_index < 0:
            raise ValueError("max_tool_index must be non-negative")
        if self.max_total_argument_bytes < self.max_argument_bytes_per_call:
            raise ValueError("max_total_argument_bytes must cover one tool call")


@dataclass(frozen=True, slots=True)
class AssembledToolCall:
    """Validation-only view of one tool proposal; never dispatched by this module."""

    index: int
    call_id: str | None
    name: str | None
    argument_bytes: int
    fully_identified: bool
    arguments: JsonValue | None


@dataclass(frozen=True, slots=True)
class StreamValidationSummary:
    """Lifecycle evidence for a terminated stream; absent values stay unknown."""

    request_id: UUID
    provider_id: str
    model_id: str
    observed_model_ids: tuple[str, ...]
    event_count: int
    finish_reason: FinishReason | None
    failed: bool
    arguments_validated: bool
    text_chars: int
    tool_calls: tuple[AssembledToolCall, ...]


@dataclass(slots=True)
class _ToolAssembly:
    index: int
    call_id: str | None = None
    name: str | None = None
    argument_parts: list[str] = field(default_factory=list[str])
    argument_bytes: int = 0
    arguments: JsonValue | None = None


class ValidatedStream(AsyncIterator[ModelStreamEvent]):
    """Async iterator enforcing the normalized stream lifecycle and size bounds."""

    def __init__(
        self,
        events: AsyncIterator[ModelStreamEvent],
        *,
        request_id: UUID,
        provider_id: str,
        limits: StreamValidationLimits | None = None,
    ) -> None:
        if not provider_id:
            raise ValueError("provider_id must not be empty")
        self._source = events
        self._expected_request_id = request_id
        self._expected_provider_id = provider_id
        self._limits = limits if limits is not None else StreamValidationLimits()
        self._started = False
        self._terminal: ModelStreamEventType | None = None
        self._closed = False
        self._event_count = 0
        self._model_ids: list[str] = []
        self._finish_reason: FinishReason | None = None
        self._text_chars = 0
        self._argument_bytes_total = 0
        self._arguments_validated = False
        self._tool_calls: dict[int, _ToolAssembly] = {}
        self._summary: StreamValidationSummary | None = None

    def __aiter__(self) -> AsyncIterator[ModelStreamEvent]:
        return self

    async def __anext__(self) -> ModelStreamEvent:
        event = await self._next_source_event()
        try:
            self._accept(event)
            if self._terminal is not None:
                await self._require_stream_end()
        except StreamValidationError:
            await self.aclose()
            raise
        return event

    async def _require_stream_end(self) -> None:
        try:
            await self._source.__anext__()
        except StopAsyncIteration:
            self._closed = True
            self._finalize()
        except asyncio.CancelledError:
            await self.aclose()
            raise
        else:
            self._raise(
                "stream emitted an event after its terminal event",
                StreamViolation.POST_TERMINAL_EVENT,
            )

    async def aclose(self) -> None:
        """Close an owned source iterator without asserting completion."""
        if self._closed:
            return
        self._closed = True
        await _close_source(self._source)

    async def __aenter__(self) -> ValidatedStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    @property
    def summary(self) -> StreamValidationSummary | None:
        """Lifecycle evidence once a terminal event ended the stream, else None."""
        return self._summary

    async def _next_source_event(self) -> ModelStreamEvent:
        if self._closed:
            raise StopAsyncIteration
        try:
            return await self._source.__anext__()
        except StopAsyncIteration:
            self._closed = True
            self._finalize()
            raise
        except asyncio.CancelledError:
            await self.aclose()
            raise

    def _finalize(self) -> None:
        if self._terminal is None:
            raise StreamValidationError(
                "stream ended without a terminal event",
                violation=StreamViolation.MISSING_TERMINAL,
                provider_id=self._expected_provider_id,
            )
        self._summary = StreamValidationSummary(
            request_id=self._expected_request_id,
            provider_id=self._expected_provider_id,
            model_id=self._model_ids[-1],
            observed_model_ids=tuple(self._model_ids),
            event_count=self._event_count,
            finish_reason=self._finish_reason,
            failed=self._terminal is ModelStreamEventType.RESPONSE_FAILED,
            arguments_validated=self._arguments_validated,
            text_chars=self._text_chars,
            tool_calls=tuple(
                AssembledToolCall(
                    index=assembly.index,
                    call_id=assembly.call_id,
                    name=assembly.name,
                    argument_bytes=assembly.argument_bytes,
                    fully_identified=assembly.call_id is not None and bool(assembly.name),
                    arguments=assembly.arguments,
                )
                for _, assembly in sorted(self._tool_calls.items())
            ),
        )

    def _accept(self, event: ModelStreamEvent) -> None:
        self._event_count += 1
        if self._event_count > self._limits.max_events:
            self._raise(
                f"stream exceeded the event limit of {self._limits.max_events}",
                StreamViolation.EVENT_LIMIT,
            )
        if event.request_id != self._expected_request_id:
            self._raise(
                "stream event carries a foreign request identity", StreamViolation.IDENTITY_MISMATCH
            )
        if event.provider_id != self._expected_provider_id:
            self._raise(
                "stream event carries a foreign provider identity",
                StreamViolation.IDENTITY_MISMATCH,
            )
        if self._terminal is not None:
            self._raise(
                "stream emitted an event after its terminal event",
                StreamViolation.POST_TERMINAL_EVENT,
            )
        if not self._model_ids or self._model_ids[-1] != event.model_id:
            self._model_ids.append(event.model_id)

        if event.event_type is ModelStreamEventType.RESPONSE_STARTED:
            if self._started:
                self._raise(
                    "stream emitted a duplicate response_started event", StreamViolation.EVENT_ORDER
                )
            self._started = True
            return

        if not self._started:
            self._raise(
                f"stream emitted {event.event_type.value} before response_started",
                StreamViolation.EVENT_ORDER,
            )

        if event.event_type is ModelStreamEventType.TEXT_DELTA:
            if event.text_delta is None:
                self._raise(
                    "text delta event carries no text", StreamViolation.INVALID_EVENT_PAYLOAD
                )
            self._text_chars += len(event.text_delta)
        elif event.event_type is ModelStreamEventType.REASONING_DELTA:
            if event.text_delta is None:
                self._raise(
                    "reasoning delta event carries no text", StreamViolation.INVALID_EVENT_PAYLOAD
                )
        elif event.event_type is ModelStreamEventType.TOOL_CALL_DELTA:
            delta = event.tool_call_delta
            if delta is None:
                self._raise(
                    "tool call delta event carries no delta", StreamViolation.INVALID_EVENT_PAYLOAD
                )
            self._record_tool_delta(delta)
        elif event.event_type is ModelStreamEventType.USAGE:
            if event.usage is None:
                self._raise("usage event carries no usage", StreamViolation.INVALID_EVENT_PAYLOAD)
        elif event.event_type is ModelStreamEventType.RESPONSE_COMPLETED:
            self._terminal = event.event_type
            self._finish_reason = event.finish_reason
            if event.finish_reason is FinishReason.TOOL_CALLS:
                self._validate_tool_arguments()
                self._arguments_validated = True
        elif event.event_type is ModelStreamEventType.RESPONSE_FAILED:
            self._terminal = event.event_type
            self._finish_reason = event.finish_reason

    def _record_tool_delta(self, delta: ToolCallDelta) -> None:
        if delta.index > self._limits.max_tool_index:
            self._raise(
                f"tool call index exceeds the limit of {self._limits.max_tool_index}",
                StreamViolation.TOOL_INDEX_LIMIT,
            )
        assembly = self._tool_calls.get(delta.index)
        if assembly is None:
            if len(self._tool_calls) >= self._limits.max_tool_calls:
                self._raise(
                    f"stream exceeded the tool call limit of {self._limits.max_tool_calls}",
                    StreamViolation.TOOL_COUNT_LIMIT,
                )
            assembly = _ToolAssembly(index=delta.index)
            self._tool_calls[delta.index] = assembly
        if delta.call_id is not None:
            if not delta.call_id or len(delta.call_id) > 128:
                self._raise("tool call identity is invalid", StreamViolation.INVALID_EVENT_PAYLOAD)
            if assembly.call_id is None:
                assembly.call_id = delta.call_id
            elif delta.call_id != assembly.call_id:
                self._raise(
                    f"tool call {delta.index} changed its call identity",
                    StreamViolation.TOOL_IDENTITY_CONFLICT,
                )
        if delta.name_delta is not None:
            if assembly.name is None:
                assembly.name = delta.name_delta
            elif delta.name_delta != assembly.name:
                assembly.name += delta.name_delta
            if len(assembly.name) > 128:
                self._raise("tool name exceeds its limit", StreamViolation.INVALID_EVENT_PAYLOAD)
        fragment = delta.arguments_delta
        if not fragment:
            return
        try:
            size = len(fragment.encode("utf-8"))
        except UnicodeEncodeError:
            self._raise(
                "tool argument fragment is not valid UTF-8", StreamViolation.INVALID_EVENT_PAYLOAD
            )
        if (
            assembly.argument_bytes + size > self._limits.max_argument_bytes_per_call
            or self._argument_bytes_total + size > self._limits.max_total_argument_bytes
        ):
            self._raise(
                "tool arguments exceeded the byte limit before retention",
                StreamViolation.ARGUMENT_SIZE_LIMIT,
            )
        assembly.argument_parts.append(fragment)
        assembly.argument_bytes += size
        self._argument_bytes_total += size

    def _validate_tool_arguments(self) -> None:
        if not self._tool_calls:
            self._raise(
                "stream finished with tool calls but emitted no proposals",
                StreamViolation.INVALID_TOOL_ARGUMENTS,
            )
        call_ids: set[str] = set()
        for index in sorted(self._tool_calls):
            assembly = self._tool_calls[index]
            if not assembly.call_id or not assembly.name:
                self._raise(
                    f"tool call {index} was not fully identified",
                    StreamViolation.INVALID_TOOL_ARGUMENTS,
                )
            if assembly.call_id in call_ids:
                self._raise(
                    "completed tool calls share an identity",
                    StreamViolation.TOOL_IDENTITY_CONFLICT,
                )
            call_ids.add(assembly.call_id)
            text = "".join(assembly.argument_parts)
            try:
                value = canonical_json_loads(
                    text,
                    max_bytes=self._limits.max_argument_bytes_per_call,
                    max_depth=self._limits.max_arguments_depth,
                    max_collection_items=self._limits.max_arguments_items,
                )
            except CanonicalJSONError:
                self._raise(
                    f"tool call {index} has invalid or truncated JSON arguments",
                    StreamViolation.INVALID_TOOL_ARGUMENTS,
                )
            if not isinstance(value, dict):
                self._raise(
                    f"tool call {index} arguments are not a JSON object",
                    StreamViolation.INVALID_TOOL_ARGUMENTS,
                )
            assembly.arguments = value

    def _raise(self, message: str, violation: StreamViolation) -> NoReturn:
        raise StreamValidationError(
            message, violation=violation, provider_id=self._expected_provider_id
        )


async def _close_source(source: AsyncIterator[ModelStreamEvent]) -> None:
    closer = cast(
        "Callable[[], Awaitable[object]] | None",
        getattr(source, "aclose", None),
    )
    if closer is None:
        return
    try:
        await _await_if_needed(closer())
    except Exception:
        # A failing close must not mask cancellation or validation outcomes.
        return


async def _await_if_needed(value: object) -> None:
    if inspect.isawaitable(value):
        await value


async def validate_stream(
    events: AsyncIterator[ModelStreamEvent],
    *,
    request_id: UUID,
    provider_id: str,
    limits: StreamValidationLimits | None = None,
) -> StreamValidationSummary:
    """Consume and validate a normalized stream, returning lifecycle evidence."""
    stream = ValidatedStream(events, request_id=request_id, provider_id=provider_id, limits=limits)
    try:
        async for _ in stream:
            pass
    finally:
        await stream.aclose()
    summary = stream.summary
    if summary is None:
        raise StreamValidationError(
            "stream ended without a summary",
            violation=StreamViolation.MISSING_TERMINAL,
            provider_id=provider_id,
        )
    return summary
