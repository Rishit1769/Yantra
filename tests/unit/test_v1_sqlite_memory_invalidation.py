"""Exact host-authorized SQLite retained-memory invalidation (§14.3-§14.5).

These tests drive the private durable invalidation surface through the real
single-writer SQLite adapter:

* the host binds a current deletion authority once; the caller cannot supply or
  widen it, and no invalidation runs without the seam;
* the authority is sampled only after ``BEGIN IMMEDIATE`` is held and receives
  the bound principal scope, the committed record digest, the reason and the
  evidence;
* a foreign owner/tenant, an unknown id or a withheld authorization changes
  nothing;
* the tombstone, cleared embedding references, removed keyword/content rows and
  one scope-epoch increment commit atomically, and candidate selection can no
  longer observe the record;
* an exact replay is idempotent, a changed declaration conflicts, concurrent
  duplicates apply once, a mid-transaction failure rolls back everything and a
  tombstoned id can never be written again;
* a missing seam fails closed while the write surface keeps working.

Every fixture is a temporary local database under ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

import yantra.storage.sqlite_memory as sqlite_memory
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.contracts import (
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_memory import (
    MemoryInvalidationAuthority,
    MemoryInvalidationConflict,
    MemoryInvalidationDenied,
    MemoryInvalidationEvidence,
    MemoryInvalidationInvalidRequest,
    MemoryInvalidationUnavailableError,
    MemoryPayloadAuthorization,
    MemoryQueryAuthority,
    MemoryWriteAuthority,
    MemoryWriteConflict,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
POLICY_REF = "memory.default"
POLICY_VERSION = 1
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
INSTANCE = UUID("323e4567-e89b-12d3-a456-426614174002")
REASON = "user-deletion"
EVIDENCE = hashlib.sha256(b"deletion-request-1").hexdigest()


class FixedClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class AllowRetention:
    def authorize_retention(self, record: MemoryRecord) -> bool:
        return True


class FixedWriteAuthority:
    def sample(self) -> MemoryWriteAuthority:
        return MemoryWriteAuthority(
            current_policy_version=POLICY_VERSION,
            retention_authority=AllowRetention(),
        )


class AllowPayload:
    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        return True


class AllowScope:
    def authorize_scope(self, query: MemoryQuery, grant: object) -> bool:
        return True


class FixedQueryAuthority:
    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=POLICY_VERSION,
            scope_authority=None,
        )


class Deleter:
    """Host-bound current deletion authority recording every exact evidence."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryInvalidationEvidence] = []

    def sample(self) -> MemoryInvalidationAuthority:
        return self

    def authorize_deletion(self, evidence: MemoryInvalidationEvidence) -> bool:
        self.seen.append(evidence)
        return self.allow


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
    text_size: int = 128,
    embedding: bool = True,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id or uuid4(),
        owner_id=owner,
        tenant_id=tenant,
        kind=MemoryKind.EPISODIC,
        content_ref=PayloadRef(
            ref="content-a",
            size=text_size,
            media_type="text/plain",
            lineage_id="lineage-a",
            version=1,
        ),
        source_refs=("run-1",),
        created_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(hours=1),
        expiry=NOW + timedelta(days=30),
        sensitivity=Classification.USER_PRIVATE,
        confidence=0.75,
        retention_policy=RetentionPolicy(
            consent=RetentionConsent.EXPLICIT_OPT_IN,
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
        ),
        provenance=lineage(owner_id=owner),
        embedding_ref="embedding-1" if embedding else None,
        embedding_model="model-1" if embedding else None,
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    deletion: Any = None,
    query_authority: Any = None,
    clock: Any = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=clock if clock is not None else FixedClock(),
        memory_authority=FixedWriteAuthority(),
        memory_payload_authority=AllowPayload(),
        memory_query_authority=query_authority,
        memory_deletion_authority=deletion,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _count(path: Path, table: str) -> int:
    return int(_rows(path, f"SELECT COUNT(*) FROM {table}")[0][0])  # noqa: S608 - fixed names


def _epoch(path: Path) -> int | None:
    rows = _rows(
        path,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    )
    return None if not rows else int(rows[0][0])


def _state(path: Path, memory_id: UUID, owner: UUID = OWNER) -> str:
    rows = _rows(
        path,
        "SELECT state FROM memory_record WHERE owner_id = ? AND memory_id = ?",
        (str(owner), str(memory_id)),
    )
    return "" if not rows else str(rows[0][0])


def _write_locked(path: Path) -> bool:
    """Probe from another connection whether a write transaction is held."""
    probe = sqlite3.connect(path, timeout=0)
    try:
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return True
        probe.execute("ROLLBACK")
        return False
    finally:
        probe.close()


# ---------------------------------------------------------------------------
# Atomic revocation
# ---------------------------------------------------------------------------


async def test_invalidation_tombstones_and_hides_candidates(tmp_path: Path) -> None:
    path = tmp_path / "invalidate.db"
    identity = uuid4()
    async with _opened(path, deletion=Deleter(), query_authority=FixedQueryAuthority()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        visible = await storage.memory_candidates.select(
            MemoryQuery(query="release", allowed_kinds=(MemoryKind.EPISODIC,))
        )
        assert [item.memory_id for item in visible.candidates] == [identity]

        receipt = await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        assert receipt.created is True
        assert receipt.memory_id == identity
        assert receipt.epoch == 1
        assert receipt.tombstoned_at == NOW
        assert receipt.reason == REASON
        assert receipt.evidence_digest == EVIDENCE

        after = await storage.memory_candidates.select(
            MemoryQuery(query="release", allowed_kinds=(MemoryKind.EPISODIC,))
        )
        assert after.candidates == ()

    # The record row is a tombstoned skeleton with no derived references.
    assert _state(path, identity) == "tombstoned"
    row = _rows(
        path,
        "SELECT tombstoned_at, tombstone_reason, embedding_ref, embedding_model "
        "FROM memory_record WHERE owner_id = ? AND memory_id = ?",
        (str(OWNER), str(identity)),
    )[0]
    assert str(row[0]) == NOW.isoformat()
    assert str(row[1]) == REASON
    assert row[2] is None and row[3] is None

    assert _count(path, "memory_content") == 0
    assert _count(path, "memory_keyword") == 0
    assert _count(path, "memory_tombstone") == 1
    evidence = _rows(path, "SELECT reason, evidence_digest, source_epoch FROM memory_tombstone")[0]
    assert tuple(str(item) for item in evidence) == (REASON, EVIDENCE, "1")
    assert _epoch(path) == 1


# ---------------------------------------------------------------------------
# Current consent and scope
# ---------------------------------------------------------------------------


async def test_current_consent_is_required_and_sampled_under_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "consent.db"
    identity = uuid4()
    ordered: list[tuple[str, bool]] = []

    class ProbeClock(FixedClock):
        def now(self) -> datetime:
            ordered.append(("clock", _write_locked(path)))
            return NOW

    class ProbeDeleter(Deleter):
        def sample(self) -> MemoryInvalidationAuthority:
            ordered.append(("sample", _write_locked(path)))
            return self

        def authorize_deletion(self, evidence: MemoryInvalidationEvidence) -> bool:
            ordered.append(("delete", _write_locked(path)))
            return super().authorize_deletion(evidence)

    async with _opened(path, deletion=ProbeDeleter(allow=False), clock=ProbeClock()) as storage:
        # Writes use the same trusted clock; only probe after the record exists.
        await storage.memory.write(record(memory_id=identity), "release checklist")
        ordered.clear()
        with pytest.raises(MemoryInvalidationDenied):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        # Nothing changed and the authority saw the exact committed record.
        assert _state(path, identity) == "active"
        assert _count(path, "memory_tombstone") == 0
        assert _epoch(path) is None
        assert _count(path, "memory_keyword") > 0
        assert [name for name, _ in ordered] == ["clock", "sample", "delete"]
        assert all(held for _, held in ordered)


async def test_foreign_owner_and_tenant_are_denied(tmp_path: Path) -> None:
    path = tmp_path / "foreign.db"
    identity = uuid4()
    theirs = principal(owner=OTHER_OWNER, tenant=OTHER_TENANT)
    deleter = Deleter()

    async with _opened(path, deletion=deleter, query_authority=FixedQueryAuthority()) as storage:
        await storage.bind_principal(theirs).memory.write(
            record(memory_id=identity, owner=OTHER_OWNER, tenant=OTHER_TENANT),
            "release checklist",
        )
        with pytest.raises(MemoryInvalidationDenied):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        assert deleter.seen == []
        assert _state(path, identity, OTHER_OWNER) == "active"
        assert _count(path, "memory_tombstone") == 0
        assert _epoch(path) is None

        # The owning principal still sees the untouched candidate.
        selection = await storage.bind_principal(theirs).memory_candidates.select(
            MemoryQuery(query="release", allowed_kinds=(MemoryKind.EPISODIC,))
        )
        assert [item.memory_id for item in selection.candidates] == [identity]


async def test_missing_deletion_authority_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "no-deleter.db"
    identity = uuid4()
    async with _opened(path) as storage:
        assert storage.memory.enabled is True
        assert storage.memory.invalidation_enabled is False
        await storage.memory.write(record(memory_id=identity), "release checklist")
        with pytest.raises(MemoryInvalidationUnavailableError):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
    assert _state(path, identity) == "active"
    assert _count(path, "memory_content") == 1
    assert _count(path, "memory_tombstone") == 0


async def test_declaration_is_validated_before_sql(tmp_path: Path) -> None:
    path = tmp_path / "declare.db"
    identity = uuid4()
    deleter = Deleter()
    async with _opened(path, deletion=deleter) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        with pytest.raises(MemoryInvalidationInvalidRequest):
            await storage.memory.invalidate(identity, reason="", evidence_digest=EVIDENCE)
        with pytest.raises(MemoryInvalidationInvalidRequest):
            await storage.memory.invalidate(
                identity, reason="User Deletion", evidence_digest=EVIDENCE
            )
        with pytest.raises(MemoryInvalidationInvalidRequest):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest="not-hex")
        with pytest.raises(MemoryInvalidationInvalidRequest):
            await storage.memory.invalidate(
                cast(Any, "not-a-uuid"), reason=REASON, evidence_digest=EVIDENCE
            )
        assert deleter.seen == []
        assert _state(path, identity) == "active"


async def test_authority_error_fails_closed_and_mutates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "explode.db"
    identity = uuid4()

    class ExplodingDeleter(Deleter):
        def authorize_deletion(self, evidence: MemoryInvalidationEvidence) -> bool:
            raise RuntimeError("deletion authority unavailable")

    async with _opened(path, deletion=ExplodingDeleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        with pytest.raises(MemoryInvalidationUnavailableError):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
    assert _state(path, identity) == "active"
    assert _count(path, "memory_content") == 1
    assert _count(path, "memory_tombstone") == 0
    assert _epoch(path) is None


# ---------------------------------------------------------------------------
# Retry, concurrency and rollback
# ---------------------------------------------------------------------------


async def test_exact_retry_is_idempotent_and_changed_declaration_conflicts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "retry.db"
    identity = uuid4()
    deleter = Deleter()
    async with _opened(path, deletion=deleter) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        first = await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        assert first.created is True
        assert first.epoch == 1

        second = await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        assert second.created is False
        assert second.epoch == 1
        assert second.tombstoned_at == first.tombstoned_at
        assert _count(path, "memory_tombstone") == 1
        assert _epoch(path) == 1
        # Current consent is re-consulted for the replay of the exact record.
        assert len(deleter.seen) == 2

        with pytest.raises(MemoryInvalidationConflict):
            await storage.memory.invalidate(
                identity, reason="policy-revocation", evidence_digest=EVIDENCE
            )
        with pytest.raises(MemoryInvalidationConflict):
            await storage.memory.invalidate(
                identity,
                reason=REASON,
                evidence_digest=hashlib.sha256(b"other").hexdigest(),
            )
        assert _count(path, "memory_tombstone") == 1
        assert _epoch(path) == 1


async def test_concurrent_duplicate_invalidations_apply_once(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.db"
    identity = uuid4()
    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        first, second = await asyncio.gather(
            storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE),
            storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE),
        )
        assert sorted([first.created, second.created]) == [False, True]
        assert first.epoch == second.epoch == 1
        assert _count(path, "memory_tombstone") == 1
        assert _epoch(path) == 1


async def test_mid_transaction_failure_rolls_back_every_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollback.db"
    identity = uuid4()

    def _fail(*_args: object, **_kwargs: object) -> int:
        raise RuntimeError("simulated invalidation failure")

    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        monkeypatch.setattr(
            sqlite_memory.SQLiteMemoryStore, "_authorize_deletion", staticmethod(_fail)
        )
        with pytest.raises(RuntimeError, match="simulated invalidation failure"):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)

    assert _state(path, identity) == "active"
    assert _count(path, "memory_content") == 1
    assert _count(path, "memory_keyword") > 0
    assert _count(path, "memory_tombstone") == 0
    assert _epoch(path) is None


async def test_tombstoned_id_cannot_be_written_again(tmp_path: Path) -> None:
    path = tmp_path / "revive.db"
    identity = uuid4()
    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        with pytest.raises(MemoryWriteConflict):
            await storage.memory.write(record(memory_id=identity), "release checklist")
    assert _state(path, identity) == "tombstoned"
    assert _count(path, "memory_record") == 1
    assert _count(path, "memory_content") == 0
    assert _count(path, "memory_tombstone") == 1


async def test_purged_record_cannot_disclose_a_replay_receipt(tmp_path: Path) -> None:
    path = tmp_path / "purged.db"
    identity = uuid4()
    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DELETE FROM memory_record WHERE memory_id = ?", (str(identity),))
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(MemoryInvalidationDenied):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
    assert _count(path, "memory_tombstone") == 1
    assert _epoch(path) == 1


async def test_epoch_exhaustion_rolls_back_invalidation(tmp_path: Path) -> None:
    path = tmp_path / "exhausted.db"
    identity = uuid4()
    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=identity), "release checklist")
        connection = sqlite3.connect(path)
        try:
            connection.execute(
                "INSERT INTO memory_epoch (owner_id, tenant_id, epoch, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (str(OWNER), str(TENANT), 2**63 - 1, NOW.isoformat()),
            )
            connection.commit()
        finally:
            connection.close()
        with pytest.raises(MemoryInvalidationConflict, match="epoch cannot advance"):
            await storage.memory.invalidate(identity, reason=REASON, evidence_digest=EVIDENCE)
    assert _state(path, identity) == "active"
    assert _count(path, "memory_tombstone") == 0
    assert _count(path, "memory_content") == 1
