"""Pure, fail-closed admission gates for retained memory (§14.1-§14.4).

Nothing here persists, retrieves or calls a provider. Each function inspects a
caller-supplied record or query against the host-supplied
:class:`~yantra.core.identity.Principal`, the trusted ``now`` and the live
policy version, and returns a :class:`MemoryDecision`. Privileged outcomes
(explicit retention consent and any broader query scope) additionally require a
host-bound authority object to approve the exact record or query; a flag or
grant carried by the request can never authorize itself. A denied decision
always carries at least one typed :class:`MemoryDenialReason`; no reason string
ever echoes recorded content.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, model_validator

from yantra.core.identity import Principal
from yantra.core.lineage import Classification, SourceKind, classification_rank
from yantra.memory.contracts import (
    MAX_RETENTION_DAYS,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    RetentionConsent,
    SearchStrategy,
)


class RetentionAuthority(Protocol):
    """Host-bound authority that approves retaining one exact record."""

    def authorize_retention(self, record: MemoryRecord) -> bool:
        """Return True only when the host independently authorized this record."""
        ...


class ScopeAuthority(Protocol):
    """Host-bound authority that approves one exact broader-scope query."""

    def authorize_scope(self, query: MemoryQuery, grant: MemoryScopeGrant) -> bool:
        """Return True only when the host independently authorized this query/grant."""
        ...


class MemoryDenialReason(StrEnum):
    """Deterministic reasons for refusing to retain or retrieve memory."""

    WORKING_MEMORY_NOT_RETAINABLE = "working_memory_not_retainable"
    CONSENT_REQUIRED = "consent_required"
    CONSENT_UNAUTHORIZED = "consent_unauthorized"
    EXPIRY_REQUIRED = "expiry_required"
    EXPIRED = "expired"
    RETENTION_EXCEEDS_BOUND = "retention_exceeds_bound"
    EXPIRY_EXCEEDS_SOURCE = "expiry_exceeds_source"
    FUTURE_TIMESTAMP = "future_timestamp"
    OWNER_MISMATCH = "owner_mismatch"
    TENANT_MISMATCH = "tenant_mismatch"
    PROVENANCE_OWNER_MISMATCH = "provenance_owner_mismatch"
    UNKNOWN_PROVENANCE = "unknown_provenance"
    CREDENTIAL_SENSITIVITY = "credential_sensitivity"
    CLASSIFICATION_DOWNGRADED = "classification_downgraded"
    POLICY_REF_MISMATCH = "policy_ref_mismatch"
    POLICY_VERSION_MISMATCH = "policy_version_mismatch"
    UNAUTHORIZED_SCOPE = "unauthorized_scope"
    SCOPE_UNAUTHORIZED = "scope_unauthorized"
    SCOPE_GRANT_EXPIRED = "scope_grant_expired"
    FOREIGN_SCOPE = "foreign_scope"
    UNAUTHORIZED_SEARCH_STRATEGY = "unauthorized_search_strategy"
    KIND_NOT_PERMITTED = "kind_not_permitted"
    OUTSIDE_TIME_FILTER = "outside_time_filter"
    PURPOSE_NOT_PERMITTED = "purpose_not_permitted"
    DESTINATION_NOT_PERMITTED = "destination_not_permitted"
    HYDRATION_UNAUTHORIZED = "hydration_unauthorized"
    EMPTY_HYDRATION = "empty_hydration"
    STALE_CANDIDATE = "stale_candidate"
    RECORD_INVALIDATED = "record_invalidated"
    CONTENT_INTEGRITY_MISMATCH = "content_integrity_mismatch"


class MemoryDecision(BaseModel):
    """Fail-closed admission verdict with typed, deduplicated reasons."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reasons: tuple[MemoryDenialReason, ...] = ()

    @model_validator(mode="after")
    def _reasons_match_verdict(self) -> MemoryDecision:
        if self.allowed and self.reasons:
            raise ValueError("allowed decisions must not carry denial reasons")
        if not self.allowed and not self.reasons:
            raise ValueError("denied decisions must carry a denial reason")
        return self


def _decision(reasons: list[MemoryDenialReason]) -> MemoryDecision:
    ordered = tuple(dict.fromkeys(reasons))
    return MemoryDecision(allowed=not ordered, reasons=ordered)


def _require_aware_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now


def _require_policy_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("current_policy_version must be a positive integer")
    return value


def admit_memory_write(
    record: MemoryRecord,
    *,
    principal: Principal,
    current_policy_version: int,
    now: datetime,
    authority: RetentionAuthority | None = None,
    max_retention_days: int = MAX_RETENTION_DAYS,
) -> MemoryDecision:
    """Decide whether one record may be retained.

    The principal, live policy version, clock and authority are trusted host
    inputs. The decision never depends on the tenant label inside the record's
    provenance, only on the authenticated principal it must match. The record's
    own consent, policy label, classification and expiry are claims that are
    verified against the host inputs and the source lineage; they can only
    narrow, never broaden, authority.
    """
    _require_aware_now(now)
    policy_version = _require_policy_version(current_policy_version)
    if isinstance(max_retention_days, bool) or max_retention_days < 1:
        raise ValueError("max_retention_days must be a positive integer")

    reasons: list[MemoryDenialReason] = []

    if record.kind is MemoryKind.WORKING:
        reasons.append(MemoryDenialReason.WORKING_MEMORY_NOT_RETAINABLE)
    if record.owner_id != principal.owner_id:
        reasons.append(MemoryDenialReason.OWNER_MISMATCH)
    if record.tenant_id != principal.tenant_id:
        reasons.append(MemoryDenialReason.TENANT_MISMATCH)
    if record.provenance.owner_id != record.owner_id:
        reasons.append(MemoryDenialReason.PROVENANCE_OWNER_MISMATCH)
    if record.provenance.source_kind is SourceKind.UNKNOWN:
        reasons.append(MemoryDenialReason.UNKNOWN_PROVENANCE)
    if record.provenance.provider_policy_version != policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)
    if record.retention_policy.policy_ref != principal.policy_ref:
        reasons.append(MemoryDenialReason.POLICY_REF_MISMATCH)
    if record.retention_policy.policy_version != policy_version:
        reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)
    if record.retention_policy.consent is not RetentionConsent.EXPLICIT_OPT_IN:
        reasons.append(MemoryDenialReason.CONSENT_REQUIRED)
    if record.sensitivity is Classification.CREDENTIAL:
        reasons.append(MemoryDenialReason.CREDENTIAL_SENSITIVITY)
    if classification_rank(record.sensitivity) < classification_rank(
        record.provenance.classification
    ):
        reasons.append(MemoryDenialReason.CLASSIFICATION_DOWNGRADED)

    if record.created_at > now or record.updated_at > now:
        reasons.append(MemoryDenialReason.FUTURE_TIMESTAMP)

    if record.expiry is None:
        reasons.append(MemoryDenialReason.EXPIRY_REQUIRED)
    elif now >= record.expiry:
        reasons.append(MemoryDenialReason.EXPIRED)
    elif record.expiry > now + timedelta(days=max_retention_days):
        reasons.append(MemoryDenialReason.RETENTION_EXCEEDS_BOUND)

    provenance_expiry = record.provenance.expires_at
    if provenance_expiry is not None:
        if now >= provenance_expiry:
            reasons.append(MemoryDenialReason.EXPIRED)
        elif record.expiry is not None and record.expiry > provenance_expiry:
            reasons.append(MemoryDenialReason.EXPIRY_EXCEEDS_SOURCE)

    if not reasons and (authority is None or authority.authorize_retention(record) is not True):
        reasons.append(MemoryDenialReason.CONSENT_UNAUTHORIZED)
    return _decision(reasons)


def admit_memory_query(
    query: MemoryQuery,
    *,
    principal: Principal,
    current_policy_version: int,
    now: datetime,
    scope_grant: MemoryScopeGrant | None = None,
    authority: ScopeAuthority | None = None,
) -> MemoryDecision:
    """Decide whether one bounded query may be issued.

    Owner-scoped keyword search needs no separate authorization. Any
    ``scope_refs`` request requires an explicit, unexpired grant that matches
    the authenticated principal and policy, and a host-bound authority that
    approves the exact query and grant. A non-keyword strategy is always
    denied because no authorized embedding route exists in this unit.
    """
    _require_aware_now(now)
    policy_version = _require_policy_version(current_policy_version)

    reasons: list[MemoryDenialReason] = []

    if query.search_strategy is not SearchStrategy.KEYWORD:
        reasons.append(MemoryDenialReason.UNAUTHORIZED_SEARCH_STRATEGY)

    if query.scope_refs:
        if scope_grant is None:
            reasons.append(MemoryDenialReason.UNAUTHORIZED_SCOPE)
            return _decision(reasons)

        scope_reasons: list[MemoryDenialReason] = []
        if (
            scope_grant.owner_id != principal.owner_id
            or scope_grant.tenant_id != principal.tenant_id
        ):
            scope_reasons.append(MemoryDenialReason.FOREIGN_SCOPE)
        if now >= scope_grant.expires_at:
            scope_reasons.append(MemoryDenialReason.SCOPE_GRANT_EXPIRED)
        if scope_grant.policy_ref != principal.policy_ref:
            scope_reasons.append(MemoryDenialReason.POLICY_REF_MISMATCH)
        if scope_grant.policy_version != policy_version:
            scope_reasons.append(MemoryDenialReason.POLICY_VERSION_MISMATCH)
        if not set(query.scope_refs).issubset(scope_grant.scope_refs):
            scope_reasons.append(MemoryDenialReason.UNAUTHORIZED_SCOPE)
        reasons.extend(scope_reasons)

        if not reasons and (
            authority is None or authority.authorize_scope(query, scope_grant) is not True
        ):
            reasons.append(MemoryDenialReason.SCOPE_UNAUTHORIZED)

    return _decision(reasons)


__all__ = [
    "MemoryDecision",
    "MemoryDenialReason",
    "RetentionAuthority",
    "ScopeAuthority",
    "admit_memory_query",
    "admit_memory_write",
]
