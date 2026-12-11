"""Focused tests for the explicitly ephemeral bounded in-memory keyword store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, DisclosureSurface, Lineage, PayloadRef, SourceKind
from yantra.memory import (
    MAX_SNIPPET_CHARS,
    HydrationAuthority,
    LocalMemoryStore,
    MemoryDenialReason,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryStoreError,
    MemoryTimeFilter,
    RetentionConsent,
    RetentionPolicy,
    RetrievalContext,
    SearchStrategy,
    estimate_tokens,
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

OTHER_PRINCIPAL = Principal(
    owner_id=OTHER_OWNER,
    tenant_id=OTHER_TENANT,
    instance_id=UUID("423e4567-e89b-12d3-a456-426614174003"),
    channel="local",
    policy_ref=POLICY_REF,
    trust_level=TrustLevel.STANDARD,
)

CONTEXT = RetrievalContext(
    purpose="memory.retrieval",
    destination="model",
    surface=DisclosureSurface.MODEL,
)


class AllowRetention:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryRecord] = []

    def authorize_retention(self, record: MemoryRecord) -> bool:
        self.seen.append(record)
        return self.allow


class StaleCandidatePort:
    """A port that replays candidates captured before a deletion."""

    def __init__(self, records: tuple[MemoryRecord, ...]) -> None:
        self.records = records

    def candidates(
        self,
        query: MemoryQuery,
        *,
        principal: Principal,
        now: datetime,
        limit: int,
    ) -> tuple[MemoryRecord, ...]:
        return self.records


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


def _retention(consent: RetentionConsent = RetentionConsent.EXPLICIT_OPT_IN) -> RetentionPolicy:
    return RetentionPolicy(consent=consent, policy_ref=POLICY_REF, policy_version=POLICY_VERSION)


def _record(
    *,
    memory_id: UUID | None = None,
    kind: MemoryKind = MemoryKind.EPISODIC,
    consent: RetentionConsent = RetentionConsent.EXPLICIT_OPT_IN,
    expiry: datetime | None = None,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id or uuid4(),
        owner_id=OWNER,
        tenant_id=TENANT,
        kind=kind,
        content_ref=PayloadRef(
            ref="content-a",
            size=128,
            media_type="text/plain",
            lineage_id="lineage-a",
            version=1,
        ),
        source_refs=("run-1",),
        created_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(hours=1),
        expiry=NOW + timedelta(days=30) if expiry is None else expiry,
        sensitivity=Classification.USER_PRIVATE,
        confidence=0.75,
        retention_policy=_retention(consent),
        provenance=_lineage(),
    )


def _query(**overrides: object) -> MemoryQuery:
    values: dict[str, object] = {
        "query": "release checklist",
        "allowed_kinds": (MemoryKind.EPISODIC, MemoryKind.SEMANTIC),
    }
    values.update(overrides)
    return MemoryQuery(**values)  # type: ignore[arg-type]


def _write(
    store: LocalMemoryStore,
    record: MemoryRecord,
    text: str,
    *,
    authority: AllowRetention | None = None,
    now: datetime = NOW,
):
    return store.write(
        record,
        text,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=now,
        authority=AllowRetention() if authority is None else authority,
    )


def _retrieve(
    store: LocalMemoryStore,
    query: MemoryQuery | None = None,
    *,
    now: datetime = NOW,
    hydration_authority: HydrationAuthority | None = None,
):
    return retrieve_memory(
        _query() if query is None else query,
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=now,
        context=CONTEXT,
        candidates=store,
        hydrator=store,
        hydration_authority=store if hydration_authority is None else hydration_authority,
    )


def test_denied_write_is_never_retained() -> None:
    store = LocalMemoryStore()

    not_consented = _record(consent=RetentionConsent.NOT_GRANTED)
    denied = _write(store, not_consented, "secret launch plan")

    assert denied.allowed is False
    assert MemoryDenialReason.CONSENT_REQUIRED in denied.reasons
    assert len(store) == 0
    assert store.candidates(_query(), principal=PRINCIPAL, now=NOW, limit=10) == ()

    unauthorized = _record()
    missing_authority = store.write(
        unauthorized,
        "release checklist",
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=None,
    )
    assert missing_authority.allowed is False
    assert MemoryDenialReason.CONSENT_UNAUTHORIZED in missing_authority.reasons
    assert len(store) == 0

    working = _record(kind=MemoryKind.WORKING)
    working_denied = _write(store, working, "scratch note")
    assert MemoryDenialReason.WORKING_MEMORY_NOT_RETAINABLE in working_denied.reasons
    assert len(store) == 0

    withholding = _write(store, _record(), "release checklist", authority=AllowRetention(False))
    assert withholding.allowed is False
    assert len(store) == 0


def test_owner_and_tenant_scope_isolated_on_read_and_delete() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist sign-off").allowed is True

    assert store.candidates(_query(), principal=OTHER_PRINCIPAL, now=NOW, limit=10) == ()
    hydrated = store.hydrate(record, principal=OTHER_PRINCIPAL, now=NOW, max_chars=100)
    assert hydrated.text == ""
    assert (
        store.authorize_hydration(record, _query(), CONTEXT, principal=OTHER_PRINCIPAL, now=NOW)
        is False
    )

    assert store.delete(record.memory_id, principal=OTHER_PRINCIPAL) is False
    assert len(store) == 1

    assert store.delete(record.memory_id, principal=PRINCIPAL) is True
    assert len(store) == 0
    assert store.delete(record.memory_id, principal=PRINCIPAL) is False


def test_query_lexically_matches_stored_content_only() -> None:
    store = LocalMemoryStore()
    matching = _record()
    unrelated = _record()
    assert _write(store, matching, "Release checklist: verify sign-off").allowed is True
    assert _write(store, unrelated, "Lunch menu preferences").allowed is True

    candidates = store.candidates(
        _query(query="RELEASE checklist"), principal=PRINCIPAL, now=NOW, limit=10
    )
    assert [record.memory_id for record in candidates] == [matching.memory_id]

    empty = store.candidates(_query(query="invoice"), principal=PRINCIPAL, now=NOW, limit=10)
    assert empty == ()
    punctuation = store.candidates(_query(query="!!!"), principal=PRINCIPAL, now=NOW, limit=10)
    assert punctuation == ()

    result = _retrieve(store)
    assert [hit.record_id for hit in result.hits] == [matching.memory_id]
    assert "Release checklist" in result.hits[0].snippet
    assert result.total_tokens == estimate_tokens(result.hits[0].snippet)


def test_search_applies_query_kind_window_and_strategy() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist sign-off").allowed is True

    allowed = _query()
    assert store.candidates(allowed, principal=PRINCIPAL, now=NOW, limit=10) == (record,)

    wrong_kind = MemoryQuery(
        query=allowed.query,
        allowed_kinds=(MemoryKind.SEMANTIC,),
    )
    assert store.candidates(wrong_kind, principal=PRINCIPAL, now=NOW, limit=10) == ()

    before = MemoryQuery(
        query=allowed.query,
        allowed_kinds=(MemoryKind.EPISODIC,),
        time_filter=MemoryTimeFilter(end=NOW - timedelta(hours=2)),
    )
    assert store.candidates(before, principal=PRINCIPAL, now=NOW, limit=10) == ()

    inside = MemoryQuery(
        query=allowed.query,
        allowed_kinds=(MemoryKind.EPISODIC,),
        time_filter=MemoryTimeFilter(start=NOW - timedelta(hours=2)),
    )
    assert store.candidates(inside, principal=PRINCIPAL, now=NOW, limit=10) == (record,)

    embedding = MemoryQuery(
        query=allowed.query,
        allowed_kinds=(MemoryKind.EPISODIC,),
        search_strategy=SearchStrategy.EMBEDDING,
    )
    assert store.candidates(embedding, principal=PRINCIPAL, now=NOW, limit=10) == ()


def test_hydration_authority_rechecks_purpose_and_destination() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist").allowed is True

    assert (
        store.authorize_hydration(record, _query(), CONTEXT, principal=PRINCIPAL, now=NOW) is True
    )

    wrong_purpose = RetrievalContext(
        purpose="memory.export",
        destination="model",
        surface=DisclosureSurface.MODEL,
    )
    assert (
        store.authorize_hydration(record, _query(), wrong_purpose, principal=PRINCIPAL, now=NOW)
        is False
    )

    wrong_destination = RetrievalContext(
        purpose="memory.retrieval",
        destination="external",
        surface=DisclosureSurface.MODEL,
    )
    assert (
        store.authorize_hydration(record, _query(), wrong_destination, principal=PRINCIPAL, now=NOW)
        is False
    )


def test_naive_now_is_rejected_before_any_comparison() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist").allowed is True
    naive = datetime(2026, 12, 7, 12, 0)

    with pytest.raises(ValueError):
        store.candidates(_query(), principal=PRINCIPAL, now=naive, limit=10)
    with pytest.raises(ValueError):
        store.hydrate(record, principal=PRINCIPAL, now=naive, max_chars=10)
    with pytest.raises(ValueError):
        store.authorize_hydration(record, _query(), CONTEXT, principal=PRINCIPAL, now=naive)


def test_record_and_byte_bounds_refuse_before_storage() -> None:
    store = LocalMemoryStore(max_records=1)
    first = _record()
    assert _write(store, first, "release checklist one").allowed is True
    with pytest.raises(MemoryStoreError):
        _write(store, _record(), "release checklist two")
    assert len(store) == 1

    with pytest.raises(MemoryStoreError):
        _write(store, first, "duplicate identifier")

    byte_store = LocalMemoryStore(max_bytes=10)
    with pytest.raises(MemoryStoreError):
        _write(byte_store, _record(), "x" * 11)
    assert len(byte_store) == 0
    assert byte_store.total_bytes == 0

    with pytest.raises(MemoryStoreError):
        _write(LocalMemoryStore(), _record(), "x" * (MAX_SNIPPET_CHARS + 1))
    with pytest.raises(MemoryStoreError):
        _write(LocalMemoryStore(), _record(), "")

    with pytest.raises(ValueError):
        LocalMemoryStore(max_records=0)
    with pytest.raises(ValueError):
        LocalMemoryStore(max_bytes=0)
    with pytest.raises(ValueError):
        LocalMemoryStore(max_tombstones=0)


def test_deletion_makes_stale_candidates_hydrate_to_nothing() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist sign-off").allowed is True
    stale = store.candidates(_query(), principal=PRINCIPAL, now=NOW, limit=10)
    assert stale == (record,)

    assert store.delete(record.memory_id, principal=PRINCIPAL) is True
    assert store.total_bytes == 0
    assert store.candidates(_query(), principal=PRINCIPAL, now=NOW, limit=10) == ()
    assert store.hydrate(stale[0], principal=PRINCIPAL, now=NOW, max_chars=100).text == ""
    assert (
        store.authorize_hydration(stale[0], _query(), CONTEXT, principal=PRINCIPAL, now=NOW)
        is False
    )

    replayed = retrieve_memory(
        _query(),
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        context=CONTEXT,
        candidates=StaleCandidatePort(stale),
        hydrator=store,
        hydration_authority=store,
    )
    assert replayed.hits == ()
    assert replayed.total_tokens == 0
    assert MemoryDenialReason.HYDRATION_UNAUTHORIZED in replayed.denied_reasons


def test_revoked_id_cannot_be_reused_with_replaced_content() -> None:
    store = LocalMemoryStore()
    memory_id = uuid4()
    original = _record(memory_id=memory_id)
    assert _write(store, original, "release checklist original").allowed is True
    stale = store.candidates(_query(), principal=PRINCIPAL, now=NOW, limit=10)
    assert stale == (original,)

    assert store.delete(memory_id, principal=PRINCIPAL) is True
    replacement = _record(memory_id=memory_id)
    with pytest.raises(MemoryStoreError):
        _write(store, replacement, "release checklist replacement")

    assert store.hydrate(stale[0], principal=PRINCIPAL, now=NOW, max_chars=100).text == ""


def test_expiry_removes_candidates_and_hydration() -> None:
    store = LocalMemoryStore()
    record = _record(expiry=NOW + timedelta(hours=1))
    assert _write(store, record, "release checklist now").allowed is True

    assert store.candidates(_query(), principal=PRINCIPAL, now=NOW, limit=10) == (record,)
    assert _retrieve(store).hits[0].record_id == record.memory_id

    later = NOW + timedelta(hours=2)
    assert store.candidates(_query(), principal=PRINCIPAL, now=later, limit=10) == ()
    assert store.hydrate(record, principal=PRINCIPAL, now=later, max_chars=100).text == ""
    assert (
        store.authorize_hydration(record, _query(), CONTEXT, principal=PRINCIPAL, now=later)
        is False
    )
    expired = _retrieve(store, now=later)
    assert expired.hits == ()

    rejected = store.write(
        _record(expiry=NOW - timedelta(hours=1)),
        "already expired",
        principal=PRINCIPAL,
        current_policy_version=POLICY_VERSION,
        now=NOW,
        authority=AllowRetention(),
    )
    assert rejected.allowed is False
    assert MemoryDenialReason.EXPIRED in rejected.reasons


def test_store_is_bounded_and_has_no_durable_mode() -> None:
    assert LocalMemoryStore.durable is False
    assert LocalMemoryStore().sealed is False
    store = LocalMemoryStore(max_records=1, max_tombstones=1)
    first = _record()
    assert _write(store, first, "release checklist one").allowed is True
    assert store.delete(first.memory_id, principal=PRINCIPAL) is True

    second = _record()
    assert _write(store, second, "release checklist two").allowed is True
    assert store.delete(second.memory_id, principal=PRINCIPAL) is True
    assert store.sealed is True
    with pytest.raises(MemoryStoreError):
        _write(store, _record(), "release checklist three")


def test_written_bytes_are_accounted_and_bounded() -> None:
    store = LocalMemoryStore(max_bytes=40)
    first = _record()
    text = "é" * 10
    assert _write(store, first, text).allowed is True
    assert store.total_bytes == len(text.encode("utf-8"))
    with pytest.raises(MemoryStoreError):
        _write(store, _record(), "x" * 21)
    assert store.total_bytes == len(text.encode("utf-8"))


def test_retrieval_returns_only_matching_bounded_content() -> None:
    store = LocalMemoryStore()
    record = _record()
    assert _write(store, record, "release checklist sign-off details").allowed is True
    assert _write(store, _record(), "unrelated lunch menu").allowed is True

    result = _retrieve(store, _query(token_budget=2))

    assert len(result.hits) == 1
    assert result.hits[0].record_id == record.memory_id
    assert result.total_tokens <= 2
    assert estimate_tokens(result.hits[0].snippet) <= 2
    assert len(result.hits[0].snippet) <= 8
