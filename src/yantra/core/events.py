"""Versioned execution event models and JSON serialization helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Annotated, Final, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from yantra.core.contracts import TokenUsage
from yantra.core.messages import ToolResult
from yantra.core.serialization import CanonicalJSONError, canonical_json_loads
from yantra.core.states import RunState

SUPPORTED_EVENT_SCHEMA_VERSION: Final = "1"
_EVENT_TYPE_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_UUID_ADAPTER: Final = TypeAdapter(UUID)
_DATETIME_ADAPTER: Final = TypeAdapter(datetime)


class EventEnvelope(BaseModel):
    """Fields shared by immutable execution observations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = SUPPORTED_EVENT_SCHEMA_VERSION
    event_id: UUID = Field(default_factory=uuid4)
    session_id: UUID
    run_id: UUID
    sequence: int = Field(ge=1)
    occurred_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("occurred_at")
    @classmethod
    def timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")
        return value

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_supported(cls, value: str) -> str:
        if value != SUPPORTED_EVENT_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported event schema version; expected {SUPPORTED_EVENT_SCHEMA_VERSION!r}"
            )
        return value


class RunCreatedEvent(EventEnvelope):
    event_type: Literal["run.created"] = "run.created"
    agent_id: str = Field(min_length=1, max_length=128)


class RunStartedEvent(EventEnvelope):
    event_type: Literal["run.started"] = "run.started"


class RunTransitionEvent(EventEnvelope):
    """One committed run-state transition with sanitized metadata only.

    The event carries the bounded transition label, the committed state and an
    optional bounded error code. Message content, prompts, tool arguments,
    observations and credentials are deliberately absent: durable history must
    never be assembled from this event alone.
    """

    event_type: Literal["run.transition"] = "run.transition"
    activity: str = Field(min_length=1, max_length=64)
    state: RunState
    error_code: str | None = Field(default=None, min_length=1, max_length=128)


class ModelRequestCreatedEvent(EventEnvelope):
    event_type: Literal["model.request_created"] = "model.request_created"
    request_id: UUID
    provider_id: str = Field(min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=256)


class ModelResponseReceivedEvent(EventEnvelope):
    event_type: Literal["model.response_received"] = "model.response_received"
    request_id: UUID
    provider_id: str = Field(min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=256)
    usage: TokenUsage | None = None


class ToolCallRequestedEvent(EventEnvelope):
    event_type: Literal["tool.call_requested"] = "tool.call_requested"
    call_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)


class ToolExecutionStartedEvent(EventEnvelope):
    event_type: Literal["tool.execution_started"] = "tool.execution_started"
    execution_id: UUID
    call_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)


class ToolExecutionCompletedEvent(EventEnvelope):
    event_type: Literal["tool.execution_completed"] = "tool.execution_completed"
    execution_id: UUID
    result: ToolResult


class ToolExecutionFailedEvent(EventEnvelope):
    event_type: Literal["tool.execution_failed"] = "tool.execution_failed"
    execution_id: UUID
    error_code: str = Field(min_length=1, max_length=128)
    message: str = Field(max_length=2000)


class RunCompletedEvent(EventEnvelope):
    event_type: Literal["run.completed"] = "run.completed"
    output: str = Field(max_length=100_000)


class RunFailedEvent(EventEnvelope):
    event_type: Literal["run.failed"] = "run.failed"
    error_code: str = Field(min_length=1, max_length=128)
    message: str = Field(max_length=2000)


class RunCancelledEvent(EventEnvelope):
    event_type: Literal["run.cancelled"] = "run.cancelled"
    reason: str = Field(default="cancelled", max_length=512)


type ExecutionEvent = Annotated[
    RunCreatedEvent
    | RunStartedEvent
    | RunTransitionEvent
    | ModelRequestCreatedEvent
    | ModelResponseReceivedEvent
    | ToolCallRequestedEvent
    | ToolExecutionStartedEvent
    | ToolExecutionCompletedEvent
    | ToolExecutionFailedEvent
    | RunCompletedEvent
    | RunFailedEvent
    | RunCancelledEvent,
    Field(discriminator="event_type"),
]

_EVENT_ADAPTER = TypeAdapter(ExecutionEvent)

_KNOWN_EVENT_TYPES: Final = frozenset(
    {
        "run.created",
        "run.started",
        "run.transition",
        "model.request_created",
        "model.response_received",
        "tool.call_requested",
        "tool.execution_started",
        "tool.execution_completed",
        "tool.execution_failed",
        "run.completed",
        "run.failed",
        "run.cancelled",
    }
)


@dataclass(frozen=True, slots=True)
class ObservedEvent:
    """Non-executable observation of a decoded event document.

    Returned only by :func:`read_event_observation`. It is deliberately not an
    ``ExecutionEvent`` and carries no authority to execute anything; the full
    decoded document is preserved so unknown event types and fields survive a
    forward-compatible read. The document is a read-only view of the decoder
    output and must not be mutated.
    """

    schema_version: str
    event_type: str
    known: bool
    event_id: UUID | None
    session_id: UUID | None
    run_id: UUID | None
    sequence: int | None
    occurred_at: datetime | None
    document: Mapping[str, JsonValue]


def _optional_uuid(document: Mapping[str, JsonValue], field: str) -> UUID | None:
    value = document.get(field)
    if value is None:
        return None
    try:
        return _UUID_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise CanonicalJSONError(f"invalid event field: {field}") from exc


def _optional_sequence(document: Mapping[str, JsonValue]) -> int | None:
    value = document.get("sequence")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise CanonicalJSONError("invalid event field: sequence")
    return value


def _optional_datetime(document: Mapping[str, JsonValue]) -> datetime | None:
    value = document.get("occurred_at")
    if value is None:
        return None
    try:
        parsed = _DATETIME_ADAPTER.validate_python(value)
    except ValidationError as exc:
        raise CanonicalJSONError("invalid event field: occurred_at") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CanonicalJSONError("occurred_at must be timezone-aware")
    return parsed


def serialize_event(event: ExecutionEvent) -> str:
    """Serialize an event as a JSON envelope with its stable event type."""
    return event.model_dump_json()


def deserialize_event(value: str | bytes) -> ExecutionEvent:
    """Deserialize a versioned event and reject unknown event types/fields.

    Input passes through bounded canonical JSON decoding first, so duplicate
    object keys, malformed UTF-8, non-finite constants, and over-limit data are
    rejected before schema validation. Known events without a
    ``schema_version`` retain version-one behavior.
    """
    payload = canonical_json_loads(value)
    if not isinstance(payload, dict):
        raise CanonicalJSONError("event document must be a JSON object")
    return _EVENT_ADAPTER.validate_python(payload)


def read_event_observation(value: str | bytes) -> ObservedEvent:
    """Read an event without granting execution authority.

    Unknown event types are preserved for forward compatibility. Known event
    types are validated strictly, so a malformed known event still fails.
    Unknown schema versions fail closed. The result is an ``ObservedEvent``
    that is never accepted as an ``ExecutionEvent``.
    """
    payload = canonical_json_loads(value)
    if not isinstance(payload, dict):
        raise CanonicalJSONError("event document must be a JSON object")
    event_type = payload.get("event_type")
    if not isinstance(event_type, str) or not _EVENT_TYPE_PATTERN.fullmatch(event_type):
        raise CanonicalJSONError("event_type must be a bounded event identifier")
    schema_version = payload.get("schema_version", SUPPORTED_EVENT_SCHEMA_VERSION)
    if schema_version != SUPPORTED_EVENT_SCHEMA_VERSION:
        raise CanonicalJSONError("unsupported event schema version")
    document: Mapping[str, JsonValue] = MappingProxyType(dict(payload))
    if event_type in _KNOWN_EVENT_TYPES:
        event = _EVENT_ADAPTER.validate_python(payload)
        return ObservedEvent(
            schema_version=event.schema_version,
            event_type=event_type,
            known=True,
            event_id=event.event_id,
            session_id=event.session_id,
            run_id=event.run_id,
            sequence=event.sequence,
            occurred_at=event.occurred_at,
            document=document,
        )
    return ObservedEvent(
        schema_version=SUPPORTED_EVENT_SCHEMA_VERSION,
        event_type=event_type,
        known=False,
        event_id=_optional_uuid(document, "event_id"),
        session_id=_optional_uuid(document, "session_id"),
        run_id=_optional_uuid(document, "run_id"),
        sequence=_optional_sequence(document),
        occurred_at=_optional_datetime(document),
        document=document,
    )
