"""Focused tests for bounded keyword ranking and scoped memory hydration."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, DisclosureSurface, Lineage, PayloadRef, SourceKind
from yantra.memory import (
    MAX_CANDIDATES,
    MAX_SNIPPET_CHARS,
    HydratedMemory,
    HydrationAuthority,
    MemoryDenialReason,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryRetrievalError,
    MemoryScopeGrant,
    MemoryTimeFilter,
    RetentionConsent,
    RetentionPolicy,
    RetrievalContext,
    ScopeAuthority,
    estimate_tokens,
    memory_provenance_digest,
    retrieve_memory,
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

CONTEXT = RetrievalContext(
    purpose="memory.retrieval",
    destination="model",
    surface=DisclosureSurface.MODEL,
)


class CandidatePort:
    """Local fixture candidate port; records its exact bounded arguments."""

    def __init__(self, records: tuple[MemoryRecord, ...]) -> None:
        self.records = records
        self.calls: list[tuple[MemoryQuery, int]] = []

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> tuple[MemoryRecord, ...]:
        self.calls.append((query, limit))
        return self.records[:limit]


class OverLimitPort:
    """Deliberately violates the bound so retrieval can reject it."""

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> tuple[MemoryRecord, ...]:
        return (_record(memory_id=uuid4()),) * 3


class StreamingCandidatePort:
    """Unbounded iterator that counts exactly how many records were consumed."""

    def __init__(self, count: int) -> None:
        self.count = count
        self.yielded = 0

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> Iterator[MemoryRecord]:
        for _ in range(self.count):
            self.yielded += 1
            yield _record()


class HydrationPort:
    """Local fixture hydration port that counts exact hydration requests."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[tuple[MemoryRecord, int]] = []

    def hydrate(
        self,
        record: MemoryRecord,
        *,
        principal: Principal,
        now: datetime,
        max_chars: int,
    ) -> HydratedMemory:
        self.calls.append((record, max_chars))
        return HydratedMemory(text=self.text)


class AllowHydration:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryRecord] = []

    def authorize_hydration(
        self,
        record: MemoryRecord,
        query: MemoryQuery,
        context: RetrievalContext,
        *,
        principal: Principal,
        now: datetime,
    ) -> bool:
        self.seen.append(record)
        return self.allow


class AllowScope:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow

    def authorize_scope(self, query: MemoryQuery, grant: MemoryScopeGrant) -> bool:
        return self.allow


class RevokeDuringHydration:
    """Approves the pre-hydration check, denies the post-hydration recheck."""

    def __init__(self) -> None:
        self.calls = 0

    def authorize_hydration(
        self,
        record: MemoryRecord,
        query: MemoryQuery,
        context: RetrievalContext,
        *,
        principal: Principal,
        now: datetime,
    ) -> bool:
        self.calls += 1
        return self.calls == 1


class MalformedHydrationPort:
    """Returns a raw string instead of the contracted model."""

    def hydrate(
        self,
        record: MemoryRecord,
        *,
        principal: Principal,
        now: datetime,
        max_chars: int,
    ) -> HydratedMemory:
        return "not a HydratedMemory"  # type: ignore[return-value]


def _lineage(**overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "source_kind": SourceKind.LOCAL,
        "source_ref": "run-1",
        "source_version": "1",
        "classification": Classification.USER_PRIVATE,
        "provider_policy_version": POLICY_VERSION,
        "purposes": ("memory.retrieval",),
        "destinations": ("model",),
    }
    values.update(overrides)
    return Lineage(**values)  # type: ignore[arg-type]


def _content_ref() -> PayloadRef:
    return PayloadRef(
        ref="content-a",
        size=128,
        media_type="text/plain",
        lineage_id="lineage-a",
        version=1,
    )


def _retention() -> RetentionPolicy:
    return RetentionPolicy(
        consent=RetentionConsent.EXPLICIT_OPT_IN,
        policy_ref=POLICY_REF,
        policy_version=POLICY_VERSION,
    )


def _record(**overrides: object) -> MemoryRecord:
    values: dict[str, object] = {
        "memory_id": uuid4(),
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "kind": MemoryKind.EPISODIC,
        "content_ref": _content_ref(),
        "source_refs": ("run-1",),
        "created_at": NOW - timedelta(days=1),
        "updated_at": NOW - timedelta(hours=1),
        "expiry": NOW + timedelta(days=30),
        "sensitivity": Classification.USER_PRIVATE,
        "confidence": 0.75,
        "retention_policy": _retention(),
        "provenance": _lineage(),
    }
    values.update(overrides)
    return MemoryRecord(**values)  # type: ignore[arg-type]


def _query(**overrides: object) -> MemoryQuery:
    values: dict[str, object] = {
        "query": "release checklist",
        "allowed_kinds": (MemoryKind.EPISODIC, MemoryKind.SEMANTIC),
    }
    values.update(overrides)
    return MemoryQuery(**values)  # type: ignore[arg-type]


def _grant(**overrides: object) -> MemoryScopeGrant:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "tenant_id": TENANT,
        "scope_refs": ("team-a",),
        "policy_ref": POLICY_REF,
        "policy_version": POLICY_VERSION,
        "expires_at": NOW + timedelta(hours=1),
    }
    values.update(overrides)
    return MemoryScopeGrant(**values)  # type: ignore[arg-type]


def _retrieve(
    records: tuple[MemoryRecord, ...],
    *,
    query: MemoryQuery | None = None,
    text: str = "bounded memory content",
    context: RetrievalContext = CONTEXT,
    allow_hydration: bool = True,
    hydration_authority: HydrationAuthority | None = None,
    scope_grant: MemoryScopeGrant | None = None,
    scope_authority: ScopeAuthority | None = None,
    max_candidates: int = MAX_CANDIDATES,
):
    candidate_port = CandidatePort(records)
    hydration_port = HydrationPort(text)
    authority = (
        AllowHydration(allow=allow_hydration)
        if hydration_authority is None
        else hydration_authority
    )
    result = retrieve_memory(
        _query() if query is None else query,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        context=context,
        candidates=candidate_port,
        hydrator=hydration_port,
        scope_grant=scope_grant,
        scope_authority=scope_authority,
        hydration_authority=authority,
        max_candidates=max_candidates,
    )
    return result, candidate_port, hydration_port, authority


def test_ranking_is_deterministic_with_confidence_and_recency() -> None:
    recent_high = _record(confidence=0.9, updated_at=NOW - timedelta(hours=1))
    old_high = _record(
        confidence=0.9,
        created_at=NOW - timedelta(days=20),
        updated_at=NOW - timedelta(days=10),
    )
    recent_low = _record(confidence=0.5, updated_at=NOW - timedelta(hours=1))

    first, _, _, _ = _retrieve((old_high, recent_low, recent_high), text="content")
    second, _, _, _ = _retrieve((old_high, recent_low, recent_high), text="content")

    ids = [hit.record_id for hit in first.hits]
    assert ids == [recent_high.memory_id, old_high.memory_id, recent_low.memory_id]
    assert ids == [hit.record_id for hit in second.hits]
    assert all(hit.score_type.value == "composite" for hit in first.hits)
    assert all(0.0 <= hit.score <= 1.0 for hit in first.hits)


def test_cross_owner_and_tenant_candidates_are_never_hydrated() -> None:
    foreign_owner = _record(
        owner_id=OTHER_OWNER,
        provenance=_lineage(owner_id=OTHER_OWNER),
    )
    foreign_tenant = _record(tenant_id=OTHER_TENANT)
    own = _record()

    result, _, hydrator, _ = _retrieve((foreign_owner, foreign_tenant, own))

    assert [hit.record_id for hit in result.hits] == [own.memory_id]
    assert hydrator.calls[0][0] is own
    assert len(hydrator.calls) == 1
    assert MemoryDenialReason.OWNER_MISMATCH in result.denied_reasons
    assert MemoryDenialReason.TENANT_MISMATCH in result.denied_reasons
    assert result.candidates_received == 3
    assert result.candidates_denied == 2


def test_candidate_cap_is_applied_before_hydration() -> None:
    records = tuple(_record() for _ in range(6))
    result, candidates, hydrator, _ = _retrieve(
        records,
        query=_query(max_results=2),
        max_candidates=3,
    )

    assert candidates.calls[0][1] == 3
    assert len(result.hits) == 2
    assert len(hydrator.calls) == 2
    assert result.candidates_received == 3
    assert result.truncated is True


def test_candidate_port_cannot_exceed_its_bound() -> None:
    with pytest.raises(MemoryRetrievalError):
        retrieve_memory(
            _query(max_results=1),
            principal=PRINCIPAL,
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=CONTEXT,
            candidates=OverLimitPort(),
            hydrator=HydrationPort("content"),
            hydration_authority=AllowHydration(),
            max_candidates=2,
        )


def test_stale_and_revoked_records_never_yield_content() -> None:
    expired = _record(expiry=NOW - timedelta(seconds=1))
    revoked = _record()

    stale, _, stale_hydrator, _ = _retrieve((expired,))
    assert stale.hits == ()
    assert stale_hydrator.calls == []
    assert MemoryDenialReason.EXPIRED in stale.denied_reasons

    denied, _, denied_hydrator, _ = _retrieve((revoked,), allow_hydration=False)
    assert denied.hits == ()
    assert denied_hydrator.calls == []
    assert MemoryDenialReason.HYDRATION_UNAUTHORIZED in denied.denied_reasons

    absent = retrieve_memory(
        _query(),
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        context=CONTEXT,
        candidates=CandidatePort((revoked,)),
        hydrator=HydrationPort("content"),
        hydration_authority=None,
    )
    assert absent.hits == ()
    assert MemoryDenialReason.HYDRATION_UNAUTHORIZED in absent.denied_reasons


def test_unapproved_purpose_destination_and_source_are_denied() -> None:
    wrong_purpose = _record(provenance=_lineage(purposes=("memory.other",)))
    purpose_result, _, purpose_hydrator, _ = _retrieve((wrong_purpose,))
    assert purpose_result.hits == ()
    assert purpose_hydrator.calls == []
    assert MemoryDenialReason.PURPOSE_NOT_PERMITTED in purpose_result.denied_reasons

    wrong_destination = _record(provenance=_lineage(destinations=("local",)))
    destination_result, _, destination_hydrator, _ = _retrieve((wrong_destination,))
    assert destination_result.hits == ()
    assert destination_hydrator.calls == []
    assert MemoryDenialReason.DESTINATION_NOT_PERMITTED in destination_result.denied_reasons

    unknown_source = _record(provenance=_lineage(source_kind=SourceKind.UNKNOWN))
    source_result, _, source_hydrator, _ = _retrieve((unknown_source,))
    assert source_result.hits == ()
    assert source_hydrator.calls == []
    assert MemoryDenialReason.UNKNOWN_PROVENANCE in source_result.denied_reasons


def test_scope_grant_restricts_candidates_without_cross_owner_access() -> None:
    in_scope = _record(source_refs=("team-a",))
    out_of_scope = _record(source_refs=("run-1",))
    foreign_in_scope = _record(
        owner_id=OTHER_OWNER,
        source_refs=("team-a",),
        provenance=_lineage(owner_id=OTHER_OWNER),
    )
    query = _query(scope_refs=("team-a",))
    result, _, hydrator, _ = _retrieve(
        (in_scope, out_of_scope, foreign_in_scope),
        query=query,
        scope_grant=_grant(),
        scope_authority=AllowScope(),
    )

    assert [hit.record_id for hit in result.hits] == [in_scope.memory_id]
    assert [call[0] for call in hydrator.calls] == [in_scope]
    assert MemoryDenialReason.UNAUTHORIZED_SCOPE in result.denied_reasons
    assert MemoryDenialReason.OWNER_MISMATCH in result.denied_reasons


def test_snippet_and_total_token_bounds_are_deterministic() -> None:
    first = _record(confidence=0.9)
    second = _record(confidence=0.8)
    text = "x" * 1000

    result, _, hydrator, _ = _retrieve(
        (first, second),
        query=_query(token_budget=10),
        text=text,
    )

    assert len(result.hits) == 1
    assert result.total_tokens == 10
    assert result.token_budget == 10
    assert estimate_tokens(result.hits[0].snippet) == 10
    assert len(result.hits[0].snippet) == 10
    assert len(result.hits[0].snippet) <= MAX_SNIPPET_CHARS
    assert hydrator.calls[0][1] == 10
    assert result.truncated is True

    wider, _, _, _ = _retrieve(
        (first, second),
        query=_query(token_budget=20),
        text="x" * 10,
    )
    assert len(wider.hits) == 2
    assert wider.total_tokens == 20
    assert [len(hit.snippet) for hit in wider.hits] == [10, 10]
    assert wider.total_tokens <= wider.token_budget


def test_allowed_kinds_and_time_filter_are_enforced() -> None:
    semantic = _record(kind=MemoryKind.SEMANTIC)
    kinds, _, kinds_hydrator, _ = _retrieve(
        (semantic,), query=_query(allowed_kinds=(MemoryKind.EPISODIC,))
    )
    assert kinds.hits == ()
    assert kinds_hydrator.calls == []
    assert MemoryDenialReason.KIND_NOT_PERMITTED in kinds.denied_reasons

    old = _record(
        created_at=NOW - timedelta(days=10),
        updated_at=NOW - timedelta(days=5),
    )
    filtered, _, filtered_hydrator, _ = _retrieve(
        (old,),
        query=_query(time_filter=MemoryTimeFilter(start=NOW - timedelta(days=1))),
    )
    assert filtered.hits == ()
    assert filtered_hydrator.calls == []
    assert MemoryDenialReason.OUTSIDE_TIME_FILTER in filtered.denied_reasons


def test_denied_query_never_calls_any_port() -> None:
    record = _record()
    candidate_port = CandidatePort((record,))
    hydration_port = HydrationPort("content")

    result = retrieve_memory(
        _query(scope_refs=("team-a",)),
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        context=CONTEXT,
        candidates=candidate_port,
        hydrator=hydration_port,
        hydration_authority=AllowHydration(),
    )

    assert result.decision.allowed is False
    assert result.hits == ()
    assert candidate_port.calls == []
    assert hydration_port.calls == []


def test_hits_are_lower_trust_with_exact_provenance() -> None:
    record = _record()
    result, _, _, _ = _retrieve((record,), text="remembered outcome")

    hit = result.hits[0]
    assert hit.trust == "lower"
    assert hit.source_refs == record.source_refs
    assert hit.provenance_digest == memory_provenance_digest(record)
    assert hit.provenance_digest is not None
    assert len(hit.provenance_digest) == 64
    assert hit.record_id == record.memory_id

    serialized = hit.model_dump_json()
    assert "content-a" not in serialized
    assert "lineage-a" not in serialized
    assert record.content_ref.ref not in hit.snippet


def test_overlong_streaming_feed_is_bounded_before_refusal() -> None:
    streaming = StreamingCandidatePort(count=10)
    hydrator = HydrationPort("content")

    with pytest.raises(MemoryRetrievalError):
        retrieve_memory(
            _query(max_results=1),
            principal=PRINCIPAL,
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=CONTEXT,
            candidates=streaming,
            hydrator=hydrator,
            hydration_authority=AllowHydration(),
            max_candidates=3,
        )

    assert streaming.yielded == 4
    assert hydrator.calls == []


def test_revocation_during_hydration_yields_no_hit() -> None:
    record = _record()
    authority = RevokeDuringHydration()

    result, _, hydrator, _ = _retrieve((record,), hydration_authority=authority)

    assert len(hydrator.calls) == 1
    assert authority.calls == 2
    assert result.hits == ()
    assert result.total_tokens == 0
    assert MemoryDenialReason.HYDRATION_UNAUTHORIZED in result.denied_reasons


def test_malformed_hydration_output_is_refused() -> None:
    with pytest.raises(MemoryRetrievalError):
        retrieve_memory(
            _query(),
            principal=PRINCIPAL,
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=CONTEXT,
            candidates=CandidatePort((_record(),)),
            hydrator=MalformedHydrationPort(),
            hydration_authority=AllowHydration(),
        )


def test_multibyte_snippets_do_not_exceed_total_budget() -> None:
    record = _record()

    accented, _, hydrator, _ = _retrieve(
        (record,),
        query=_query(token_budget=10),
        text="é" * 40,
    )

    assert len(hydrator.calls) == 1
    assert len(accented.hits) == 1
    snippet = accented.hits[0].snippet
    assert snippet == "é" * 5
    assert len(snippet.encode("utf-8")) == 10
    assert estimate_tokens(snippet) == 10
    assert accented.total_tokens == 10
    assert accented.total_tokens <= accented.token_budget

    emoji, _, _, _ = _retrieve(
        (record,),
        query=_query(token_budget=13),
        text="🚀" * 10,
    )

    assert emoji.hits[0].snippet == "🚀" * 3
    assert len(emoji.hits[0].snippet.encode("utf-8")) == 12
    assert emoji.total_tokens == 12
    assert emoji.total_tokens <= emoji.token_budget
