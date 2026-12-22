"""Atomic host-authorized SQLite memory correction (§14.1, §14.4, §14.5).

These tests drive the durable correction surface through the real
single-writer SQLite adapter:

* one ``BEGIN IMMEDIATE`` transaction tombstones the superseded record with
  reason ``"corrected"`` (epoch increment, cleared embeddings, removed keyword
  and content rows) and writes the replacement record atomically;
* the old record is hidden from candidates and its captured stale candidate
  can no longer hydrate, while the replacement is served;
* a failure in the write half rolls back the tombstone and epoch increment,
  leaving the old record intact;
* replaying the identical correction returns the same receipt without a second
  epoch bump, while a changed declaration or replacement conflicts;
* denied deletion, write or payload authority and invalid replacement
  references change nothing;
* missing, foreign or already-invalidated old records are refused.

Every fixture is a temporary local database under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.contracts import (
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.memory.retrieval import RetrievalContext
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_memory import (
    MemoryHydrationAuthority,
    MemoryHydrationEvidence,
    MemoryInvalidationAuthority,
    MemoryInvalidationConflict,
    MemoryInvalidationDenied,
    MemoryInvalidationEvidence,
    MemoryInvalidationInvalidRequest,
    MemoryInvalidationUnavailableError,
    MemoryPayloadAuthorization,
    MemoryPayloadDenied,
    MemoryQueryAuthority,
    MemoryWriteAuthority,
    MemoryWriteConflict,
    MemoryWriteDenied,
    MemoryWriteInvalidRequest,
    MemoryWriteUnavailableError,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
POLICY_REF = "memory.default"
POLICY_VERSION = 1
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
INSTANCE = UUID("323e4567-e89b-12d3-a456-426614174002")
EVIDENCE = hashlib.sha256(b"correction-request-1").hexdigest()


class FixedClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class AllowRetention:
    def authorize_retention(self, record: MemoryRecord) -> bool:
        return True


class FixedWriteAuthority:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow

    def sample(self) -> MemoryWriteAuthority:
        return MemoryWriteAuthority(
            current_policy_version=POLICY_VERSION,
            retention_authority=AllowRetention() if self.allow else DenyRetention(),
        )


class DenyRetention:
    def authorize_retention(self, record: MemoryRecord) -> bool:
        return False


class AllowPayload:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow

    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        return self.allow


class AllowScope:
    def authorize_scope(self, query: MemoryQuery, grant: Any) -> bool:
        return True


class FixedQueryAuthority:
    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=POLICY_VERSION,
            scope_authority=AllowScope(),
        )


class FixedApproval:
    def __init__(self) -> None:
        self.seen: list[MemoryHydrationEvidence] = []

    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        self.seen.append(evidence)
        return True


class FixedHydrationAuthority:
    def __init__(self, approval: FixedApproval) -> None:
        self.approval = approval

    def sample(self) -> MemoryHydrationAuthority:
        return MemoryHydrationAuthority(
            current_policy_version=POLICY_VERSION,
            approval=self.approval,
            scope_authority=AllowScope(),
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
    source_refs: tuple[str, ...] = ("run-1",),
    dependencies: tuple[str, ...] = (),
    embedding: bool = True,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id or uuid4(),
        owner_id=owner,
        tenant_id=tenant,
        kind=MemoryKind.EPISODIC,
        content_ref=PayloadRef(
            ref="content-a",
            size=128,
            media_type="text/plain",
            lineage_id="lineage-a",
            version=1,
        ),
        source_refs=source_refs,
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
        provenance=lineage(owner_id=owner, deletion_dependency_ids=dependencies),
        embedding_ref="embedding-1" if embedding else None,
        embedding_model="model-1" if embedding else None,
    )


def replacement(old: UUID, **overrides: object) -> MemoryRecord:
    values: dict[str, object] = {"source_refs": ("run-1", f"memory:{old}")}
    values.update(overrides)
    return record(**values)  # type: ignore[arg-type]


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    deletion: Any = None,
    query_authority: Any = None,
    hydration: Any = None,
    write_authority: Any = None,
    payload: Any = None,
    serving: bool = True,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=FixedClock(),
        memory_authority=(
            write_authority if write_authority is not None else FixedWriteAuthority()
        ),
        memory_payload_authority=payload if payload is not None else AllowPayload(),
        memory_query_authority=(
            query_authority if query_authority is not None else FixedQueryAuthority()
        ),
        memory_deletion_authority=deletion,
        memory_hydration_authority=(
            hydration if hydration is not None else FixedHydrationAuthority(FixedApproval())
        ),
        memory_serving=serving,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _query(text: str = "release") -> MemoryQuery:
    return MemoryQuery(
        query=text,
        allowed_kinds=(MemoryKind.EPISODIC, MemoryKind.SEMANTIC, MemoryKind.PROCEDURAL),
    )


def _context() -> RetrievalContext:
    return RetrievalContext(purpose="memory.retrieval", destination="model")


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _count(path: Path, table: str, memory_id: UUID | None = None) -> int:
    if memory_id is None:
        return int(_rows(path, f"SELECT COUNT(*) FROM {table}")[0][0])  # noqa: S608
    rows = _rows(
        path,
        f"SELECT COUNT(*) FROM {table} WHERE memory_id = ?",  # noqa: S608
        (str(memory_id),),
    )
    return int(rows[0][0])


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


# ---------------------------------------------------------------------------
# Atomic supersession
# ---------------------------------------------------------------------------


async def test_correction_tombstones_old_and_serves_replacement(tmp_path: Path) -> None:
    path = tmp_path / "correct.db"
    old = uuid4()
    old_record = record(memory_id=old)
    new = replacement(old)
    deleter = Deleter()
    approval = FixedApproval()

    async with _opened(
        path,
        deletion=deleter,
        hydration=FixedHydrationAuthority(approval),
    ) as storage:
        await storage.memory.write(old_record, "release checklist old")
        before = await storage.memory_candidates.select(_query())
        assert [item.memory_id for item in before.candidates] == [old]
        stale_candidate = before.candidates[0]

        receipt = await storage.memory.correct(
            old, new, "release checklist new", evidence_digest=EVIDENCE
        )

        assert receipt.created is True
        assert receipt.memory_id == old
        assert receipt.replacement_memory_id == new.memory_id
        assert receipt.invalidation.reason == "corrected"
        assert receipt.invalidation.evidence_digest == EVIDENCE
        assert receipt.invalidation.epoch == 1
        assert receipt.invalidation.created is True
        assert receipt.write.memory_id == new.memory_id
        assert receipt.write.created is True
        assert [item.memory_id for item in deleter.seen] == [old]
        assert deleter.seen[0].reason == "corrected"
        assert deleter.seen[0].record_digest == old_record.digest

        # Old record is a tombstoned skeleton; its derived rows are gone.
        assert _state(path, old) == "tombstoned"
        row = _rows(
            path,
            "SELECT tombstone_reason, tombstoned_at, embedding_ref, embedding_model "
            "FROM memory_record WHERE owner_id = ? AND memory_id = ?",
            (str(OWNER), str(old)),
        )[0]
        assert str(row[0]) == "corrected"
        assert str(row[1]) == NOW.isoformat()
        assert row[2] is None and row[3] is None
        assert _count(path, "memory_content", old) == 0
        assert _count(path, "memory_keyword", old) == 0
        tombstone = _rows(
            path,
            "SELECT reason, evidence_digest, source_epoch FROM memory_tombstone "
            "WHERE memory_id = ?",
            (str(old),),
        )[0]
        assert tuple(str(item) for item in tombstone) == ("corrected", EVIDENCE, "1")
        assert _epoch(path) == 1

        # Replacement is retained and selected.
        assert _state(path, new.memory_id) == "active"
        assert _count(path, "memory_content", new.memory_id) == 1
        after = await storage.memory_candidates.select(_query())
        assert [item.memory_id for item in after.candidates] == [new.memory_id]

        # A captured pre-correction candidate for the old record cannot hydrate.
        denied = await storage.memory_hydrator.hydrate(
            stale_candidate,
            query=_query(),
            context=_context(),
        )
        assert denied.decision.allowed is False
        assert denied.hydrated is None
        assert denied.receipt is None

        # Serving returns only the replacement.
        served = await storage.memory_serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
        )
        assert served.decision.allowed is True
        assert [hit.record_id for hit in served.hits] == [new.memory_id]
        assert served.hits[0].snippet == "release checklist new"


async def test_write_half_failure_rolls_back_tombstone_and_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollback.db"
    old = uuid4()
    new = replacement(old)

    def _fail(*_args: object, **_kwargs: object) -> int:
        raise RuntimeError("simulated correction failure")

    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        monkeypatch.setattr(type(storage.memory), "_insert_record", staticmethod(_fail))
        with pytest.raises(RuntimeError, match="simulated correction failure"):
            await storage.memory.correct(
                old, new, "release checklist new", evidence_digest=EVIDENCE
            )

    # The old record is untouched and the replacement never existed.
    assert _state(path, old) == "active"
    assert _count(path, "memory_content", old) == 1
    assert _count(path, "memory_keyword", old) > 0
    assert _count(path, "memory_tombstone") == 0
    assert _epoch(path) is None
    assert _state(path, new.memory_id) == ""


async def test_identical_replay_is_idempotent_and_changed_replacement_conflicts(
    tmp_path: Path,
) -> None:
    path = tmp_path / "replay.db"
    old = uuid4()
    new = replacement(old)
    deleter = Deleter()

    async with _opened(path, deletion=deleter) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        first = await storage.memory.correct(
            old, new, "release checklist new", evidence_digest=EVIDENCE
        )
        assert first.created is True
        assert first.invalidation.epoch == 1

        second = await storage.memory.correct(
            old, new, "release checklist new", evidence_digest=EVIDENCE
        )
        assert second.created is False
        assert second.invalidation.created is False
        assert second.write.created is False
        assert second.invalidation.epoch == 1
        assert second.invalidation.tombstoned_at == first.invalidation.tombstoned_at
        assert _epoch(path) == 1
        assert _count(path, "memory_tombstone") == 1
        assert _count(path, "memory_record") == 2
        # Deletion consent is re-consulted for the exact replay.
        assert len(deleter.seen) == 2

        # A different declaration conflicts and changes nothing.
        with pytest.raises(MemoryInvalidationConflict):
            await storage.memory.correct(
                old,
                new,
                "release checklist new",
                evidence_digest=hashlib.sha256(b"other").hexdigest(),
            )
        assert _epoch(path) == 1
        assert _count(path, "memory_record") == 2

        # A different replacement after the old record is tombstoned conflicts.
        other = replacement(old)
        with pytest.raises(MemoryWriteConflict):
            await storage.memory.correct(
                old, other, "release checklist other", evidence_digest=EVIDENCE
            )
        assert _state(path, other.memory_id) == ""
        assert _epoch(path) == 1
        assert _count(path, "memory_record") == 2


async def test_denied_authorities_change_nothing(tmp_path: Path) -> None:
    path = tmp_path / "denied.db"
    old = uuid4()
    new = replacement(old)

    async with _opened(path, deletion=Deleter(allow=False)) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        with pytest.raises(MemoryInvalidationDenied):
            await storage.memory.correct(
                old, new, "release checklist new", evidence_digest=EVIDENCE
            )
    assert _state(path, old) == "active"
    assert _count(path, "memory_content", old) == 1
    assert _count(path, "memory_tombstone") == 0
    assert _epoch(path) is None
    assert _state(path, new.memory_id) == ""

    path2 = tmp_path / "denied-write.db"
    write_authority = FixedWriteAuthority()
    async with _opened(path2, deletion=Deleter(), write_authority=write_authority) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        write_authority.allow = False
        with pytest.raises(MemoryWriteDenied):
            await storage.memory.correct(
                old, new, "release checklist new", evidence_digest=EVIDENCE
            )
    assert _state(path2, old) == "active"
    assert _count(path2, "memory_tombstone") == 0
    assert _epoch(path2) is None
    assert _state(path2, new.memory_id) == ""

    path3 = tmp_path / "denied-payload.db"
    payload = AllowPayload()
    async with _opened(path3, deletion=Deleter(), payload=payload) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        payload.allow = False
        with pytest.raises(MemoryPayloadDenied):
            await storage.memory.correct(
                old, new, "release checklist new", evidence_digest=EVIDENCE
            )
    assert _state(path3, old) == "active"
    assert _count(path3, "memory_content", old) == 1
    assert _count(path3, "memory_tombstone") == 0
    assert _epoch(path3) is None
    assert _state(path3, new.memory_id) == ""


async def test_invalid_replacements_and_missing_or_foreign_old_are_refused(
    tmp_path: Path,
) -> None:
    path = tmp_path / "refusals.db"
    old = uuid4()
    deleter = Deleter()

    async with _opened(path, deletion=deleter) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")

        # Same memory id for old and new is refused before SQL.
        same_id = record(memory_id=old, source_refs=("run-1", f"memory:{old}"))
        with pytest.raises(MemoryWriteInvalidRequest):
            await storage.memory.correct(
                old, same_id, "release checklist new", evidence_digest=EVIDENCE
            )

        # The replacement must reference the superseded record.
        unreferenced = record()
        with pytest.raises(MemoryWriteInvalidRequest):
            await storage.memory.correct(
                old, unreferenced, "release checklist new", evidence_digest=EVIDENCE
            )

        # A replacement owned by another principal is refused.
        foreign = record(owner=OTHER_OWNER, tenant=OTHER_TENANT, source_refs=(f"memory:{old}",))
        with pytest.raises(MemoryWriteInvalidRequest):
            await storage.memory.correct(
                old, foreign, "release checklist new", evidence_digest=EVIDENCE
            )

        # Invalid evidence and missing old record fail closed.
        with pytest.raises(MemoryInvalidationInvalidRequest):
            await storage.memory.correct(
                old, replacement(old), "release checklist new", evidence_digest="not-hex"
            )
        missing = uuid4()
        with pytest.raises(MemoryInvalidationDenied):
            await storage.memory.correct(
                missing, replacement(missing), "release checklist new", evidence_digest=EVIDENCE
            )

        assert _state(path, old) == "active"
        assert _count(path, "memory_tombstone") == 0
        assert _epoch(path) is None
        assert len(deleter.seen) == 0

        # An old record invalidated for another reason conflicts.
        await storage.memory.invalidate(old, reason="user-deletion", evidence_digest=EVIDENCE)
        with pytest.raises(MemoryInvalidationConflict):
            await storage.memory.correct(
                old, replacement(old), "release checklist new", evidence_digest=EVIDENCE
            )
        assert _epoch(path) == 1


async def test_correction_requires_both_host_seams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = uuid4()
    async with _opened(tmp_path / "no-deleter.db") as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        with pytest.raises(MemoryInvalidationUnavailableError):
            await storage.memory.correct(
                old, replacement(old), "release checklist new", evidence_digest=EVIDENCE
            )

    path = tmp_path / "no-writer.db"
    async with _opened(path, deletion=Deleter()) as storage:
        await storage.memory.write(record(memory_id=old), "release checklist old")
        store = storage.memory
        monkeypatch.setattr(store, "_clock", None)
        with pytest.raises(MemoryWriteUnavailableError):
            await store.correct(
                old, replacement(old), "release checklist new", evidence_digest=EVIDENCE
            )
    assert _state(path, old) == "active"
    assert _count(path, "memory_tombstone") == 0
    assert _epoch(path) is None
