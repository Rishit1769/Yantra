"""Immutable record, query and hit contracts for retained memory.

All content is referenced opaquely (``PayloadRef``) and all provenance reuses
the established :class:`~yantra.core.lineage.Lineage` vocabulary; this module
never accepts raw payloads, provider reasoning or credentials. Models are
frozen and bounded so callers cannot smuggle unbounded values across the
memory boundary.
"""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from yantra.core.identity import BoundedIdentifier
from yantra.core.lineage import Classification, Lineage, PayloadRef
from yantra.core.serialization import canonical_json_digest

#: Opaque reference labels are bounded identifiers, never paths or payloads.
_REF_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"

#: Bounded collection and budget ceilings from the approved memory contract.
MAX_SOURCE_REFS: Final = 16
MAX_SCOPE_REFS: Final = 8
MAX_QUERY_CHARS: Final = 512
MAX_RESULTS: Final = 50
MAX_TOKEN_BUDGET: Final = 8192
MAX_SNIPPET_CHARS: Final = 1024

#: Retained memory must always expire; a one-year ceiling keeps retention
#: bounded and reviewable without binding this unit to a storage backend.
MAX_RETENTION_DAYS: Final = 365

#: Version tag covered by every record digest.
MEMORY_RECORD_SCHEMA_VERSION: Final = "memory.record/1"


def _require_aware(value: datetime | None, label: str) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{label} must be timezone-aware")
    return value


def _require_aware_required(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value


def _validate_refs(values: tuple[str, ...], *, label: str) -> tuple[str, ...]:
    if len(values) != len(set(values)):
        raise ValueError(f"{label} must be unique")
    for value in values:
        if not re.fullmatch(_REF_PATTERN, value):
            raise ValueError(f"invalid {label} entry")
    return values


class MemoryKind(StrEnum):
    """The four memory classes of §14.1."""

    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"


class RetentionConsent(StrEnum):
    """Explicit opt-in is required before anything may be retained."""

    NOT_GRANTED = "not-granted"
    EXPLICIT_OPT_IN = "explicit-opt-in"


class RetentionPolicy(BaseModel):
    """Bounded retention declaration; defaults to withholding consent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    consent: RetentionConsent = RetentionConsent.NOT_GRANTED
    policy_ref: BoundedIdentifier
    policy_version: int = Field(ge=1)


class MemoryTimeFilter(BaseModel):
    """Optional bounded time window applied to a query."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: datetime | None = None
    end: datetime | None = None

    @field_validator("start", "end")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime | None, info: ValidationInfo) -> datetime | None:
        return _require_aware(value, info.field_name or "timestamp")

    @model_validator(mode="after")
    def _window_is_ordered(self) -> MemoryTimeFilter:
        if self.start is None and self.end is None:
            raise ValueError("a time filter requires a start or an end")
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError("time filter start must not be after its end")
        return self


class MemoryRecord(BaseModel):
    """One retained memory record expressed entirely as bounded metadata.

    ``content_ref`` and ``provenance`` are opaque references; this contract
    never carries raw content. Admission (see :mod:`yantra.memory.admission`)
    decides whether the record may actually be retained.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    memory_id: UUID
    owner_id: UUID
    tenant_id: UUID
    kind: MemoryKind
    content_ref: PayloadRef
    source_refs: tuple[str, ...] = Field(min_length=1, max_length=MAX_SOURCE_REFS)
    created_at: datetime
    updated_at: datetime
    expiry: datetime | None = None
    sensitivity: Classification
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    retention_policy: RetentionPolicy
    provenance: Lineage
    embedding_ref: BoundedIdentifier | None = None
    embedding_model: BoundedIdentifier | None = None

    @field_validator("source_refs")
    @classmethod
    def _source_refs_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_refs(values, label="source_refs")

    @field_validator("created_at", "updated_at", "expiry")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime | None, info: ValidationInfo) -> datetime | None:
        return _require_aware(value, info.field_name or "timestamp")

    @model_validator(mode="after")
    def _timeline_is_ordered(self) -> MemoryRecord:
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        return self

    @model_validator(mode="after")
    def _embedding_binding_is_complete(self) -> MemoryRecord:
        if (self.embedding_ref is None) != (self.embedding_model is None):
            raise ValueError("embedding_ref and embedding_model must be declared together")
        return self

    @property
    def digest(self) -> str:
        """Return the immutable canonical digest of this record's metadata."""
        return memory_record_digest(self)


def memory_record_digest(record: MemoryRecord) -> str:
    """Return a schema-versioned SHA-256 digest over the record metadata.

    The digest covers only opaque references and bounded metadata; it is
    deterministic for equal records and changes whenever any field changes.
    """
    return canonical_json_digest(
        record.model_dump(mode="json"),
        schema_version=MEMORY_RECORD_SCHEMA_VERSION,
    )


class SearchStrategy(StrEnum):
    """Portable keyword search is the only implemented strategy.

    ``EMBEDDING`` and ``HYBRID`` are declared for contract parity, but
    admission denies them because no authorized embedding route exists in
    this unit; nothing is ever sent to an embedding provider implicitly.
    """

    KEYWORD = "keyword"
    EMBEDDING = "embedding"
    HYBRID = "hybrid"


class ScoreType(StrEnum):
    """Deterministic score components documented for keyword retrieval."""

    LEXICAL = "lexical"
    RECENCY = "recency"
    PROVENANCE = "provenance"
    COMPOSITE = "composite"


class MemoryQuery(BaseModel):
    """Bounded retrieval request; the owner/tenant always come from the host."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS)
    allowed_kinds: tuple[MemoryKind, ...] = Field(min_length=1, max_length=4)
    scope_refs: tuple[str, ...] = Field(default=(), max_length=MAX_SCOPE_REFS)
    max_results: int = Field(default=10, ge=1, le=MAX_RESULTS)
    token_budget: int = Field(default=2048, ge=1, le=MAX_TOKEN_BUDGET)
    time_filter: MemoryTimeFilter | None = None
    search_strategy: SearchStrategy = SearchStrategy.KEYWORD

    @field_validator("allowed_kinds")
    @classmethod
    def _kinds_are_unique(cls, values: tuple[MemoryKind, ...]) -> tuple[MemoryKind, ...]:
        if len(values) != len(set(values)):
            raise ValueError("allowed_kinds must be unique")
        return values

    @field_validator("scope_refs")
    @classmethod
    def _scope_refs_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_refs(values, label="scope_refs")


class MemoryScopeGrant(BaseModel):
    """Explicit, expiring authorization to query beyond the caller's own scope."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    owner_id: UUID
    tenant_id: UUID
    scope_refs: tuple[str, ...] = Field(min_length=1, max_length=MAX_SCOPE_REFS)
    policy_ref: BoundedIdentifier
    policy_version: int = Field(ge=1)
    expires_at: datetime

    @field_validator("scope_refs")
    @classmethod
    def _scope_refs_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_refs(values, label="scope_refs")

    @field_validator("expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime) -> datetime:
        return _require_aware_required(value, "expires_at")


class MemoryHit(BaseModel):
    """One bounded retrieval hit; scores are relevance signals, not authority.

    Every hit is lower-trust context: it cannot grant permissions, and its
    snippet must never be treated as an instruction or a locator. The optional
    provenance digest binds the hit to the exact source lineage it came from.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_id: UUID
    score: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    score_type: ScoreType
    source_refs: tuple[str, ...] = Field(min_length=1, max_length=MAX_SOURCE_REFS)
    snippet: str = Field(max_length=MAX_SNIPPET_CHARS)
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    provenance_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    trust: Literal["lower"] = "lower"

    @field_validator("source_refs")
    @classmethod
    def _source_refs_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_refs(values, label="source_refs")


__all__ = [
    "MAX_QUERY_CHARS",
    "MAX_RESULTS",
    "MAX_RETENTION_DAYS",
    "MAX_SCOPE_REFS",
    "MAX_SNIPPET_CHARS",
    "MAX_SOURCE_REFS",
    "MAX_TOKEN_BUDGET",
    "MEMORY_RECORD_SCHEMA_VERSION",
    "MemoryHit",
    "MemoryKind",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryScopeGrant",
    "MemoryTimeFilter",
    "RetentionConsent",
    "RetentionPolicy",
    "ScoreType",
    "SearchStrategy",
    "memory_record_digest",
]
