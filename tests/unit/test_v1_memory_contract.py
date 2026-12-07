"""Focused tests for the V1 bounded memory contracts and admission gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory import (
    MAX_RESULTS,
    MAX_RETENTION_DAYS,
    MAX_SNIPPET_CHARS,
    MAX_SOURCE_REFS,
    MAX_TOKEN_BUDGET,
    MemoryDecision,
    MemoryDenialReason,
    MemoryHit,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    MemoryTimeFilter,
    RetentionAuthority,
    RetentionConsent,
    RetentionPolicy,
    ScopeAuthority,
    ScoreType,
    SearchStrategy,
    admit_memory_query,
    admit_memory_write,
    memory_record_digest,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
POLICY_REF = "memory.default"
POLICY_VERSION = 1

PRINCIPAL = Principal(
    owner_id=OWNER,
    tenant_id=TENANT,
    instance_id=UUID("323e4567-e89b-12d3-a456-426614174002"),
    channel="local",
    policy_ref=POLICY_REF,
    trust_level=TrustLevel.STANDARD,
)


class AllowRetention:
    """Test host authority that records the exact record it was asked about."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryRecord] = []

    def authorize_retention(self, record: MemoryRecord) -> bool:
        self.seen.append(record)
        return self.allow


class AllowScope:
    """Test host authority that records the exact query and grant it was asked about."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[tuple[MemoryQuery, MemoryScopeGrant]] = []

    def authorize_scope(self, query: MemoryQuery, grant: MemoryScopeGrant) -> bool:
        self.seen.append((query, grant))
        return self.allow


def _lineage(**overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "source_kind": SourceKind.LOCAL,
        "source_ref": "run-1",
        "source_version": "1",
        "classification": Classification.USER_PRIVATE,
        "provider_policy_version": POLICY_VERSION,
        "expires_at": None,
    }
    values.update(overrides)
    return Lineage(**values)  # type: ignore[arg-type]


def _content_ref(**overrides: object) -> PayloadRef:
    values: dict[str, object] = {
        "ref": "content-a",
        "size": 128,
        "media_type": "text/plain",
        "lineage_id": "lineage-a",
        "version": 1,
    }
    values.update(overrides)
    return PayloadRef(**values)  # type: ignore[arg-type]


def _retention(**overrides: object) -> RetentionPolicy:
    values: dict[str, object] = {
        "consent": RetentionConsent.EXPLICIT_OPT_IN,
        "policy_ref": POLICY_REF,
        "policy_version": POLICY_VERSION,
    }
    values.update(overrides)
    return RetentionPolicy(**values)  # type: ignore[arg-type]


def _record_data(**overrides: object) -> dict[str, object]:
    values: dict[str, object] = {
        "memory_id": uuid4(),
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "kind": MemoryKind.EPISODIC,
        "content_ref": _content_ref(),
        "source_refs": ("run-1",),
        "created_at": NOW - timedelta(hours=1),
        "updated_at": NOW,
        "expiry": NOW + timedelta(days=30),
        "sensitivity": Classification.USER_PRIVATE,
        "confidence": 0.75,
        "retention_policy": _retention(),
        "provenance": _lineage(),
    }
    values.update(overrides)
    return values


def _record(**overrides: object) -> MemoryRecord:
    return MemoryRecord(**_record_data(**overrides))  # type: ignore[arg-type]


def _query(**overrides: object) -> MemoryQuery:
    values: dict[str, object] = {
        "query": "release checklist",
        "allowed_kinds": (MemoryKind.EPISODIC, MemoryKind.SEMANTIC),
        "scope_refs": (),
    }
    values.update(overrides)
    return MemoryQuery(**values)  # type: ignore[arg-type]


def _grant(**overrides: object) -> MemoryScopeGrant:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "scope_refs": ("team-a", "team-b"),
        "policy_ref": POLICY_REF,
        "policy_version": POLICY_VERSION,
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return MemoryScopeGrant(**values)  # type: ignore[arg-type]


def _admit(
    record: MemoryRecord,
    *,
    principal: Principal = PRINCIPAL,
    current_policy_version: int = POLICY_VERSION,
    now: datetime = NOW,
    authority: RetentionAuthority | None = None,
    max_retention_days: int = MAX_RETENTION_DAYS,
) -> MemoryDecision:
    """Admit with a permissive authority unless a test binds its own (or none)."""
    bound = AllowRetention() if authority is None else authority
    return admit_memory_write(
        record,
        principal=principal,
        current_policy_version=current_policy_version,
        now=now,
        authority=bound,
        max_retention_days=max_retention_days,
    )


def _admit_query(
    query: MemoryQuery,
    *,
    principal: Principal = PRINCIPAL,
    current_policy_version: int = POLICY_VERSION,
    now: datetime = NOW,
    scope_grant: MemoryScopeGrant | None = None,
    authority: ScopeAuthority | None = None,
) -> MemoryDecision:
    """Admit with a permissive scope authority unless a test binds its own (or none)."""
    bound = AllowScope() if authority is None else authority
    return admit_memory_query(
        query,
        principal=principal,
        current_policy_version=current_policy_version,
        now=now,
        scope_grant=scope_grant,
        authority=bound,
    )


def _reasons(decision: MemoryDecision) -> tuple[str, ...]:
    return tuple(reason.value for reason in decision.reasons)


def test_explicit_consent_bounded_record_is_admitted() -> None:
    record = _record()
    authority = AllowRetention()
    decision = admit_memory_write(
        record,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=authority,
    )
    assert decision.allowed is True
    assert decision.reasons == ()
    assert authority.seen == [record]


def test_caller_declared_consent_alone_cannot_authorize_retention() -> None:
    record = _record()
    assert record.retention_policy.consent is RetentionConsent.EXPLICIT_OPT_IN

    decision = admit_memory_write(
        record,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=None,
    )
    assert decision.allowed is False
    assert MemoryDenialReason.CONSENT_UNAUTHORIZED in decision.reasons


def test_host_authority_must_approve_the_exact_record() -> None:
    record = _record()
    denying = AllowRetention(allow=False)
    decision = admit_memory_write(
        record,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=denying,
    )
    assert decision.allowed is False
    assert MemoryDenialReason.CONSENT_UNAUTHORIZED in decision.reasons
    assert denying.seen == [record]

    # An authority consulted earlier for another record is re-consulted for this one.
    approved_elsewhere = AllowRetention()
    approved_elsewhere.authorize_retention(_record(memory_id=uuid4()))
    decision = admit_memory_write(
        record,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=approved_elsewhere,
    )
    assert decision.allowed is True
    assert approved_elsewhere.seen[-1] is record


def test_missing_consent_is_denied_even_with_host_authority() -> None:
    default_policy = _record(
        retention_policy=RetentionPolicy(policy_ref=POLICY_REF, policy_version=POLICY_VERSION)
    )
    decision = _admit(default_policy)
    assert decision.allowed is False
    assert MemoryDenialReason.CONSENT_REQUIRED in decision.reasons

    withheld = _record(retention_policy=_retention(consent=RetentionConsent.NOT_GRANTED))
    denied = _admit(withheld)
    assert MemoryDenialReason.CONSENT_REQUIRED in denied.reasons


def test_retention_policy_must_match_trusted_principal_policy() -> None:
    wrong_ref = _record(retention_policy=_retention(policy_ref="memory.other"))
    ref_decision = _admit(wrong_ref)
    assert MemoryDenialReason.POLICY_REF_MISMATCH in ref_decision.reasons

    wrong_version = _record(retention_policy=_retention(policy_version=2))
    version_decision = _admit(wrong_version, current_policy_version=2)
    assert MemoryDenialReason.POLICY_VERSION_MISMATCH in version_decision.reasons


def test_working_memory_is_never_retained_even_with_consent() -> None:
    working = _record(kind=MemoryKind.WORKING)
    decision = _admit(working)
    assert decision.allowed is False
    assert MemoryDenialReason.WORKING_MEMORY_NOT_RETAINABLE in decision.reasons


def test_expired_and_unbounded_expiry_are_denied() -> None:
    expired = _record(expiry=NOW - timedelta(seconds=1))
    decision = _admit(expired)
    assert MemoryDenialReason.EXPIRED in decision.reasons

    missing = _record(expiry=None)
    no_expiry = _admit(missing)
    assert MemoryDenialReason.EXPIRY_REQUIRED in no_expiry.reasons

    too_long = _record(expiry=NOW + timedelta(days=MAX_RETENTION_DAYS + 1))
    bounded = _admit(too_long)
    assert MemoryDenialReason.RETENTION_EXCEEDS_BOUND in bounded.reasons

    source_expired = _record(provenance=_lineage(expires_at=NOW - timedelta(minutes=1)))
    stale_source = _admit(source_expired)
    assert MemoryDenialReason.EXPIRED in stale_source.reasons


def test_retention_cannot_extend_source_expiry() -> None:
    record = _record(
        expiry=NOW + timedelta(days=30),
        provenance=_lineage(expires_at=NOW + timedelta(days=10)),
    )
    decision = _admit(record)
    assert decision.allowed is False
    assert MemoryDenialReason.EXPIRY_EXCEEDS_SOURCE in decision.reasons

    inside_source = _record(
        expiry=NOW + timedelta(days=5),
        provenance=_lineage(expires_at=NOW + timedelta(days=10)),
    )
    assert _admit(inside_source).allowed is True


def test_future_record_timestamps_are_denied() -> None:
    future_created = _record(
        created_at=NOW + timedelta(minutes=1), updated_at=NOW + timedelta(minutes=1)
    )
    decision = _admit(future_created)
    assert decision.allowed is False
    assert MemoryDenialReason.FUTURE_TIMESTAMP in decision.reasons

    future_updated = _record(
        created_at=NOW - timedelta(hours=1), updated_at=NOW + timedelta(minutes=1)
    )
    denied = _admit(future_updated)
    assert MemoryDenialReason.FUTURE_TIMESTAMP in denied.reasons


def test_foreign_owner_and_tenant_are_denied() -> None:
    authority = AllowRetention()
    foreign_owner = _record(owner_id=OTHER_OWNER)
    owner_decision = _admit(foreign_owner, authority=authority)
    assert MemoryDenialReason.OWNER_MISMATCH in owner_decision.reasons

    foreign_tenant = _record(tenant_id=OTHER_TENANT)
    tenant_decision = _admit(foreign_tenant, authority=authority)
    assert authority.seen == []
    assert MemoryDenialReason.TENANT_MISMATCH in tenant_decision.reasons

    mismatched_provenance = _record(provenance=_lineage(owner_id=OTHER_OWNER))
    provenance_decision = _admit(mismatched_provenance)
    assert MemoryDenialReason.PROVENANCE_OWNER_MISMATCH in provenance_decision.reasons


def test_provenance_classification_cannot_be_downgraded() -> None:
    relabelled_credential = _record(
        sensitivity=Classification.USER_PRIVATE,
        provenance=_lineage(classification=Classification.CREDENTIAL),
    )
    decision = _admit(relabelled_credential)
    assert decision.allowed is False
    assert MemoryDenialReason.CLASSIFICATION_DOWNGRADED in decision.reasons

    downgraded_sensitive = _record(
        sensitivity=Classification.PUBLIC,
        provenance=_lineage(classification=Classification.SENSITIVE),
    )
    denied = _admit(downgraded_sensitive)
    assert MemoryDenialReason.CLASSIFICATION_DOWNGRADED in denied.reasons

    upgraded = _record(
        sensitivity=Classification.SENSITIVE,
        provenance=_lineage(classification=Classification.USER_PRIVATE),
    )
    assert _admit(upgraded).allowed is True


def test_credentials_unknown_provenance_and_policy_mismatch_are_denied() -> None:
    credential = _record(sensitivity=Classification.CREDENTIAL)
    assert MemoryDenialReason.CREDENTIAL_SENSITIVITY in _admit(credential).reasons

    unknown = _record(provenance=_lineage(source_kind=SourceKind.UNKNOWN))
    assert MemoryDenialReason.UNKNOWN_PROVENANCE in _admit(unknown).reasons

    stale_policy = _admit(_record(), current_policy_version=2)
    assert MemoryDenialReason.POLICY_VERSION_MISMATCH in stale_policy.reasons


def test_naive_clock_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        admit_memory_write(
            _record(),
            principal=PRINCIPAL,
            current_policy_version=POLICY_VERSION,
            now=datetime(2026, 12, 7, 12, 0),
            authority=AllowRetention(),
        )


def test_record_digest_is_deterministic_and_immutable() -> None:
    record = _record()
    assert record.digest == memory_record_digest(record)
    assert len(record.digest) == 64
    assert record.digest == record.digest

    with pytest.raises(ValidationError):
        record.confidence = 0.1  # type: ignore[misc]

    edited = _record(memory_id=record.memory_id, content_ref=_content_ref(version=2))
    assert edited.digest != record.digest


def test_provenance_and_reference_limits_are_enforced() -> None:
    with pytest.raises(ValidationError):
        _record(source_refs=())
    with pytest.raises(ValidationError):
        _record(source_refs=tuple(f"ref-{index}" for index in range(MAX_SOURCE_REFS + 1)))
    with pytest.raises(ValidationError):
        _record(source_refs=("run-1", "run-1"))
    with pytest.raises(ValidationError):
        _record(source_refs=("../escape",))
    with pytest.raises(ValidationError):
        _record(content_ref=_content_ref(media_type="not-a-media-type"))
    with pytest.raises(ValidationError):
        _record(confidence=1.5)
    with pytest.raises(ValidationError):
        _record(embedding_ref="embedding-1")
    with pytest.raises(ValidationError):
        _record(updated_at=NOW - timedelta(days=1), created_at=NOW)


def test_keyword_query_defaults_are_bounded() -> None:
    query = _query()
    assert query.search_strategy is SearchStrategy.KEYWORD
    decision = admit_memory_query(
        query, principal=PRINCIPAL, current_policy_version=POLICY_VERSION, now=NOW
    )
    assert decision.allowed is True

    with pytest.raises(ValidationError):
        _query(query="x" * 513)
    with pytest.raises(ValidationError):
        _query(max_results=MAX_RESULTS + 1)
    with pytest.raises(ValidationError):
        _query(token_budget=MAX_TOKEN_BUDGET + 1)
    with pytest.raises(ValidationError):
        _query(allowed_kinds=())
    with pytest.raises(ValidationError):
        _query(allowed_kinds=(MemoryKind.SEMANTIC, MemoryKind.SEMANTIC))
    with pytest.raises(ValidationError):
        _query(scope_refs=tuple(f"scope-{index}" for index in range(9)))


def test_broader_scope_requires_grant_and_host_authority() -> None:
    scoped = _query(scope_refs=("team-a",))

    without_grant = _admit_query(scoped)
    assert MemoryDenialReason.UNAUTHORIZED_SCOPE in without_grant.reasons

    without_authority = admit_memory_query(
        scoped,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        scope_grant=_grant(),
        authority=None,
    )
    assert without_authority.allowed is False
    assert MemoryDenialReason.SCOPE_UNAUTHORIZED in without_authority.reasons

    grant = _grant()
    denying = AllowScope(allow=False)
    denied = admit_memory_query(
        scoped,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        scope_grant=grant,
        authority=denying,
    )
    assert MemoryDenialReason.SCOPE_UNAUTHORIZED in denied.reasons
    assert denying.seen == [(scoped, grant)]

    allowed = admit_memory_query(
        scoped,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        scope_grant=grant,
        authority=AllowScope(),
    )
    assert allowed.allowed is True

    subset_violation = _admit_query(_query(scope_refs=("team-z",)), scope_grant=_grant())
    assert MemoryDenialReason.UNAUTHORIZED_SCOPE in subset_violation.reasons


def test_expired_foreign_and_mismatched_scope_grants_are_denied() -> None:
    scoped = _query(scope_refs=("team-a",))

    expired = _admit_query(scoped, scope_grant=_grant(expires_at=NOW - timedelta(seconds=1)))
    assert MemoryDenialReason.SCOPE_GRANT_EXPIRED in expired.reasons

    foreign = _admit_query(scoped, scope_grant=_grant(owner_id=OTHER_OWNER))
    assert MemoryDenialReason.FOREIGN_SCOPE in foreign.reasons

    foreign_tenant = _admit_query(scoped, scope_grant=_grant(tenant_id=OTHER_TENANT))
    assert MemoryDenialReason.FOREIGN_SCOPE in foreign_tenant.reasons

    wrong_ref = _admit_query(scoped, scope_grant=_grant(policy_ref="memory.other"))
    assert MemoryDenialReason.POLICY_REF_MISMATCH in wrong_ref.reasons

    policy = _admit_query(scoped, scope_grant=_grant(), current_policy_version=2)
    assert MemoryDenialReason.POLICY_VERSION_MISMATCH in policy.reasons


def test_embedding_strategies_are_denied_without_an_authorized_route() -> None:
    for strategy in (SearchStrategy.EMBEDDING, SearchStrategy.HYBRID):
        decision = _admit_query(_query(search_strategy=strategy))
        assert decision.allowed is False
        assert MemoryDenialReason.UNAUTHORIZED_SEARCH_STRATEGY in decision.reasons


def test_query_time_filter_is_bounded_and_ordered() -> None:
    with pytest.raises(ValidationError):
        MemoryTimeFilter()
    with pytest.raises(ValidationError):
        MemoryTimeFilter(start=NOW, end=NOW - timedelta(minutes=1))
    with pytest.raises(ValidationError):
        MemoryTimeFilter(start=datetime(2026, 12, 7, 12, 0))
    assert MemoryTimeFilter(start=NOW).start == NOW


def test_hit_contract_is_bounded() -> None:
    hit = MemoryHit(
        record_id=uuid4(),
        score=0.5,
        score_type=ScoreType.LEXICAL,
        source_refs=("run-1",),
        snippet="bounded snippet",
        confidence=0.75,
    )
    assert hit.score_type is ScoreType.LEXICAL

    with pytest.raises(ValidationError):
        MemoryHit(
            record_id=uuid4(),
            score=1.5,
            score_type=ScoreType.LEXICAL,
            source_refs=("run-1",),
            snippet="bounded snippet",
            confidence=0.5,
        )
    with pytest.raises(ValidationError):
        MemoryHit(
            record_id=uuid4(),
            score=0.5,
            score_type=ScoreType.LEXICAL,
            source_refs=("run-1",),
            snippet="x" * (MAX_SNIPPET_CHARS + 1),
            confidence=0.5,
        )


def test_decisions_cannot_be_constructed_inconsistently() -> None:
    with pytest.raises(ValidationError):
        MemoryDecision(allowed=False)
    with pytest.raises(ValidationError):
        MemoryDecision(allowed=True, reasons=(MemoryDenialReason.CONSENT_REQUIRED,))


def test_denial_reasons_never_echo_content() -> None:
    record = _record(source_refs=("run-1",), expiry=NOW - timedelta(seconds=1))
    decision = _admit(record)
    for reason in _reasons(decision):
        assert "run-1" not in reason
        assert "content-a" not in reason
