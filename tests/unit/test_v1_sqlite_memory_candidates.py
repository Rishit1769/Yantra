"""Private SQLite retained-memory keyword candidate selection (§14.2-§14.5).

These tests drive the private candidate reader through the real single-writer
SQLite adapter and its bounded reader pool:

* candidates are only ever selected inside the authenticated owner/tenant
  scope, from the portable keyword index, not from ``memory_content``;
* expired, invalidated, tombstoned and superseded-policy evidence is never a
  candidate, even for an unscoped query;
* query terms and the pre-ranking index sample are capped, the result cap is
  separate, ranking is deterministic and the plain ``memory_keyword_lookup``
  index is used;
* kinds, time filter and the already-admitted ``scope_refs`` narrow the set;
* the host-trusted clock and live query authority are bound once at ``open``;
  a caller cannot supply either, and a missing seam fails closed;
* only minimal metadata is returned — never snippet text.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

import yantra.storage.sqlite_memory as sqlite_memory
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.contracts import (
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    MemoryTimeFilter,
    RetentionConsent,
    RetentionPolicy,
    SearchStrategy,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_memory import (
    MemoryPayloadAuthorization,
    MemoryQueryAuthority,
    MemoryReadUnavailableError,
    MemoryWriteAuthority,
)
from yantra.storage.sqlite_memory_schema import MIGRATION_5_STATEMENTS, MIGRATION_6_STATEMENTS

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
POLICY_REF = "memory.default"
POLICY_VERSION = 1
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
INSTANCE = UUID("323e4567-e89b-12d3-a456-426614174002")


class FixedClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class AllowRetention:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow

    def authorize_retention(self, record: MemoryRecord) -> bool:
        return self.allow


class FixedAuthority:
    def __init__(self, *, allow: bool = True, policy_version: int = POLICY_VERSION) -> None:
        self.policy_version = policy_version
        self.retention = AllowRetention(allow)

    def sample(self) -> MemoryWriteAuthority:
        return MemoryWriteAuthority(
            current_policy_version=self.policy_version,
            retention_authority=self.retention,
        )


class AllowPayload:
    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        return True


class AllowScope:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[tuple[MemoryQuery, MemoryScopeGrant]] = []

    def authorize_scope(self, query: MemoryQuery, grant: MemoryScopeGrant) -> bool:
        self.seen.append((query, grant))
        return self.allow


class FixedQueryAuthority:
    def __init__(
        self,
        *,
        allow: bool = True,
        policy_version: int = POLICY_VERSION,
        scope_authority: AllowScope | None = None,
    ) -> None:
        self.policy_version = policy_version
        self.scope = scope_authority or AllowScope(allow)

    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=self.policy_version,
            scope_authority=self.scope,
        )


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=INSTANCE,
        channel="local",
        policy_ref=POLICY_REF,
        trust_level=TrustLevel.STANDARD,
    )


def lineage(**overrides: object) -> Lineage:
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
    return Lineage.model_validate(values)


def record(
    *,
    memory_id: UUID | None = None,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    kind: MemoryKind = MemoryKind.EPISODIC,
    expiry: datetime | None = None,
    updated_at: datetime | None = None,
    source_refs: tuple[str, ...] = ("run-1",),
    confidence: float = 0.75,
) -> MemoryRecord:
    updated = updated_at if updated_at is not None else NOW - timedelta(hours=1)
    return MemoryRecord(
        memory_id=memory_id or uuid4(),
        owner_id=owner,
        tenant_id=tenant,
        kind=kind,
        content_ref=PayloadRef(
            ref="content-a",
            size=128,
            media_type="text/plain",
            lineage_id="lineage-a",
            version=1,
        ),
        source_refs=source_refs,
        created_at=updated - timedelta(days=2),
        updated_at=updated,
        expiry=expiry if expiry is not None else NOW + timedelta(days=30),
        sensitivity=Classification.USER_PRIVATE,
        confidence=confidence,
        retention_policy=RetentionPolicy(
            consent=RetentionConsent.EXPLICIT_OPT_IN,
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
        ),
        provenance=lineage(owner_id=owner),
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    clock: Any = None,
    authority: Any = None,
    payload: Any = None,
    query_authority: Any = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=clock,
        memory_authority=authority,
        memory_payload_authority=payload if payload is not None else AllowPayload(),
        memory_query_authority=query_authority,
    )
    try:
        yield storage
    finally:
        await storage.close()


async def _write(
    storage: Any,
    admitted: MemoryRecord,
    text: str,
) -> None:
    await storage.memory.write(admitted, text)


def _query(
    text: str,
    *,
    kinds: tuple[MemoryKind, ...] = (
        MemoryKind.EPISODIC,
        MemoryKind.SEMANTIC,
        MemoryKind.PROCEDURAL,
    ),
    max_results: int = 10,
    token_budget: int = 2048,
    scope_refs: tuple[str, ...] = (),
    time_filter: MemoryTimeFilter | None = None,
    strategy: SearchStrategy = SearchStrategy.KEYWORD,
) -> MemoryQuery:
    return MemoryQuery(
        query=text,
        allowed_kinds=kinds,
        max_results=max_results,
        token_budget=token_budget,
        scope_refs=scope_refs,
        time_filter=time_filter,
        search_strategy=strategy,
    )


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _count(path: Path, table: str) -> int:
    rows = _rows(path, f"SELECT COUNT(*) FROM {table}")  # noqa: S608 - fixed names
    return int(rows[0][0])


# ---------------------------------------------------------------------------
# Scoped keyword selection
# ---------------------------------------------------------------------------


async def test_candidates_are_owner_and_tenant_scoped(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    ours = record()
    theirs = record(owner=OTHER_OWNER, tenant=OTHER_TENANT)

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, ours, "release checklist")
        await _write(
            storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT)),
            theirs,
            "release checklist",
        )
        selection = await storage.memory_candidates.select(_query("release"))
        assert selection.decision.allowed is True
        assert [candidate.memory_id for candidate in selection.candidates] == [ours.memory_id]

        foreign = await storage.memory_candidates.select(_query("checklist"))
        assert all(candidate.memory_id != theirs.memory_id for candidate in foreign.candidates)


async def test_only_bounded_metadata_is_returned(tmp_path: Path) -> None:
    path = tmp_path / "metadata.db"
    admitted = record()
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, admitted, "release checklist")
        selection = await storage.memory_candidates.select(_query("release"))
        (candidate,) = selection.candidates
        assert candidate.memory_id == admitted.memory_id
        assert candidate.kind is MemoryKind.EPISODIC
        assert candidate.match_count == 1
        # The candidate carries no content and no snippet attribute at all.
        assert not hasattr(candidate, "snippet")
        assert not hasattr(candidate, "text")


# ---------------------------------------------------------------------------
# Eligibility: expiry, invalidation, tombstone, kinds, time
# ---------------------------------------------------------------------------


async def test_expired_records_are_not_candidates(tmp_path: Path) -> None:
    path = tmp_path / "expired.db"
    admitted = record(expiry=NOW + timedelta(hours=1))
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, admitted, "release checklist")

    # The query clock is host-bound; moving it past expiry excludes the row.
    async with _opened(
        path,
        clock=FixedClock(NOW + timedelta(days=2)),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        selection = await storage.memory_candidates.select(_query("release"))
        assert selection.decision.allowed is True
        assert selection.candidates == ()


async def test_tombstoned_and_invalidated_records_are_not_candidates(tmp_path: Path) -> None:
    path = tmp_path / "tombstoned.db"
    live = record()
    revoked = record()
    invalidated = record()

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, live, "release checklist")
        await _write(storage, revoked, "release checklist")
        await _write(storage, invalidated, "release checklist")

    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_record SET state = 'tombstoned', tombstoned_at = ?, "
            "tombstone_reason = 'user-deletion' WHERE owner_id = ? AND memory_id = ?",
            (NOW.isoformat(), str(OWNER), str(invalidated.memory_id)),
        )
        connection.execute(
            "DELETE FROM memory_record WHERE owner_id = ? AND memory_id = ?",
            (str(OWNER), str(revoked.memory_id)),
        )
        connection.execute(
            "INSERT INTO memory_tombstone "
            "(owner_id, tenant_id, memory_id, tombstoned_at, reason, "
            "evidence_digest, source_epoch) "
            "VALUES (?, ?, ?, ?, 'user-deletion', 'evidence', 1)",
            (str(OWNER), str(TENANT), str(revoked.memory_id), NOW.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(
        path,
        clock=FixedClock(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        selection = await storage.memory_candidates.select(_query("release"))
        assert [candidate.memory_id for candidate in selection.candidates] == [live.memory_id]


async def test_kind_time_and_scope_filters_narrow_candidates(tmp_path: Path) -> None:
    path = tmp_path / "filters.db"
    episodic = record(kind=MemoryKind.EPISODIC, source_refs=("run-a",))
    semantic = record(
        kind=MemoryKind.SEMANTIC,
        source_refs=("run-b",),
        updated_at=NOW - timedelta(days=10),
    )
    scope_authority = AllowScope()

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(scope_authority=scope_authority),
    ) as storage:
        await _write(storage, episodic, "release checklist")
        await _write(storage, semantic, "release checklist")

        kinds = await storage.memory_candidates.select(
            _query("release", kinds=(MemoryKind.SEMANTIC,))
        )
        assert [candidate.memory_id for candidate in kinds.candidates] == [semantic.memory_id]

        recent = await storage.memory_candidates.select(
            _query(
                "release",
                time_filter=MemoryTimeFilter(start=NOW - timedelta(days=2)),
            )
        )
        assert [candidate.memory_id for candidate in recent.candidates] == [episodic.memory_id]

        # A wider scope requires an explicit, host-approved grant.
        denied_scope = await storage.memory_candidates.select(
            _query("release", scope_refs=("run-b",))
        )
        assert denied_scope.decision.allowed is False
        assert denied_scope.candidates == ()

        grant = MemoryScopeGrant(
            owner_id=OWNER,
            tenant_id=TENANT,
            scope_refs=("run-b",),
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
            expires_at=NOW + timedelta(hours=1),
        )
        granted = await storage.memory_candidates.select(
            _query("release", scope_refs=("run-b",)), scope_grant=grant
        )
        assert granted.decision.allowed is True
        assert [candidate.memory_id for candidate in granted.candidates] == [semantic.memory_id]
        assert scope_authority.seen


async def test_denied_scope_authority_yields_no_candidates(tmp_path: Path) -> None:
    path = tmp_path / "scope-denied.db"
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(scope_authority=AllowScope(allow=False)),
    ) as storage:
        await _write(storage, record(source_refs=("run-a",)), "release checklist")
        grant = MemoryScopeGrant(
            owner_id=OWNER,
            tenant_id=TENANT,
            scope_refs=("run-a",),
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
            expires_at=NOW + timedelta(hours=1),
        )
        selection = await storage.memory_candidates.select(
            _query("release", scope_refs=("run-a",)), scope_grant=grant
        )
        assert selection.decision.allowed is False
        assert selection.candidates == ()


# ---------------------------------------------------------------------------
# Bounded terms, count and deterministic ordering
# ---------------------------------------------------------------------------


async def test_stale_policy_records_are_not_candidates_without_scope_refs(tmp_path: Path) -> None:
    path = tmp_path / "stale-policy.db"
    admitted = record()

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, admitted, "release checklist")
        current = await storage.memory_candidates.select(_query("release"))
        assert [candidate.memory_id for candidate in current.candidates] == [admitted.memory_id]

    # The same row is retained at policy version N, but the live sample is N+1.
    # Even an unscoped query must not surface it.
    async with _opened(
        path,
        clock=FixedClock(),
        query_authority=FixedQueryAuthority(policy_version=POLICY_VERSION + 1),
    ) as storage:
        selection = await storage.memory_candidates.select(_query("release"))
        assert selection.decision.allowed is True
        assert selection.candidates == ()


async def test_stored_policy_fingerprint_must_match_principal_and_sample(tmp_path: Path) -> None:
    path = tmp_path / "policy-mismatch.db"
    live = record()
    foreign_ref = record()
    stale_provider = record()

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, live, "release checklist")
        await _write(storage, foreign_ref, "release checklist")
        await _write(storage, stale_provider, "release checklist")

    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_record SET retention_policy_ref = 'foreign.policy' "
            "WHERE owner_id = ? AND memory_id = ?",
            (str(OWNER), str(foreign_ref.memory_id)),
        )
        connection.execute(
            "UPDATE memory_record SET provider_policy_version = ? "
            "WHERE owner_id = ? AND memory_id = ?",
            (POLICY_VERSION + 1, str(OWNER), str(stale_provider.memory_id)),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(
        path,
        clock=FixedClock(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        selection = await storage.memory_candidates.select(_query("release"))
        assert [candidate.memory_id for candidate in selection.candidates] == [live.memory_id]


async def test_candidate_count_is_bounded_and_ranked_deterministically(tmp_path: Path) -> None:
    path = tmp_path / "bounds.db"
    first = record(updated_at=NOW - timedelta(hours=1))
    second = record(updated_at=NOW - timedelta(hours=2))
    third = record(updated_at=NOW - timedelta(hours=3))

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, first, "release checklist alpha")
        await _write(storage, second, "release checklist")
        await _write(storage, third, "release only")

        bounded = await storage.memory_candidates.select(
            _query("alpha checklist release", max_results=2)
        )
        assert [candidate.memory_id for candidate in bounded.candidates] == [
            first.memory_id,
            second.memory_id,
        ]
        assert bounded.truncated is True

        again = await storage.memory_candidates.select(
            _query("alpha checklist release", max_results=2)
        )
        assert [candidate.memory_id for candidate in again.candidates] == [
            candidate.memory_id for candidate in bounded.candidates
        ]

        # Token budget below the result count shrinks the candidate set.
        budgeted = await storage.memory_candidates.select(
            _query("release", max_results=5, token_budget=1)
        )
        assert len(budgeted.candidates) == 1


async def test_pre_ranking_sample_is_bounded_and_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite_memory, "MAX_CANDIDATE_SAMPLE", 4)
    path = tmp_path / "sample.db"
    admitted = [record(memory_id=UUID(int=index + 1)) for index in range(10)]

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        for item in admitted:
            await _write(storage, item, "release checklist")

        # The result cap is far larger than the corpus, so only the working
        # sample can limit the set: the four lowest memory ids are sampled.
        selection = await storage.memory_candidates.select(_query("release", max_results=50))
        assert [candidate.memory_id for candidate in selection.candidates] == [
            item.memory_id for item in admitted[:4]
        ]
        assert selection.truncated is False  # capped by the sample, not the result limit

        again = await storage.memory_candidates.select(_query("release", max_results=50))
        assert [candidate.memory_id for candidate in again.candidates] == [
            candidate.memory_id for candidate in selection.candidates
        ]

        # A record outside the sampled prefix never ranks, even as a top result.
        ranked = await storage.memory_candidates.select(_query("release", max_results=1))
        assert [candidate.memory_id for candidate in ranked.candidates] == [admitted[0].memory_id]
        assert ranked.truncated is True


async def test_query_terms_are_bounded_and_deduplicated(tmp_path: Path) -> None:
    path = tmp_path / "terms.db"
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, record(), "release checklist")
        text = " ".join(f"{index // 26}{chr(97 + index % 26)}" for index in range(72)) + " release"
        selection = await storage.memory_candidates.select(_query(text))
        assert selection.terms_used == sqlite_memory.MAX_CANDIDATE_TERMS
        # Only the sampled bound is used; "release" sorts after the digit tokens.
        assert selection.candidates == ()


async def test_merged_term_prefixes_match_global_prefix_at_sample_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite_memory, "MAX_CANDIDATE_SAMPLE", 4)
    path = tmp_path / "edge.db"
    ids = [UUID(int=index + 1) for index in range(6)]
    texts = (
        "alpha beta",
        "alpha beta",
        "alpha beta gamma",
        "alpha",
        "alpha",
        "beta",
    )
    records = [
        record(memory_id=ids[index], updated_at=NOW - timedelta(hours=index + 1))
        for index in range(6)
    ]

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        for admitted, text in zip(records, texts, strict=True):
            await _write(storage, admitted, text)

        # Global (memory_id, token) prefix with limit 4 is exactly
        # (id0, alpha), (id0, beta), (id1, alpha), (id1, beta). The per-term
        # prefixes are bounded at 4 and merged back to that same prefix before
        # the join and ranking, so id2's three-term match never ranks.
        selection = await storage.memory_candidates.select(
            _query("alpha beta gamma", max_results=50)
        )
        assert [candidate.memory_id for candidate in selection.candidates] == [
            ids[0],
            ids[1],
        ]
        assert [candidate.match_count for candidate in selection.candidates] == [2, 2]
        assert selection.truncated is False

        capped = await storage.memory_candidates.select(_query("alpha beta gamma", max_results=1))
        assert [candidate.memory_id for candidate in capped.candidates] == [ids[0]]
        assert capped.truncated is True

        again = await storage.memory_candidates.select(_query("alpha beta gamma", max_results=50))
        assert again.candidates == selection.candidates


def _insert_large_term_fixture(connection: sqlite3.Connection, count: int) -> None:
    for statement in (*MIGRATION_5_STATEMENTS, *MIGRATION_6_STATEMENTS):
        connection.execute(statement)
    owner, tenant = str(OWNER), str(TENANT)
    occurred = "2026-12-07T12:00:00+00:00"
    expiry = "2027-01-07T12:00:00+00:00"
    connection.executemany(
        "INSERT INTO memory_record ("
        " owner_id, tenant_id, memory_id, kind, content_ref, content_version,"
        " content_size, content_media_type, content_lineage_id, source_refs,"
        " created_at, updated_at, expiry, sensitivity, confidence,"
        " retention_consent, retention_policy_ref, retention_policy_version,"
        " record_digest, embedding_ref, embedding_model, provenance_owner_id,"
        " provenance_account_id, provenance_source_kind, provenance_source_ref,"
        " provenance_source_version, provenance_classification,"
        " provider_policy_version, purposes, destinations, provenance_expires_at,"
        " provenance_content_digest, deletion_dependency_ids, state,"
        " tombstoned_at, tombstone_reason"
        ") VALUES ("
        " ?, ?, ?, 'episodic', 'content-a', 1, 128, 'text/plain', 'lineage-a',"
        " '[\"run-1\"]', ?, ?, ?, 'user-private', 0.5, 'explicit-opt-in',"
        " ?, 1, 'digest-a', NULL, NULL, ?, NULL, 'local', 'run-1', '1',"
        " 'user-private', 1, '[\"memory.retrieval\"]', '[\"model\"]', NULL, NULL,"
        " '[]', 'active', NULL, NULL)",
        [
            (
                owner,
                tenant,
                str(UUID(int=index + 1)),
                occurred,
                occurred,
                expiry,
                POLICY_REF,
                owner,
            )
            for index in range(count)
        ],
    )
    connection.executemany(
        "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
        "VALUES (?, ?, ?, 'release')",
        [(owner, tenant, str(UUID(int=index + 1))) for index in range(count)],
    )
    connection.commit()


def test_large_prefix_term_lookup_work_is_bounded_and_deterministic() -> None:
    def measure(count: int) -> tuple[list[tuple[object, ...]], int]:
        connection = sqlite3.connect(":memory:")
        try:
            _insert_large_term_fixture(connection, count)
            steps = 0

            def progress() -> int:
                nonlocal steps
                steps += 1
                return 0

            connection.set_progress_handler(progress, 1)
            try:
                rows = connection.execute(
                    sqlite_memory._TERM_PREFIX_STATEMENT,  # pyright: ignore[reportPrivateUsage]
                    (str(OWNER), str(TENANT), "release", 8),
                ).fetchall()
            finally:
                connection.set_progress_handler(None, 0)
            return rows, steps
        finally:
            connection.close()

    small_rows, small_steps = measure(20)
    large_rows, large_steps = measure(2000)
    repeated_rows, repeated_steps = measure(2000)

    # The bounded seek returns the same deterministic 8-row prefix regardless
    # of corpus size and does not scan or sort the remaining matching rows.
    assert [str(row[0]) for row in small_rows] == [str(UUID(int=index + 1)) for index in range(8)]
    assert large_rows == small_rows
    assert repeated_rows == large_rows
    assert large_steps == repeated_steps
    assert small_steps > 0
    assert large_steps <= small_steps * 2 + 64


async def test_term_selection_and_metadata_join_share_one_read_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "snapshot.db"
    admitted = record()
    real_statement = sqlite_memory._candidate_statement  # pyright: ignore[reportPrivateUsage]
    commits: list[int] = []

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, admitted, "release checklist")

        def commit_between_terms_and_join(*args: Any, **kwargs: Any) -> str:
            statement = real_statement(*args, **kwargs)
            writer = sqlite3.connect(path, isolation_level=None)
            try:
                writer.execute("PRAGMA foreign_keys = ON")
                writer.execute("BEGIN IMMEDIATE")
                writer.execute(
                    "UPDATE memory_record SET state = 'tombstoned', "
                    "tombstoned_at = ?, tombstone_reason = 'user-deletion' "
                    "WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
                    (NOW.isoformat(), str(OWNER), str(TENANT), str(admitted.memory_id)),
                )
                writer.execute(
                    "INSERT INTO memory_tombstone "
                    "(owner_id, tenant_id, memory_id, tombstoned_at, reason, "
                    "evidence_digest, source_epoch) VALUES (?, ?, ?, ?, "
                    "'user-deletion', 'evidence', 1)",
                    (str(OWNER), str(TENANT), str(admitted.memory_id), NOW.isoformat()),
                )
                writer.execute("COMMIT")
            finally:
                writer.close()
            commits.append(1)
            return statement

        monkeypatch.setattr(sqlite_memory, "_candidate_statement", commit_between_terms_and_join)
        selection = await storage.memory_candidates.select(_query("release"))
        # The writer committed between term selection and the metadata join,
        # yet the join observed the same snapshot as the term seek.
        assert commits == [1]
        assert [candidate.memory_id for candidate in selection.candidates] == [admitted.memory_id]
        assert [candidate.match_count for candidate in selection.candidates] == [1]

        monkeypatch.setattr(sqlite_memory, "_candidate_statement", real_statement)
        after = await storage.memory_candidates.select(_query("release"))
        assert after.candidates == ()


# ---------------------------------------------------------------------------
# Real index use and no content reads
# ---------------------------------------------------------------------------


async def test_query_uses_plain_keyword_index(tmp_path: Path) -> None:
    path = tmp_path / "plan.db"
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, record(), "release checklist")

    term_plan = _rows(
        path,
        "EXPLAIN QUERY PLAN " + sqlite_memory._TERM_PREFIX_STATEMENT,  # pyright: ignore[reportPrivateUsage]
        ("x", "y", "release", sqlite_memory.MAX_CANDIDATE_SAMPLE),
    )
    term_detail = " ".join(str(row[3]) for row in term_plan)
    assert "COVERING INDEX memory_keyword_term_lookup" in term_detail
    assert "TEMP B-TREE" not in term_detail
    assert "memory_content" not in term_detail
    assert "SCAN memory_keyword" not in term_detail

    statement = sqlite_memory._candidate_statement(  # pyright: ignore[reportPrivateUsage]
        kind_count=1, scope_count=0, has_start=False, has_end=False
    )
    # The merged prefix is expanded before the record join and ranking; the
    # only remaining LIMIT is the distinct result cap.
    assert statement.count("LIMIT") == 1
    plan = _rows(
        path,
        "EXPLAIN QUERY PLAN " + statement,
        (
            "[]",
            "x",
            "y",
            POLICY_REF,
            POLICY_VERSION,
            POLICY_VERSION,
            "now",
            "now",
            "episodic",
            11,
        ),
    )
    detail = " ".join(str(row[3]) for row in plan)
    assert "memory_content" not in detail
    # The bounded merged prefix drives the record lookup; the record table is
    # never scanned through an unbounded filter index.
    assert "SCAN json_each" in detail
    assert "memory_record_expiry" not in detail
    assert "SCAN memory_record" not in detail


async def test_selection_never_reads_the_content_table(tmp_path: Path) -> None:
    path = tmp_path / "no-content.db"
    admitted = record()
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, admitted, "release checklist")

    # Remove every snippet: candidate selection must not depend on the payload.
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("DELETE FROM memory_content")
        connection.commit()
    finally:
        connection.close()
    assert _count(path, "memory_content") == 0

    async with _opened(
        path,
        clock=FixedClock(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        selection = await storage.memory_candidates.select(_query("release"))
        assert [candidate.memory_id for candidate in selection.candidates] == [admitted.memory_id]


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------


async def test_missing_query_authority_or_clock_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "unavailable.db"
    async with _opened(path, clock=FixedClock(), query_authority=None) as storage:
        assert storage.memory_candidates.enabled is False
        with pytest.raises(MemoryReadUnavailableError):
            await storage.memory_candidates.select(_query("release"))

    async with _opened(path, clock=None, query_authority=FixedQueryAuthority()) as storage:
        assert storage.memory_candidates.enabled is False
        with pytest.raises(MemoryReadUnavailableError):
            await storage.memory_candidates.select(_query("release"))


async def test_non_keyword_strategy_is_denied_without_sql(tmp_path: Path) -> None:
    path = tmp_path / "strategy.db"
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=FixedQueryAuthority(),
    ) as storage:
        await _write(storage, record(), "release checklist")
        selection = await storage.memory_candidates.select(
            _query("release", strategy=SearchStrategy.EMBEDDING)
        )
        assert selection.decision.allowed is False
        assert selection.candidates == ()


async def test_scope_grant_policy_is_rechecked_against_live_authority(tmp_path: Path) -> None:
    path = tmp_path / "live.db"
    authority = FixedQueryAuthority(policy_version=POLICY_VERSION + 1)
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        query_authority=authority,
    ) as storage:
        await _write(storage, record(source_refs=("run-a",)), "release checklist")
        grant = MemoryScopeGrant(
            owner_id=OWNER,
            tenant_id=TENANT,
            scope_refs=("run-a",),
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
            expires_at=NOW + timedelta(hours=1),
        )
        selection = await storage.memory_candidates.select(
            _query("release", scope_refs=("run-a",)), scope_grant=grant
        )
        # The live policy version comes from the host sample, never the caller.
        assert selection.decision.allowed is False
        assert "policy_version_mismatch" in {reason.value for reason in selection.decision.reasons}
        assert selection.candidates == ()
