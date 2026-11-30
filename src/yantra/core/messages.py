"""Provider-neutral, typed conversation and tool-call messages.

Content is a discriminated union of explicitly tagged blocks: text, bounded
structured JSON and opaque media references. Messages also carry a bounded
provenance label assigned by the trusted caller; when a caller omits it, the
label is inferred from the runtime-assigned role so legacy payloads keep
decoding without silently gaining authority.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Final, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationInfo,
    field_validator,
    model_validator,
)

from yantra.core.serialization import CanonicalJSONError, canonical_json_dumps, canonical_json_loads

MAX_CONTENT_BLOCKS: Final = 64
MAX_STRUCTURED_DATA_BYTES: Final = 262_144
MAX_MEDIA_REFERENCE_LENGTH: Final = 1_024
MAX_MEDIA_TYPE_LENGTH: Final = 128
MAX_MEDIA_SIZE_BYTES: Final = 2**53 - 1

_CONTENT_SCHEMA_VERSION: Final = "1"
_MEDIA_TYPE_PATTERN: Final = (
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}$"
)


class MessageRole(StrEnum):
    SYSTEM = "system"
    DEVELOPER = "developer"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class ProvenanceSource(StrEnum):
    """Which trust domain produced a message's content.

    ``host`` is the runtime or operator itself; ``user`` is the authenticated
    principal; ``model`` is a provider completion; ``tool`` is a tool
    observation; ``external`` is fetched/imported content that grants no
    authority. Only ``host`` may author system or developer messages.
    """

    HOST = "host"
    USER = "user"
    MODEL = "model"
    TOOL = "tool"
    EXTERNAL = "external"


_ROLE_PROVENANCE: Final = {
    MessageRole.SYSTEM: ProvenanceSource.HOST,
    MessageRole.DEVELOPER: ProvenanceSource.HOST,
    MessageRole.USER: ProvenanceSource.USER,
    MessageRole.ASSISTANT: ProvenanceSource.MODEL,
    MessageRole.TOOL: ProvenanceSource.TOOL,
}


class TextContent(BaseModel):
    """A textual content block."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["text"] = "text"
    text: str


class StructuredDataContent(BaseModel):
    """Bounded, JSON-compatible structured content validated canonically."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["structured_data"] = "structured_data"
    data: JsonValue

    @field_validator("data")
    @classmethod
    def data_is_bounded_canonical_json(cls, value: JsonValue) -> JsonValue:
        try:
            canonical_json_dumps(
                {"data": value},
                schema_version=_CONTENT_SCHEMA_VERSION,
                max_bytes=MAX_STRUCTURED_DATA_BYTES,
            )
        except CanonicalJSONError as exc:
            raise ValueError(f"structured data is not bounded canonical JSON: {exc}") from None
        return value


class MediaRefContent(BaseModel):
    """An opaque media reference; bytes are never inline and never fetched here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["media_ref"] = "media_ref"
    reference: str = Field(min_length=1, max_length=MAX_MEDIA_REFERENCE_LENGTH)
    media_type: str = Field(min_length=3, max_length=MAX_MEDIA_TYPE_LENGTH)
    size_bytes: int = Field(ge=0, le=MAX_MEDIA_SIZE_BYTES)

    @field_validator("media_type")
    @classmethod
    def media_type_is_a_bounded_mime_type(cls, value: str) -> str:
        if re.fullmatch(_MEDIA_TYPE_PATTERN, value) is None:
            raise ValueError("media_type must be a type/subtype MIME type, e.g. image/png")
        return value


ContentBlock = Annotated[
    TextContent | StructuredDataContent | MediaRefContent,
    Field(discriminator="kind"),
]


class ToolCall(BaseModel):
    """Untrusted model-proposed tool name and JSON arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, JsonValue]


class ToolResult(BaseModel):
    """Normalized observation returned by a tool invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    result: JsonValue
    is_error: bool = False


def _upgrade_legacy_content_tags(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Add the text tag to legacy blocks with exactly one text field."""
    content = payload.get("content")
    if not isinstance(content, list):
        return payload
    upgraded: list[JsonValue] = [
        {**block, "kind": "text"} if isinstance(block, dict) and set(block) == {"text"} else block
        for block in content
    ]
    return {**payload, "content": upgraded}


class Message(BaseModel):
    """A versioned provider-neutral message with explicit extensions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1"] = "1"
    message_id: UUID = Field(default_factory=uuid4)
    role: MessageRole
    content: tuple[ContentBlock, ...] = Field(default=(), max_length=MAX_CONTENT_BLOCKS)
    tool_calls: tuple[ToolCall, ...] = ()
    tool_result: ToolResult | None = None
    provenance: ProvenanceSource | None = Field(default=None, validate_default=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    provider_extensions: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)

    @field_validator("provenance")
    @classmethod
    def provenance_is_consistent_with_role(
        cls, value: ProvenanceSource | None, info: ValidationInfo
    ) -> ProvenanceSource | None:
        role = info.data.get("role")
        if not isinstance(role, MessageRole):
            return value
        if role in (MessageRole.SYSTEM, MessageRole.DEVELOPER):
            if value is not None and value != ProvenanceSource.HOST:
                raise ValueError("system and developer messages cannot carry untrusted provenance")
        return value if value is not None else _ROLE_PROVENANCE[role]

    @field_validator("created_at")
    @classmethod
    def timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value

    @field_validator("provider_extensions")
    @classmethod
    def extension_namespaces_are_explicit(
        cls, values: dict[str, dict[str, JsonValue]]
    ) -> dict[str, dict[str, JsonValue]]:
        for namespace in values:
            if not namespace or "." not in namespace:
                raise ValueError("provider extension namespaces must be qualified, e.g. vendor.api")
        return values

    @model_validator(mode="after")
    def validate_role_payload(self) -> Message:
        if self.role == MessageRole.TOOL and self.tool_result is None:
            raise ValueError("tool messages require a tool_result")
        if self.role != MessageRole.TOOL and self.tool_result is not None:
            raise ValueError("tool_result is only valid on tool messages")
        if self.tool_calls and self.role != MessageRole.ASSISTANT:
            raise ValueError("tool_calls are only valid on assistant messages")
        if self.role in (MessageRole.SYSTEM, MessageRole.DEVELOPER, MessageRole.USER):
            if not self.content:
                raise ValueError(f"{self.role.value} messages require text content")
        elif self.role == MessageRole.ASSISTANT and not self.content and not self.tool_calls:
            has_private_reasoning = any(
                isinstance(extension.get("reasoning_content"), str)
                and bool(extension["reasoning_content"])
                for extension in self.provider_extensions.values()
            )
            if not has_private_reasoning:
                raise ValueError(
                    "assistant messages require content, tool calls, or reasoning metadata"
                )
        elif self.role == MessageRole.TOOL and not self.content and self.tool_result is None:
            raise ValueError("tool messages require content or a tool result")
        return self

    @classmethod
    def from_json(cls, value: str | bytes) -> Message:
        """Parse a serialized message, rejecting unknown fields and invalid roles.

        This is the only entry point that upgrades legacy text blocks that were
        serialized without an explicit ``kind`` tag. Provenance omitted by
        legacy callers is inferred from the role.
        """
        decoded = canonical_json_loads(value)
        if not isinstance(decoded, dict):
            return cls.model_validate(decoded)
        return cls.model_validate(_upgrade_legacy_content_tags(decoded))

    def to_json(self) -> str:
        """Serialize using the stable Pydantic JSON representation."""
        return self.model_dump_json()


def text_message(role: MessageRole, text: str) -> Message:
    """Construct a message containing exactly one text block."""
    return Message(role=role, content=(TextContent(text=text),))
