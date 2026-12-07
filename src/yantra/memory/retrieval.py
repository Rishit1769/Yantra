"""Bounded keyword ranking and scoped hydration over a trusted host port.

This module is still pure: it never touches storage, a vector index, a network
or an embedding provider. Keyword candidate lookup and content hydration are
supplied by host-owned adapters, and this module only decides which candidates
may be hydrated and how much of each snippet may be returned.

Retrieval ordering is a documented deterministic policy over bounded metadata:
``0.5 * confidence + 0.3 * recency + 0.2 * provenance_strength``. Recency decays
linearly over a 30-day horizon; provenance strength is 1.0 for account sources
and 0.5 for local sources. Unknown provenance is never eligible. Hits expose the
exact source references and a canonical provenance digest, and every hit is
explicitly lower-trust context.

Content is fetched only after query admission, candidate-scope/consent/expiry
checks and a host-bound hydration authority have all approved the exact record.
Revocation is delegated to that authority, which is consulted immediately
before each hydration and re-consulted after the port returns content; a
missing or denying authority on either check produces no content. Candidate
iterables are consumed at most one item past their cap, so an overlong or
streaming feed is refused before hydration. Snippets are measured in UTF-8
bytes and truncated only on code-point boundaries, so multibyte text can never
exceed the token budget.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from itertools import islice
from typing import Annotated, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from yantra.core.errors import YantraError
from yantra.core.identity import Principal
from yantra.core.lineage import (
    Classification,
    DisclosureSurface,
    SourceKind,
    classification_rank,
)
from yantra.core.serialization import canonical_json_digest
from yantra.memory.admission import (
    MemoryDecision,
    MemoryDenialReason,
    ScopeAuthority,
    admit_memory_query,
)
from yantra.memory.contracts import (
    MAX_SNIPPET_CHARS,
    MemoryHit,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    RetentionConsent,
    ScoreType,
)

#: Hard ceiling on metadata candidates requested from the host port.
MAX_CANDIDATES: Final = 200

#: Candidate oversampling factor applied to ``max_results`` before hydration.
CANDIDATE_MULTIPLIER: Final = 5

#: Linear recency horizon; older records contribute no recency score.
RECENCY_HORIZON_DAYS: Final = 30.0

#: Deterministic token estimate: one token per four UTF-8 bytes.

CONFIDENCE_WEIGHT: Final = 0.5
RECENCY_WEIGHT: Final = 0.3
PROVENANCE_WEIGHT: Final = 0.2

#: Provenance strength by declared source kind; unknown is never eligible.
_PROVENANCE_STRENGTH: Final[dict[SourceKind, float]] = {
    SourceKind.ACCOUNT: 1.0,
    SourceKind.LOCAL: 0.5,
    SourceKind.UNKNOWN: 0.0,
}

#: Lineage purpose/destination terms, matching the core lineage vocabulary.
BoundedTerm = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,63}$")]

#: Digest schema for the exact provenance attached to a hit.
PROVENANCE_SCHEMA_VERSION: Final = "memory.provenance/1"


class MemoryRetrievalError(YantraError):
    """A host retrieval port violated its bounded contract."""

    code = "memory_retrieval_error"


class RetrievalContext(BaseModel):
    """Purpose, destination and disclosure surface of the current retrieval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: BoundedTerm
    destination: BoundedTerm
    surface: DisclosureSurface = DisclosureSurface.MODEL


class HydratedMemory(BaseModel):
    """Bounded snippet text returned by the trusted hydration port.

    The host must return user-facing memory content only: never credentials,
    hidden provider reasoning, search locators or file paths. The length bound
    is enforced here regardless of the port's own limits.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=False)

    text: str = Field(max_length=MAX_SNIPPET_CHARS)


class MemoryCandidatePort(Protocol):
    """Host-owned bounded metadata lookup; returns records, never content.

    The adapter is trusted to perform owner-scoped keyword matching and its
    own relevance ordering, and must yield at most ``limit`` records. This
    module never materializes more than ``limit + 1`` items and refuses an
    overlong or streaming feed before any hydration.
    """

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> Iterable[MemoryRecord]:
        """Yield at most ``limit`` owner/tenant-scoped candidate records."""
        ...


class MemoryHydrationPort(Protocol):
    """Host-owned bounded content lookup for an already-admitted record."""

    def hydrate(
        self,
        record: MemoryRecord,
        *,
        principal: Principal,
        now: datetime,
        max_chars: int,
    ) -> HydratedMemory:
        """Return at most ``max_chars`` characters of content for ``record``."""
        ...


class HydrationAuthority(Protocol):
    """Host-bound current-authority gate consulted before every hydration.

    Implementations consult revocation state and any live disclosure policy for
    the exact record, query and context. Returning anything but ``True``
    suppresses hydration.
    """

    def authorize_hydration(
        self,
        record: MemoryRecord,
        query: MemoryQuery,
        context: RetrievalContext,
        *,
        principal: Principal,
        now: datetime,
    ) -> bool:
        """Return True only when this exact hydration is currently authorized."""
        ...


class MemoryRetrievalResult(BaseModel):
    """Bounded retrieval outcome with typed denials and budget accounting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: MemoryDecision
    hits: tuple[MemoryHit, ...] = ()
    total_tokens: int = Field(default=0, ge=0)
    token_budget: int = Field(default=0, ge=0)
    candidates_received: int = Field(default=0, ge=0)
    candidates_eligible: int = Field(default=0, ge=0)
    candidates_denied: int = Field(default=0, ge=0)
    denied_reasons: tuple[MemoryDenialReason, ...] = ()
    truncated: bool = False

    @model_validator(mode="after")
    def _result_is_consistent(self) -> MemoryRetrievalResult:
        if not self.decision.allowed and (self.hits or self.total_tokens):
            raise ValueError("a denied query must not return hits or token usage")
        if self.total_tokens > self.token_budget:
            raise ValueError("total_tokens must not exceed the query token budget")
        if self.candidates_received > MAX_CANDIDATES:
            raise ValueError("candidates_received exceeds the candidate ceiling")
        return self


def _require_aware_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _require_positive(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _utf8_length(text: str) -> int:
    """Return the UTF-8 byte length, rejecting text that cannot be encoded."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise MemoryRetrievalError("memory text must be valid UTF-8") from exc


def estimate_tokens(text: str) -> int:
    """Return a conservative token estimate from the UTF-8 byte length.

    Multibyte characters cost their encoded size, so a snippet with few code
    points but wide characters is never under-counted.
    """
    return _utf8_length(text)


def _truncate_snippet(text: str, *, max_chars: int, max_bytes: int) -> str:
    """Return the longest prefix within both caps, cut on a code-point boundary.

    ``text`` is already validated as UTF-8, so every per-character encoded
    length is well defined and the returned prefix is always valid text.
    """
    if max_chars < 1 or max_bytes < 1:
        return ""
    limit = min(len(text), max_chars)
    used = 0
    for index in range(limit):
        size = len(text[index].encode("utf-8"))
        if used + size > max_bytes:
            return text[:index]
        used += size
    return text[:limit]


def memory_provenance_digest(record: MemoryRecord) -> str:
    """Return a digest binding exact source refs to exact lineage metadata."""
    return canonical_json_digest(
        {
            "source_refs": list(record.source_refs),
            "provenance": record.provenance.model_dump(mode="json"),
        },
        schema_version=PROVENANCE_SCHEMA_VERSION,
    )


def memory_retrieval_score(record: MemoryRecord, *, now: datetime) -> float:
    """Return the documented deterministic confidence/recency/provenance score."""
    age_seconds = (now - record.updated_at).total_seconds()
    if age_seconds <= 0:
        recency = 1.0
    else:
        recency = max(0.0, 1.0 - age_seconds / (RECENCY_HORIZON_DAYS * 86_400.0))
    provenance = _PROVENANCE_STRENGTH[record.provenance.source_kind]
    score = (
        CONFIDENCE_WEIGHT * record.confidence
        + RECENCY_WEIGHT * recency
        + PROVENANCE_WEIGHT * provenance
    )
    return round(min(1.0, max(0.0, score)), 6)


def _dedupe(reasons: list[MemoryDenialReason]) -> tuple[MemoryDenialReason, ...]:
    return tuple(dict.fromkeys(reasons))


def _candidate_reasons(
    record: MemoryRecord,
    query: MemoryQuery,
    context: RetrievalContext,
    *,
    principal: Principal,
    current_policy_version: int,
    now: datetime,
) -> tuple[MemoryDenialReason, ...]:
    """Return every reason this exact record may not be retrieved now."""
    reasons: list[MemoryDenialReason] = []

    if record.kind not in query.allowed_kinds:
        reasons.append(MemoryDenialReason.KIND_NOT_PERMITTED)
    if record.owner_id != principal.owner_id:
        reasons.append(MemoryDenialReason.OWNER_MISMATCH)
    if record.tenant_id != principal.tenant_id:
        reasons.append(MemoryDenialReason.TENANT_MISMATCH)
    if record.retention_policy.consent is not RetentionConsent.EXPLICIT_OPT_IN:
        reasons.append(MemoryDenialReason.CONSENT_REQUIRED)
    if record.retention_policy.policy_ref != principal.policy_ref:
        reasons.append(MemoryDenialReason.POLICY_REF_MISMATCH)
    if record.retention_policy.policy_version != current_policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)

    if record.expiry is None:
        reasons.append(MemoryDenialReason.EXPIRY_REQUIRED)
    elif now >= record.expiry:
        reasons.append(MemoryDenialReason.EXPIRED)

    provenance = record.provenance
    if provenance.source_kind is SourceKind.UNKNOWN:
        reasons.append(MemoryDenialReason.UNKNOWN_PROVENANCE)
    if provenance.owner_id != record.owner_id:
        reasons.append(MemoryDenialReason.PROVENANCE_OWNER_MISMATCH)
    if provenance.provider_policy_version != current_policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)
    if provenance.expires_at is not None and now >= provenance.expires_at:
        reasons.append(MemoryDenialReason.EXPIRED)
    if context.purpose not in provenance.purposes:
        reasons.append(MemoryDenialReason.PURPOSE_NOT_PERMITTED)
    if context.destination not in provenance.destinations:
        reasons.append(MemoryDenialReason.DESTINATION_NOT_PERMITTED)

    if record.sensitivity is Classification.CREDENTIAL:
        reasons.append(MemoryDenialReason.CREDENTIAL_SENSITIVITY)
    if classification_rank(record.sensitivity) < classification_rank(provenance.classification):
        reasons.append(MemoryDenialReason.CLASSIFICATION_DOWNGRADED)
    if (
        provenance.classification is Classification.CREDENTIAL
        and context.surface is not DisclosureSurface.LOCAL
    ):
        reasons.append(MemoryDenialReason.CREDENTIAL_SENSITIVITY)

    if record.created_at > now or record.updated_at > now:
        reasons.append(MemoryDenialReason.FUTURE_TIMESTAMP)

    time_filter = query.time_filter
    if time_filter is not None:
        if time_filter.start is not None and record.updated_at < time_filter.start:
            reasons.append(MemoryDenialReason.OUTSIDE_TIME_FILTER)
        if time_filter.end is not None and record.updated_at > time_filter.end:
            reasons.append(MemoryDenialReason.OUTSIDE_TIME_FILTER)

    if query.scope_refs and not set(record.source_refs) & set(query.scope_refs):
        reasons.append(MemoryDenialReason.UNAUTHORIZED_SCOPE)

    return _dedupe(reasons)


def retrieve_memory(
    query: MemoryQuery,
    *,
    principal: Principal,
    current_policy_version: int,
    now: datetime,
    context: RetrievalContext,
    candidates: MemoryCandidatePort,
    hydrator: MemoryHydrationPort,
    scope_grant: MemoryScopeGrant | None = None,
    scope_authority: ScopeAuthority | None = None,
    hydration_authority: HydrationAuthority | None = None,
    max_candidates: int = MAX_CANDIDATES,
) -> MemoryRetrievalResult:
    """Rank admitted candidates and hydrate a bounded result set.

    The query is admitted first; on denial no port is called at all. Candidate
    metadata is filtered against owner/tenant, kind, consent, policy, expiry,
    provenance purpose/destination, classification, time window and scope
    before any hydration. The hydration authority is then consulted for the
    exact record immediately before the port returns content.
    """
    _require_aware_now(now)
    policy_version = _require_positive(current_policy_version, "current_policy_version")
    _require_positive(max_candidates, "max_candidates")
    candidate_limit = min(max_candidates, MAX_CANDIDATES)

    decision = admit_memory_query(
        query,
        principal=principal,
        current_policy_version=policy_version,
        now=now,
        scope_grant=scope_grant,
        authority=scope_authority,
    )
    if not decision.allowed:
        return MemoryRetrievalResult(
            decision=decision,
            token_budget=query.token_budget,
        )

    received = tuple(
        islice(
            candidates.candidates(query, principal=principal, now=now, limit=candidate_limit),
            candidate_limit + 1,
        )
    )
    if len(received) > candidate_limit:
        raise MemoryRetrievalError("candidate port exceeded its requested bound")

    eligible: list[MemoryRecord] = []
    denied: list[MemoryDenialReason] = []
    denied_count = 0
    for record in received:
        reasons = _candidate_reasons(
            record,
            query,
            context,
            principal=principal,
            current_policy_version=policy_version,
            now=now,
        )
        if reasons:
            denied.extend(reasons)
            denied_count += 1
        else:
            eligible.append(record)

    eligible.sort(
        key=lambda record: (
            -memory_retrieval_score(record, now=now),
            -record.updated_at.timestamp(),
            str(record.memory_id),
        )
    )

    hits: list[MemoryHit] = []
    total_tokens = 0
    truncated = False
    for record in eligible:
        if len(hits) >= query.max_results:
            truncated = True
            break
        remaining = query.token_budget - total_tokens
        if remaining <= 0:
            truncated = True
            break

        recheck = _candidate_reasons(
            record,
            query,
            context,
            principal=principal,
            current_policy_version=policy_version,
            now=now,
        )
        if recheck:
            denied.extend(recheck)
            denied_count += 1
            continue

        if hydration_authority is None or (
            hydration_authority.authorize_hydration(
                record,
                query,
                context,
                principal=principal,
                now=now,
            )
            is not True
        ):
            denied.append(MemoryDenialReason.HYDRATION_UNAUTHORIZED)
            denied_count += 1
            continue

        max_chars = min(MAX_SNIPPET_CHARS, remaining)
        max_bytes = remaining
        hydrated = hydrator.hydrate(record, principal=principal, now=now, max_chars=max_chars)
        if not isinstance(hydrated, HydratedMemory):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise MemoryRetrievalError("hydration port returned a malformed result")
        if len(hydrated.text) > MAX_SNIPPET_CHARS:
            raise MemoryRetrievalError("hydration port returned over-limit content")
        _utf8_length(hydrated.text)

        # Revalidate exact current authorization after hydration and before any
        # content is used: a revocation during hydration must yield no hit.
        # The pre-hydration check above guarantees the authority is present.
        if (
            hydration_authority.authorize_hydration(
                record,
                query,
                context,
                principal=principal,
                now=now,
            )
            is not True
        ):
            denied.append(MemoryDenialReason.HYDRATION_UNAUTHORIZED)
            denied_count += 1
            continue

        snippet = _truncate_snippet(hydrated.text, max_chars=max_chars, max_bytes=max_bytes)
        if snippet != hydrated.text:
            truncated = True
        if not snippet:
            denied.append(MemoryDenialReason.EMPTY_HYDRATION)
            denied_count += 1
            continue

        tokens = estimate_tokens(snippet)
        hits.append(
            MemoryHit(
                record_id=record.memory_id,
                score=memory_retrieval_score(record, now=now),
                score_type=ScoreType.COMPOSITE,
                source_refs=record.source_refs,
                snippet=snippet,
                confidence=record.confidence,
                provenance_digest=memory_provenance_digest(record),
            )
        )
        total_tokens += tokens

    if len(eligible) > len(hits):
        truncated = True

    return MemoryRetrievalResult(
        decision=decision,
        hits=tuple(hits),
        total_tokens=total_tokens,
        token_budget=query.token_budget,
        candidates_received=len(received),
        candidates_eligible=len(eligible),
        candidates_denied=denied_count,
        denied_reasons=_dedupe(denied),
        truncated=truncated,
    )


__all__ = [
    "CANDIDATE_MULTIPLIER",
    "CONFIDENCE_WEIGHT",
    "MAX_CANDIDATES",
    "PROVENANCE_SCHEMA_VERSION",
    "RECENCY_HORIZON_DAYS",
    "RECENCY_WEIGHT",
    "HydratedMemory",
    "HydrationAuthority",
    "MemoryCandidatePort",
    "MemoryHydrationPort",
    "MemoryRetrievalError",
    "MemoryRetrievalResult",
    "RetrievalContext",
    "estimate_tokens",
    "memory_provenance_digest",
    "memory_retrieval_score",
    "retrieve_memory",
]
