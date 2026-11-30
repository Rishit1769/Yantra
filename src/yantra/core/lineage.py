"""Immutable lineage, payload references and configuration epochs.

This module is deliberately free of I/O, OS identity and clock access. Callers
supply an aware ``now`` and the live policy/epoch they have already asserted;
the helpers only derive or decide over those values.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_IDENTIFIER_BODY = r"[A-Za-z][A-Za-z0-9_.:-]{0,127}"
_VERSION_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}$"
_TERM_BODY = r"[a-z][a-z0-9_.:-]{0,63}"
_DIGEST_PATTERN = r"^[0-9a-f]{32,128}$"
_MEDIA_TYPE_PATTERN = r"^[a-z][a-z0-9.+-]{0,63}/[A-Za-z0-9.+-]{1,127}$"

_IDENTIFIER_PATTERN = rf"^{_IDENTIFIER_BODY}$"

_IDENTIFIER_PATTERN_RE = re.compile(_IDENTIFIER_BODY)
_TERM_PATTERN_RE = re.compile(_TERM_BODY)

MAX_SOURCES = 32
MAX_PURPOSES = 16
MAX_DESTINATIONS = 16
MAX_DEPENDENCIES = 64


class Classification(StrEnum):
    """Data classification in ascending disclosure sensitivity."""

    PUBLIC = "public"
    USER_PRIVATE = "user-private"
    SENSITIVE = "sensitive"
    CREDENTIAL = "credential"


_CLASSIFICATION_RANK: dict[Classification, int] = {
    Classification.PUBLIC: 0,
    Classification.USER_PRIVATE: 1,
    Classification.SENSITIVE: 2,
    Classification.CREDENTIAL: 3,
}


def classification_rank(classification: Classification) -> int:
    """Return the §27.3 severity rank; higher ranks are stricter."""
    return _CLASSIFICATION_RANK[classification]


class SourceKind(StrEnum):
    """Provenance of a payload, stated explicitly rather than inferred."""

    LOCAL = "local"
    ACCOUNT = "account"
    UNKNOWN = "unknown"


class DisclosureSurface(StrEnum):
    """Where data would be disclosed if authority were granted."""

    LOCAL = "local"
    MODEL = "model"
    REMOTE = "remote"


class DenialReason(StrEnum):
    """Deterministic, fail-closed reasons for refusing an access."""

    UNKNOWN_PROVENANCE = "unknown_provenance"
    EXPIRED = "expired"
    PURPOSE_NOT_PERMITTED = "purpose_not_permitted"
    DESTINATION_NOT_PERMITTED = "destination_not_permitted"
    CREDENTIAL_DISCLOSURE = "credential_disclosure"
    OWNER_MISMATCH = "owner_mismatch"
    STALE_AUTHORIZATION = "stale_authorization"
    POLICY_VERSION_MISMATCH = "policy_version_mismatch"


class LineageDerivationError(ValueError):
    """Raised when inputs cannot produce a valid derived lineage."""


def _validate_terms(values: tuple[str, ...]) -> tuple[str, ...]:
    if any(not value for value in values):
        raise ValueError("scope terms must be non-empty")
    if len(values) != len(set(values)):
        raise ValueError("scope terms must be unique")
    for value in values:
        # Messages stay bounded and never echo the rejected payload.
        if not _TERM_PATTERN_RE.fullmatch(value):
            raise ValueError("invalid scope term")
    return values


def _validate_dependencies(values: tuple[str, ...]) -> tuple[str, ...]:
    if len(values) > MAX_DEPENDENCIES:
        raise ValueError(f"at most {MAX_DEPENDENCIES} deletion dependencies are allowed")
    if len(values) != len(set(values)):
        raise ValueError("deletion dependencies must be unique")
    for value in values:
        if not _IDENTIFIER_PATTERN_RE.fullmatch(value):
            raise ValueError("invalid deletion dependency id")
    return values


def _require_aware(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError("expires_at must be timezone-aware")
    return value


class _AuthorityFields(BaseModel):
    """Shared bounded authority vocabulary for source and derived records."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    purposes: tuple[str, ...] = Field(default=(), max_length=MAX_PURPOSES)
    destinations: tuple[str, ...] = Field(default=(), max_length=MAX_DESTINATIONS)
    expires_at: datetime | None = None

    @field_validator("purposes", "destinations")
    @classmethod
    def _terms_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_terms(values)

    @field_validator("expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime | None) -> datetime | None:
        return _require_aware(value)


class Lineage(_AuthorityFields):
    """Immutable per-source provenance record declared by its producer."""

    owner_id: UUID
    account_id: str | None = Field(default=None, pattern=_IDENTIFIER_PATTERN)
    source_kind: SourceKind
    source_ref: str = Field(pattern=_IDENTIFIER_PATTERN)
    source_version: str = Field(pattern=_VERSION_PATTERN)
    classification: Classification
    provider_policy_version: int = Field(ge=1)
    deletion_dependency_ids: tuple[str, ...] = Field(default=(), max_length=MAX_DEPENDENCIES)
    content_digest: str | None = Field(default=None, pattern=_DIGEST_PATTERN)

    @field_validator("deletion_dependency_ids")
    @classmethod
    def _dependencies_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_dependencies(values)

    @model_validator(mode="after")
    def _source_kind_matches_account(self) -> Lineage:
        if self.source_kind is SourceKind.ACCOUNT and self.account_id is None:
            raise ValueError("account-bound sources require an account_id")
        if self.source_kind is SourceKind.LOCAL and self.account_id is not None:
            raise ValueError("local sources must not declare an account_id")
        if self.source_kind is SourceKind.UNKNOWN and self.account_id is not None:
            raise ValueError("unknown sources must not claim an account_id")
        return self


@dataclass(frozen=True)
class _Aggregate:
    owner_id: UUID
    account_id: str | None
    source_kind: SourceKind
    classification: Classification
    purposes: tuple[str, ...]
    destinations: tuple[str, ...]
    provider_policy_version: int
    expires_at: datetime | None
    deletion_dependency_ids: tuple[str, ...]


def _intersect(declarations: Sequence[tuple[str, ...]]) -> tuple[str, ...]:
    common = set(declarations[0])
    for declared in declarations[1:]:
        common &= set(declared)
    return tuple(sorted(common))


def _aggregate(sources: Sequence[Lineage]) -> _Aggregate:
    records = tuple(sources)
    if not records:
        raise LineageDerivationError("derivation requires at least one source")
    if len(records) > MAX_SOURCES:
        raise LineageDerivationError(f"at most {MAX_SOURCES} sources may be derived")

    owners = {record.owner_id for record in records}
    if len(owners) != 1:
        raise LineageDerivationError("all lineage sources must share one owner_id")

    policy_versions = {record.provider_policy_version for record in records}
    if len(policy_versions) != 1:
        raise LineageDerivationError("conflicting provider policy versions cannot be merged")

    if all(record.source_kind is SourceKind.LOCAL for record in records):
        source_kind = SourceKind.LOCAL
        account_id = None
    elif all(record.source_kind is SourceKind.ACCOUNT for record in records):
        accounts = {record.account_id for record in records}
        if len(accounts) == 1:
            source_kind = SourceKind.ACCOUNT
            account_id = records[0].account_id
        else:
            source_kind = SourceKind.UNKNOWN
            account_id = None
    else:
        source_kind = SourceKind.UNKNOWN
        account_id = None

    dependencies = tuple(
        sorted({dependency for record in records for dependency in record.deletion_dependency_ids})
    )
    if len(dependencies) > MAX_DEPENDENCIES:
        raise LineageDerivationError(
            f"at most {MAX_DEPENDENCIES} deletion dependencies may be derived"
        )

    expiries = [record.expires_at for record in records if record.expires_at is not None]
    return _Aggregate(
        owner_id=records[0].owner_id,
        account_id=account_id,
        source_kind=source_kind,
        classification=max(
            (record.classification for record in records),
            key=classification_rank,
        ),
        purposes=_intersect([record.purposes for record in records]),
        destinations=_intersect([record.destinations for record in records]),
        provider_policy_version=records[0].provider_policy_version,
        expires_at=min(expiries) if expiries else None,
        deletion_dependency_ids=dependencies,
    )


class DerivedLineage(_AuthorityFields):
    """Aggregate of one or more sources; every source record is preserved."""

    owner_id: UUID
    account_id: str | None = Field(default=None, pattern=_IDENTIFIER_PATTERN)
    source_kind: SourceKind
    classification: Classification
    provider_policy_version: int = Field(ge=1)
    deletion_dependency_ids: tuple[str, ...] = Field(default=(), max_length=MAX_DEPENDENCIES)
    content_digest: None = None
    sources: tuple[Lineage, ...] = Field(min_length=1, max_length=MAX_SOURCES)

    @field_validator("deletion_dependency_ids")
    @classmethod
    def _dependencies_are_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _validate_dependencies(values)

    @model_validator(mode="after")
    def _matches_sources(self) -> DerivedLineage:
        expected = _aggregate(self.sources)
        mismatches = [
            name
            for name in (
                "owner_id",
                "account_id",
                "source_kind",
                "classification",
                "purposes",
                "destinations",
                "provider_policy_version",
                "expires_at",
                "deletion_dependency_ids",
            )
            if getattr(self, name) != getattr(expected, name)
        ]
        if mismatches:
            raise ValueError(f"derived lineage does not match its sources: {mismatches}")
        return self


def derive_lineage(sources: Sequence[Lineage]) -> DerivedLineage:
    """Derive the intersect/shortest-expiry/strongest-classification aggregate."""
    expected = _aggregate(sources)
    return DerivedLineage(
        owner_id=expected.owner_id,
        account_id=expected.account_id,
        source_kind=expected.source_kind,
        classification=expected.classification,
        purposes=expected.purposes,
        destinations=expected.destinations,
        provider_policy_version=expected.provider_policy_version,
        expires_at=expected.expires_at,
        deletion_dependency_ids=expected.deletion_dependency_ids,
        sources=tuple(sources),
    )


class PayloadRef(BaseModel):
    """Opaque payload metadata; references and IDs never convey authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: str = Field(pattern=_IDENTIFIER_PATTERN)
    size: int = Field(ge=0, le=2**63 - 1)
    media_type: str = Field(pattern=_MEDIA_TYPE_PATTERN)
    lineage_id: str = Field(pattern=_IDENTIFIER_PATTERN)
    version: int = Field(ge=1)


class ConfigEpoch(BaseModel):
    """Typed configuration pin; preference digests are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(ge=1)
    schema_version: int = Field(ge=1)
    preference_digest: str = Field(pattern=_DIGEST_PATTERN)
    policy_version: int = Field(ge=1)
    grant_version: int = Field(ge=1)
    resource_ceiling_version: int = Field(ge=1)


class AccessDecision(BaseModel):
    """Fail-closed result; a denial always carries at least one reason."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reasons: tuple[DenialReason, ...] = ()

    @model_validator(mode="after")
    def _reasons_match_verdict(self) -> AccessDecision:
        if self.allowed and self.reasons:
            raise ValueError("allowed decisions must not carry denial reasons")
        if not self.allowed and not self.reasons:
            raise ValueError("denied decisions must carry a denial reason")
        return self


def _require_lineage(lineage: object) -> Lineage | DerivedLineage:
    if isinstance(lineage, Lineage) or isinstance(lineage, DerivedLineage):
        return lineage
    raise TypeError("lineage authority requires a Lineage or DerivedLineage")


def _require_authenticated_owner(owner_id: object) -> UUID:
    if not isinstance(owner_id, UUID):
        raise TypeError("owner_id must be the authenticated owner's UUID")
    return owner_id


def _require_policy_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("current_provider_policy_version must be a positive integer")
    return value


def authorize_lineage_access(
    lineage: Lineage | DerivedLineage,
    *,
    owner_id: UUID,
    current_provider_policy_version: int,
    purpose: str,
    destination: str,
    surface: DisclosureSurface,
    snapshot: ConfigEpoch,
    current: ConfigEpoch,
    now: datetime,
) -> AccessDecision:
    """Decide disclosure against the authenticated owner, live policy and pinned epoch.

    ``owner_id`` and ``current_provider_policy_version`` are trusted caller
    inputs: the caller authenticates the owner and resolves the current source
    and account policy, and must deny before calling when either is unknown.
    """
    _require_lineage(lineage)
    authenticated_owner = _require_authenticated_owner(owner_id)
    resolved_policy_version = _require_policy_version(current_provider_policy_version)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    reasons: list[DenialReason] = []
    if lineage.owner_id != authenticated_owner:
        reasons.append(DenialReason.OWNER_MISMATCH)
    if (
        current.version < snapshot.version
        or current.policy_version != snapshot.policy_version
        or current.grant_version != snapshot.grant_version
        or current.resource_ceiling_version != snapshot.resource_ceiling_version
    ):
        reasons.append(DenialReason.STALE_AUTHORIZATION)
    if lineage.provider_policy_version != resolved_policy_version:
        reasons.append(DenialReason.POLICY_VERSION_MISMATCH)
    if lineage.source_kind is SourceKind.UNKNOWN:
        reasons.append(DenialReason.UNKNOWN_PROVENANCE)
    if lineage.expires_at is not None and now >= lineage.expires_at:
        reasons.append(DenialReason.EXPIRED)
    if purpose not in lineage.purposes:
        reasons.append(DenialReason.PURPOSE_NOT_PERMITTED)
    if destination not in lineage.destinations:
        reasons.append(DenialReason.DESTINATION_NOT_PERMITTED)
    if (
        lineage.classification is Classification.CREDENTIAL
        and surface is not DisclosureSurface.LOCAL
    ):
        reasons.append(DenialReason.CREDENTIAL_DISCLOSURE)

    return AccessDecision(allowed=not reasons, reasons=tuple(reasons))
