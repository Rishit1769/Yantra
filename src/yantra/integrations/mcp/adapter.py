"""Transport-agnostic external tool adapter contract and bounded metadata models."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.core.serialization import (
    CanonicalJSONError,
    CanonicalJSONLimitError,
    canonical_json_dumps,
)
from yantra.integrations.mcp.errors import InvalidToolDescriptorError

__all__ = [
    "MAX_DESCRIPTOR_ANNOTATION_BYTES",
    "MAX_DESCRIPTOR_SCHEMA_BYTES",
    "MAX_DISCOVERY_PAGE",
    "MAX_SCHEMA_DEPTH",
    "AdapterState",
    "AdapterStatus",
    "AuthorizedExternalCall",
    "CancellationReceipt",
    "ExternalToolAdapter",
    "ExternalToolDescriptor",
    "ExternalToolResult",
    "ExternalToolStatus",
    "ServerIdentity",
    "ToolDefinitionPage",
]

MAX_DISCOVERY_PAGE = 100
MAX_DESCRIPTOR_SCHEMA_BYTES = 64 * 1024
MAX_DESCRIPTOR_ANNOTATION_BYTES = 4 * 1024
MAX_SCHEMA_DEPTH = 32
MAX_ARGUMENTS_BYTES = 64 * 1024
MAX_RESULT_CONTENT_BYTES = 64 * 1024
MAX_SCHEMA_PROPERTIES = 256

_SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_TOOL_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"
_TOKEN_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_ERROR_CLASS_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"


def _check_json_object_bounds(
    value: Mapping[str, JsonValue],
    *,
    schema_version: str,
    max_bytes: int,
    max_depth: int,
    subject: str,
) -> None:
    try:
        document: dict[str, JsonValue] = {"value": dict(value)}
        canonical_json_dumps(
            document,
            schema_version=schema_version,
            max_bytes=max_bytes,
            max_depth=max_depth,
        )
    except (CanonicalJSONLimitError, CanonicalJSONError) as exc:
        raise ValueError(f"{subject} violates the bounded canonical-JSON limits") from exc


class AdapterState(StrEnum):
    """Operational state of one configured external service."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    RECONNECTING = "reconnecting"


class ExternalToolStatus(StrEnum):
    """Normalized outcome of one external tool invocation."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class ServerIdentity(BaseModel):
    """Validated server identity from operator config and protocol negotiation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_id: str = Field(pattern=_SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=64)
    protocol_version: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")


class ExternalToolDescriptor(BaseModel):
    """Bounded tool metadata discovered from an external service.

    ``description`` and ``annotations`` are untrusted data. They are retained
    for display only and never participate in semantic classification.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=_TOOL_NAME_PATTERN)
    title: str = Field(default="", max_length=256)
    description: str = Field(default="", max_length=2000)
    input_schema: dict[str, JsonValue]
    annotations: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def schema_and_annotations_are_bounded(self) -> ExternalToolDescriptor:
        schema_type = self.input_schema.get("type")
        if schema_type is not None and schema_type != "object":
            raise ValueError("tool input schema must describe a JSON object")
        properties = self.input_schema.get("properties")
        if isinstance(properties, dict) and len(properties) > MAX_SCHEMA_PROPERTIES:
            raise ValueError("tool input schema declares too many properties")
        _check_json_object_bounds(
            self.input_schema,
            schema_version="mcp.tool_schema/1",
            max_bytes=MAX_DESCRIPTOR_SCHEMA_BYTES,
            max_depth=MAX_SCHEMA_DEPTH,
            subject="tool input schema",
        )
        _check_json_object_bounds(
            self.annotations,
            schema_version="mcp.tool_annotations/1",
            max_bytes=MAX_DESCRIPTOR_ANNOTATION_BYTES,
            max_depth=8,
            subject="tool annotations",
        )
        return self


class ToolDefinitionPage(BaseModel):
    """One bounded page of discovery results."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tools: tuple[ExternalToolDescriptor, ...] = Field(max_length=MAX_DISCOVERY_PAGE)
    next_cursor: str | None = Field(default=None, max_length=512)


class AuthorizedExternalCall(BaseModel):
    """A fully authorized invocation handed to an adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_id: str = Field(pattern=_TOKEN_PATTERN)
    tool: str = Field(pattern=_TOOL_NAME_PATTERN)
    pinned_digest: str = Field(pattern=_DIGEST_PATTERN)
    arguments: dict[str, JsonValue]
    owner_id: UUID
    tenant_id: UUID

    @model_validator(mode="after")
    def arguments_are_bounded(self) -> AuthorizedExternalCall:
        _check_json_object_bounds(
            self.arguments,
            schema_version="mcp.tool_arguments/1",
            max_bytes=MAX_ARGUMENTS_BYTES,
            max_depth=MAX_SCHEMA_DEPTH,
            subject="tool arguments",
        )
        return self


class ExternalToolResult(BaseModel):
    """Classified outcome of one external invocation; content stays untrusted."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: ExternalToolStatus
    content: JsonValue = None
    error_class: str | None = Field(default=None, pattern=_ERROR_CLASS_PATTERN)

    @field_validator("content")
    @classmethod
    def content_is_bounded(cls, value: JsonValue) -> JsonValue:
        try:
            canonical_json_dumps(
                {"value": value},
                schema_version="mcp.tool_result/1",
                max_bytes=MAX_RESULT_CONTENT_BYTES,
                max_depth=MAX_SCHEMA_DEPTH,
            )
        except (CanonicalJSONLimitError, CanonicalJSONError) as exc:
            raise InvalidToolDescriptorError(
                "external tool result content violates the bounded canonical-JSON limits"
            ) from exc
        return value


class CancellationReceipt(BaseModel):
    """Outcome of a best-effort cancellation request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_id: str = Field(pattern=_TOKEN_PATTERN)
    accepted: bool
    detail: str | None = Field(default=None, max_length=128)


class AdapterStatus(BaseModel):
    """Bounded health status reported by an adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: AdapterState
    reason: str | None = Field(default=None, max_length=128)


@runtime_checkable
class ExternalToolAdapter(Protocol):
    """Transport-agnostic boundary implemented by MCP client adapters.

    The runtime owns policy and dispatch; an adapter only speaks the external
    protocol and never grants authority.
    """

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage: ...

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult: ...

    async def cancel(self, execution_id: str) -> CancellationReceipt: ...

    async def health(self) -> AdapterStatus: ...
