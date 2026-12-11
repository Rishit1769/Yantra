"""Bounded, immutable context segments with explicit provenance and trust.

Implements the segment contract of the approved specification (dream_build
7.1-7.2, 7.4.1, 7.5):

* a segment's trust is derived from declared provenance, never from the text
  it carries; a body that *claims* to be a system message keeps its untrusted
  label, so no textual role elevation is possible;
* ``system``/``developer`` roles require trusted host provenance;
* policy, objective, approval previews and unresolved calls are mandatory and
  always come from the trust domain that owns them;
* tool schemas are validated canonical JSON and are estimated as one
  indivisible unit, so they are kept whole or omitted whole;
* text is size-capped before any tokenisation attempt.

This module performs no I/O, retrieval, provider call or secret access.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from yantra.context.errors import ContextContractError
from yantra.context.tokens import (
    MAX_SEGMENT_CONTENT_BYTES,
    MAX_TOOL_SCHEMA_BYTES,
    TokenEstimator,
    conservative_token_estimate,
    utf8_length,
)
from yantra.core.lineage import Classification
from yantra.core.messages import MessageRole, ProvenanceSource
from yantra.core.serialization import CanonicalJSONError, canonical_json_dumps

SEGMENT_SCHEMA_VERSION = "yantra.context.segment.v1"
TOOL_SCHEMA_VERSION = "yantra.context.tool-schema.v1"

_IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"
_IDENTIFIER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
_REFERENCE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,255}$"
_MEDIA_TYPE_PATTERN = r"^[a-z][a-z0-9.+-]{0,63}/[A-Za-z0-9.+-]{1,127}$"


class ContextTrust(StrEnum):
    """Disclosure trust of a segment, derived from its provenance."""

    TRUSTED = "trusted"
    UNTRUSTED = "untrusted"


class SegmentKind(StrEnum):
    """What role a segment plays in the compiled request."""

    POLICY = "policy"
    OBJECTIVE = "objective"
    APPROVAL_PREVIEW = "approval_preview"
    UNRESOLVED_CALL = "unresolved_call"
    TOOL_SCHEMA = "tool_schema"
    HISTORY = "history"
    SKILL = "skill"
    MEMORY = "memory"
    OBSERVATION = "observation"
    SUMMARY = "summary"


#: Canonical emission order; smaller rank is emitted earlier.
KIND_RANK: dict[SegmentKind, int] = {
    SegmentKind.POLICY: 0,
    SegmentKind.OBJECTIVE: 1,
    SegmentKind.APPROVAL_PREVIEW: 2,
    SegmentKind.UNRESOLVED_CALL: 3,
    SegmentKind.TOOL_SCHEMA: 4,
    SegmentKind.HISTORY: 5,
    SegmentKind.SKILL: 6,
    SegmentKind.MEMORY: 7,
    SegmentKind.OBSERVATION: 8,
    SegmentKind.SUMMARY: 9,
}

#: Kinds that must fit or the compilation fails with a typed budget error.
MANDATORY_KINDS: frozenset[SegmentKind] = frozenset(
    {
        SegmentKind.POLICY,
        SegmentKind.OBJECTIVE,
        SegmentKind.APPROVAL_PREVIEW,
        SegmentKind.UNRESOLVED_CALL,
    }
)

_TRUSTED_ROLES: frozenset[MessageRole] = frozenset({MessageRole.SYSTEM, MessageRole.DEVELOPER})


def expected_trust(provenance: ProvenanceSource) -> ContextTrust:
    """Return the only trust label a provenance may carry."""
    if provenance is ProvenanceSource.HOST:
        return ContextTrust.TRUSTED
    return ContextTrust.UNTRUSTED


def _bounded_owner_id(value: UUID | str | None) -> UUID | str | None:
    """Accept an authenticated UUID or the legacy bounded identifier label."""
    if value is None or isinstance(value, UUID):
        return value
    if not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError("owner_id must be a UUID or a bounded identifier")
    return value


class SegmentText(BaseModel):
    """Inline text, size-capped in bytes before any estimation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["text"] = "text"
    text: str

    @field_validator("text")
    @classmethod
    def _text_is_bounded(cls, value: str) -> str:
        if utf8_length(value) > MAX_SEGMENT_CONTENT_BYTES:
            raise ValueError(
                f"segment text exceeds the {MAX_SEGMENT_CONTENT_BYTES}-byte pre-tokenization cap"
            )
        return value


class SegmentReference(BaseModel):
    """An opaque reference; the compiler never dereferences it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["reference"] = "reference"
    ref: str = Field(pattern=_REFERENCE_PATTERN)
    media_type: str | None = Field(default=None, pattern=_MEDIA_TYPE_PATTERN)


class ToolSchemaContent(BaseModel):
    """A trusted, validated and indivisible tool schema."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["tool_schema"] = "tool_schema"
    name: str = Field(pattern=_IDENTIFIER_PATTERN)
    description: str = Field(default="", max_length=2000)
    parameters: dict[str, JsonValue]

    @field_validator("parameters")
    @classmethod
    def _parameters_are_bounded_canonical_object(
        cls, value: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        try:
            canonical_json_dumps(
                {"name": "schema", "description": "", "parameters": value},
                schema_version=TOOL_SCHEMA_VERSION,
                max_bytes=MAX_TOOL_SCHEMA_BYTES,
            )
        except CanonicalJSONError as exc:
            raise ValueError(
                f"tool schema parameters are not bounded canonical JSON: {exc}"
            ) from None
        return value


SegmentContent = Annotated[
    SegmentText | SegmentReference | ToolSchemaContent,
    Field(discriminator="kind"),
]


def content_estimate_text(content: SegmentText | SegmentReference | ToolSchemaContent) -> str:
    """Return the exact text the estimator scores for one content block.

    Tool schemas are serialized canonically so their estimate covers the whole
    schema; a schema is never partially counted.
    """
    if isinstance(content, SegmentText):
        return content.text
    if isinstance(content, SegmentReference):
        return content.ref
    return canonical_json_dumps(
        _tool_schema_document(content),
        schema_version=TOOL_SCHEMA_VERSION,
        max_bytes=MAX_TOOL_SCHEMA_BYTES,
    )


def _tool_schema_document(content: ToolSchemaContent) -> dict[str, JsonValue]:
    return {
        "name": content.name,
        "description": content.description,
        "parameters": content.parameters,
    }


def _check_role_and_kind(
    *,
    kind: SegmentKind,
    role: MessageRole,
    provenance: ProvenanceSource,
    content: SegmentText | SegmentReference | ToolSchemaContent,
) -> None:
    """Enforce trust-domain and structural rules shared by spec and segment."""
    if role in _TRUSTED_ROLES and provenance is not ProvenanceSource.HOST:
        raise ValueError("system and developer segments require trusted host provenance")

    if kind is SegmentKind.POLICY:
        if role not in _TRUSTED_ROLES:
            raise ValueError("policy segments must use a system or developer role")
        if provenance is not ProvenanceSource.HOST:
            raise ValueError("policy segments must carry host provenance")
    elif kind is SegmentKind.OBJECTIVE:
        if role is not MessageRole.USER:
            raise ValueError("objective segments must use the user role")
        if provenance is not ProvenanceSource.USER:
            raise ValueError("objective segments must carry user provenance")
    elif kind in (SegmentKind.APPROVAL_PREVIEW, SegmentKind.UNRESOLVED_CALL):
        if provenance is not ProvenanceSource.HOST:
            raise ValueError(f"{kind.value} segments must carry host provenance")

    is_tool_schema = kind is SegmentKind.TOOL_SCHEMA
    has_tool_schema = isinstance(content, ToolSchemaContent)
    if is_tool_schema and not has_tool_schema:
        raise ValueError("tool_schema segments require validated tool schema content")
    if has_tool_schema and not is_tool_schema:
        raise ValueError("tool schema content is only valid on tool_schema segments")
    if is_tool_schema and provenance is not ProvenanceSource.HOST:
        raise ValueError("tool schemas must come from the trusted registry (host provenance)")


class SegmentSpec(BaseModel):
    """Caller-supplied segment description; trust and cost are compiler-derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment_id: str = Field(pattern=_IDENTIFIER_PATTERN)
    kind: SegmentKind
    role: MessageRole
    provenance: ProvenanceSource
    sensitivity: Classification = Classification.PUBLIC
    source_ref: str | None = Field(default=None, pattern=_IDENTIFIER_PATTERN)
    source_version: str | None = Field(default=None, max_length=128)
    owner_id: UUID | str | None = None
    retrieved_at: datetime | None = None
    content_ref_or_text: SegmentContent
    priority: int = Field(default=100, ge=0, le=100)
    required: bool = False

    @field_validator("owner_id")
    @classmethod
    def _owner_id_is_bounded(cls, value: UUID | str | None) -> UUID | str | None:
        return _bounded_owner_id(value)

    @field_validator("retrieved_at")
    @classmethod
    def _retrieved_at_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("retrieved_at must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _contract_is_satisfied(self) -> Self:
        _check_role_and_kind(
            kind=self.kind,
            role=self.role,
            provenance=self.provenance,
            content=self.content_ref_or_text,
        )
        return self


class ContextSegment(BaseModel):
    """Frozen compiled segment carrying spec fields plus derived trust and cost."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    segment_id: str = Field(pattern=_IDENTIFIER_PATTERN)
    kind: SegmentKind
    role: MessageRole
    provenance: ProvenanceSource
    trust: ContextTrust
    sensitivity: Classification = Classification.PUBLIC
    source_ref: str | None = Field(default=None, pattern=_IDENTIFIER_PATTERN)
    source_version: str | None = Field(default=None, max_length=128)
    owner_id: UUID | str | None = None
    retrieved_at: datetime | None = None
    content_ref_or_text: SegmentContent
    estimated_tokens: int = Field(ge=0)
    priority: int = Field(ge=0, le=100)
    required: bool

    @field_validator("owner_id")
    @classmethod
    def _owner_id_is_bounded(cls, value: UUID | str | None) -> UUID | str | None:
        return _bounded_owner_id(value)

    @model_validator(mode="after")
    def _contract_is_satisfied(self) -> ContextSegment:
        _check_role_and_kind(
            kind=self.kind,
            role=self.role,
            provenance=self.provenance,
            content=self.content_ref_or_text,
        )
        if self.trust is not expected_trust(self.provenance):
            raise ValueError("segment trust must match its provenance")
        if self.kind in MANDATORY_KINDS and not self.required:
            raise ValueError(f"{self.kind.value} segments are mandatory")
        return self


def build_segment(spec: SegmentSpec, estimator: TokenEstimator) -> ContextSegment:
    """Derive trust and estimated tokens; the estimator never sees raw bytes twice."""
    estimate = estimator.estimate(content_estimate_text(spec.content_ref_or_text))
    if isinstance(estimate, bool) or estimate < 0:
        raise ContextContractError("the token estimator returned an invalid estimate")
    return ContextSegment(
        segment_id=spec.segment_id,
        kind=spec.kind,
        role=spec.role,
        provenance=spec.provenance,
        trust=expected_trust(spec.provenance),
        sensitivity=spec.sensitivity,
        source_ref=spec.source_ref,
        source_version=spec.source_version,
        owner_id=spec.owner_id,
        retrieved_at=spec.retrieved_at,
        content_ref_or_text=spec.content_ref_or_text,
        estimated_tokens=estimate,
        priority=spec.priority,
        # Mandatory kinds cannot be downgraded by a caller-supplied flag.
        required=spec.required or spec.kind in MANDATORY_KINDS,
    )


def estimate_segment_text(text: str) -> int:
    """Convenience conservative estimate for callers constructing expectations."""
    return conservative_token_estimate(text)
