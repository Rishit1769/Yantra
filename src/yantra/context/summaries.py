"""Bounded host-supplied derived summaries with citations and expiry (7.1-7.4).

Summaries are derived untrusted content with original references, confidence and
expiry rather than replacements for source facts. This module is the additive
adapter that binds those fields to the existing optional summary supplement path:

* the host supplies one finite :class:`DerivedSummary` carrying its exact
  owner and tenant, revision, bounded ordered original message references,
  finite confidence in ``[0, 1]``, timezone-aware expiry and bounded text;
* the trusted caller supplies the injected host clock and a current
  :class:`SummaryAuthorizationBinding` for the exact summary and every original
  reference; the bound :class:`SummaryAccessAuthority` is consulted live before
  anything is released;
* expired, malformed, stale, revoked, oversized, duplicate or foreign evidence
  fails closed with a sanitized :class:`ContextContractError` before a
  :class:`~yantra.context.assembly.HostSupplement` exists;
* a released :class:`SummaryRecord` is immutable and preserves the full
  validated citation metadata plus the existing legacy supplement shape, which
  renders only as optional untrusted user text through
  :func:`~yantra.context.assembly.assemble_host_request_context`.

No summary is generated here: there is no background work, external call,
durable write, source-message removal, effect evidence change or runtime
integration. The adapter is pure and deterministic.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Final, Protocol, Self, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from yantra.context.assembly import MAX_SUPPLEMENT_TEXT_BYTES, HostSupplement
from yantra.context.errors import ContextContractError
from yantra.context.segments import SegmentKind
from yantra.core.identity import Principal
from yantra.core.lineage import Classification
from yantra.core.messages import ProvenanceSource
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
)

SUMMARY_SCHEMA_VERSION = "yantra.context.summary.v1"

#: Maximum ordered original message references on one summary.
MAX_SUMMARY_REFERENCES: Final = 128
#: Hard canonical payload cap for one summary.
MAX_SUMMARY_BYTES: Final = 65_536
#: Inline summary text cap in UTF-8 bytes, matching the supplement cap.
MAX_SUMMARY_TEXT_BYTES: Final = MAX_SUPPLEMENT_TEXT_BYTES

_SOURCE_REF_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$"
_SOURCE_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"
_ALLOWED_PROVENANCE = frozenset(
    {ProvenanceSource.USER, ProvenanceSource.TOOL, ProvenanceSource.EXTERNAL}
)


class SummaryReference(BaseModel):
    """One original message citation bound to a derived summary."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always"
    )

    session_id: UUID
    message_id: UUID
    ordinal: int = Field(ge=0)


class DerivedSummary(BaseModel):
    """One host-supplied, finite, untrusted derived summary with full citations."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always"
    )

    kind: SegmentKind = SegmentKind.SUMMARY
    owner_id: UUID
    tenant_id: UUID
    source_ref: str = Field(pattern=_SOURCE_REF_PATTERN)
    source_version: str = Field(pattern=_SOURCE_VERSION_PATTERN)
    retrieved_at: datetime
    expires_at: datetime
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    sensitivity: Classification = Classification.USER_PRIVATE
    provenance: ProvenanceSource = ProvenanceSource.EXTERNAL
    original_references: tuple[SummaryReference, ...] = Field(
        min_length=1, max_length=MAX_SUMMARY_REFERENCES
    )
    text: str = Field(min_length=1)

    @field_validator("kind")
    @classmethod
    def _kind_is_summary(cls, value: SegmentKind) -> SegmentKind:
        if value is not SegmentKind.SUMMARY:
            raise ValueError("derived evidence must use the summary segment kind")
        return value

    @field_validator("provenance")
    @classmethod
    def _provenance_is_untrusted(cls, value: ProvenanceSource) -> ProvenanceSource:
        if value not in _ALLOWED_PROVENANCE:
            raise ValueError("derived summaries must carry user, tool or external provenance")
        return value

    @field_validator("sensitivity")
    @classmethod
    def _sensitivity_is_disclosable(cls, value: Classification) -> Classification:
        if value is Classification.CREDENTIAL:
            raise ValueError("credential-class summaries cannot enter model context")
        return value

    @field_validator("retrieved_at", "expires_at")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("summary timestamps must be timezone-aware")
        return value

    @field_validator("confidence")
    @classmethod
    def _confidence_is_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("summary confidence must be finite")
        return float(value)

    @field_validator("text")
    @classmethod
    def _text_is_bounded(cls, value: str) -> str:
        if len(value) > MAX_SUMMARY_TEXT_BYTES:
            raise ValueError(f"summary text exceeds the {MAX_SUMMARY_TEXT_BYTES}-byte cap")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ValueError("summary text must be valid UTF-8") from exc
        if size > MAX_SUMMARY_TEXT_BYTES:
            raise ValueError(f"summary text exceeds the {MAX_SUMMARY_TEXT_BYTES}-byte cap")
        return value

    @field_validator("original_references")
    @classmethod
    def _references_are_unique(
        cls, value: tuple[SummaryReference, ...]
    ) -> tuple[SummaryReference, ...]:
        messages: set[tuple[UUID, UUID]] = set()
        positions: set[tuple[UUID, int]] = set()
        for reference in value:
            message_key = (reference.session_id, reference.message_id)
            position_key = (reference.session_id, reference.ordinal)
            if message_key in messages or position_key in positions:
                raise ValueError("summary original references must be unique")
            messages.add(message_key)
            positions.add(position_key)
        return value

    @model_validator(mode="after")
    def _expiry_follows_retrieval(self) -> Self:
        if self.expires_at <= self.retrieved_at:
            raise ValueError("summary expiry must follow its retrieval time")
        return self


def _reference_document(reference: SummaryReference) -> dict[str, JsonValue]:
    return {
        "session_id": str(reference.session_id),
        "message_id": str(reference.message_id),
        "ordinal": reference.ordinal,
    }


def _timestamp_document(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _summary_document(summary: DerivedSummary) -> dict[str, JsonValue]:
    return {
        "kind": summary.kind.value,
        "owner_id": str(summary.owner_id),
        "tenant_id": str(summary.tenant_id),
        "source_ref": summary.source_ref,
        "source_version": summary.source_version,
        "retrieved_at": _timestamp_document(summary.retrieved_at),
        "expires_at": _timestamp_document(summary.expires_at),
        "confidence": summary.confidence,
        "sensitivity": summary.sensitivity.value,
        "provenance": summary.provenance.value,
        "original_references": [
            _reference_document(reference) for reference in summary.original_references
        ],
        "text": summary.text,
    }


def _canonical_digest(document: dict[str, JsonValue]) -> str:
    try:
        return canonical_json_digest(
            document,
            schema_version=SUMMARY_SCHEMA_VERSION,
            max_bytes=MAX_SUMMARY_BYTES,
        )
    except CanonicalJSONError:
        raise ContextContractError("summary evidence is not bounded canonical JSON") from None


def summary_digest(summary: DerivedSummary) -> str:
    """Return the canonical SHA-256 digest binding every summary field."""
    return _canonical_digest({"summary": _summary_document(summary)})


def summary_references_digest(references: tuple[SummaryReference, ...]) -> str:
    """Return the canonical digest binding the exact ordered original references."""
    return _canonical_digest(
        {"original_references": [_reference_document(reference) for reference in references]}
    )


class SummaryAuthorizationBinding(BaseModel):
    """Host binding for the exact summary and all of its original references.

    This record is metadata, never authority: the live
    :class:`SummaryAccessAuthority` is still consulted on every release. A
    binding for a different owner/tenant, revision, body or reference set is
    stale and refused before the authority is asked.
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always"
    )

    owner_id: UUID
    tenant_id: UUID
    source_ref: str = Field(pattern=_SOURCE_REF_PATTERN)
    source_version: str = Field(pattern=_SOURCE_VERSION_PATTERN)
    summary_digest: str = Field(pattern=_DIGEST_PATTERN)
    references_digest: str = Field(pattern=_DIGEST_PATTERN)

    @classmethod
    def from_summary(cls, summary: DerivedSummary) -> Self:
        """Build the exact binding a host would supply for this summary."""
        validated = _validated_summary(summary)
        return cls(
            owner_id=validated.owner_id,
            tenant_id=validated.tenant_id,
            source_ref=validated.source_ref,
            source_version=validated.source_version,
            summary_digest=summary_digest(validated),
            references_digest=summary_references_digest(validated.original_references),
        )


@runtime_checkable
class SummaryAccessAuthority(Protocol):
    """Host-owned live authorization check for one summary release.

    Implementations must consult current host state (source revision, grant
    status, original message visibility and owner scope) and return whether this
    exact principal, summary and binding may be released. The check is never
    cached and must not trust caller-supplied booleans.
    """

    def is_authorized(
        self,
        *,
        principal: Principal,
        summary: DerivedSummary,
        binding: SummaryAuthorizationBinding,
    ) -> bool:
        """Return whether this exact summary evidence is currently authorized."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _is_aware_datetime(value: object) -> bool:
    return (
        isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None
    )


def _require_principal(value: object) -> Principal:
    if not isinstance(value, Principal):
        raise ContextContractError("an authenticated Principal is required")
    return value


def _validated_summary(value: object) -> DerivedSummary:
    try:
        return DerivedSummary.model_validate(value)
    except ValidationError:
        raise ContextContractError("summary evidence is not context-compatible") from None


def _validated_binding(value: object) -> SummaryAuthorizationBinding:
    try:
        return SummaryAuthorizationBinding.model_validate(value)
    except ValidationError:
        raise ContextContractError(
            "summary authorization binding is not context-compatible"
        ) from None


class SummaryRecord(BaseModel):
    """Immutable host record retaining validated citations and the supplement."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, hide_input_in_errors=True, revalidate_instances="always"
    )

    summary: DerivedSummary
    digest: str = Field(pattern=_DIGEST_PATTERN)
    supplement: HostSupplement

    @property
    def original_references(self) -> tuple[SummaryReference, ...]:
        """Return the exact ordered original references preserved on this record."""
        return self.summary.original_references


class SummarySupplementAdapter:
    """Additive adapter releasing one validated summary as an optional supplement.

    The trusted host supplies the live authorization authority and clock at
    construction; the guarded :meth:`release` call accepts no per-call ``now``,
    so expiry cannot be defeated. The adapter keeps no cache or authorization
    decision and has no side effects.
    """

    def __init__(
        self,
        authority: object,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not isinstance(authority, SummaryAccessAuthority):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ContextContractError("a host SummaryAccessAuthority is required")
        self._authority = authority
        self._clock = clock or _utc_now

    def release(
        self,
        summary: DerivedSummary,
        *,
        principal: Principal,
        binding: SummaryAuthorizationBinding,
    ) -> SummaryRecord:
        """Validate, authorize and release one supplement or fail closed.

        Checks run before any supplement exists: schema validity, host clock,
        expiry, principal/owner/tenant scope, exact binding lineage for the
        summary and all original references, then the live host authority. Any
        variation or authority error raises a sanitized
        :class:`ContextContractError` that carries no summary text, identifiers
        or authority message.
        """
        scope = _require_principal(principal)
        validated = _validated_summary(summary)
        bound = _validated_binding(binding)
        now = self._current_time()
        if validated.retrieved_at > now:
            raise ContextContractError("summary retrieval time is in the future")
        if validated.expires_at <= now:
            raise ContextContractError("summary evidence is expired")
        if (
            validated.owner_id != scope.owner_id
            or validated.tenant_id != scope.tenant_id
            or bound.owner_id != scope.owner_id
            or bound.tenant_id != scope.tenant_id
        ):
            raise ContextContractError("summary evidence is outside the principal scope")
        digest = summary_digest(validated)
        if (
            bound.source_ref != validated.source_ref
            or bound.source_version != validated.source_version
            or bound.summary_digest != digest
            or bound.references_digest != summary_references_digest(validated.original_references)
        ):
            raise ContextContractError("summary authorization binding is stale")
        if not self._is_authorized(scope, validated, bound):
            raise ContextContractError("summary evidence is not currently authorized")
        release_time = self._current_time()
        if release_time < now:
            raise ContextContractError("the summary clock regressed during authorization")
        if validated.expires_at <= release_time:
            raise ContextContractError("summary evidence is expired")
        try:
            supplement = HostSupplement(
                kind=SegmentKind.SUMMARY,
                owner_id=validated.owner_id,
                tenant_id=validated.tenant_id,
                source_ref=validated.source_ref,
                source_version=validated.source_version,
                retrieved_at=validated.retrieved_at,
                sensitivity=validated.sensitivity,
                provenance=validated.provenance,
                text=validated.text,
            )
        except ValidationError:
            raise ContextContractError("summary evidence is not context-compatible") from None
        return SummaryRecord(
            summary=validated,
            digest=digest,
            supplement=supplement,
        )

    def _is_authorized(
        self,
        principal: Principal,
        summary: DerivedSummary,
        binding: SummaryAuthorizationBinding,
    ) -> bool:
        """Ask the live host authority once; any denial or error fails closed."""
        try:
            return (
                self._authority.is_authorized(principal=principal, summary=summary, binding=binding)
                is True
            )
        except Exception:  # noqa: BLE001 - failures must fail closed without leaking
            return False

    def _current_time(self) -> datetime:
        try:
            value = self._clock()
        except Exception:  # noqa: BLE001 - a broken clock must fail closed
            raise ContextContractError("the summary clock failed") from None
        if not _is_aware_datetime(value):
            raise ContextContractError("the summary clock must return a timezone-aware datetime")
        return value


__all__ = [
    "MAX_SUMMARY_BYTES",
    "MAX_SUMMARY_REFERENCES",
    "MAX_SUMMARY_TEXT_BYTES",
    "SUMMARY_SCHEMA_VERSION",
    "DerivedSummary",
    "SummaryAccessAuthority",
    "SummaryAuthorizationBinding",
    "SummaryRecord",
    "SummaryReference",
    "SummarySupplementAdapter",
    "summary_digest",
    "summary_references_digest",
]
