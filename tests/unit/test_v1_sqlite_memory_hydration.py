"""Private SQLite protected exact-candidate hydration (§14.2-§14.5).

These tests drive the private hydrator through the real single-writer SQLite
adapter and its bounded reader pool:

* only an exact candidate selected for the authenticated owner/tenant scope is
  hydrated, bound to its record digest and scope epoch;
* a foreign, mutated, stale-epoch or invalidated candidate yields no content;
* the host approval is consulted before any content row is read and again after
  the exact bytes are verified; purpose, destination, scope and lineage are
  rechecked from the live row;
* the snippet's own SHA-256 and byte length are verified, and a mismatch is a
  typed denial rather than a truncated disclosure;
* byte/digest mismatch, a revocation racing hydration and truncation all
  return either a typed denial or a bounded, code-point-safe prefix;
* no candidate, query, context, clock, purpose or approval can be supplied by
  a caller, and a missing seam fails closed without advertising a capability.
"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.admission import MemoryDenialReason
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
    MemoryHydrationUnavailableError,
    MemoryPayloadAuthorization,
    MemoryQueryAuthority,
    MemoryWriteAuthority,
)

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
    def authorize_scope(self, query: MemoryQuery, grant: Any) -> bool:
        return True


class FixedQueryAuthority:
    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=POLICY_VERSION,
            scope_authority=AllowScope(),
        )


class Deleter:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    def sample(self) -> Deleter:
        return self

    def authorize_deletion(self, evidence: Any) -> bool:
        self.seen.append(evidence)
        return True


class FixedApproval:
    """Deterministic approval that records every exact evidence object."""

    def __init__(self, decisions: bool | list[bool] = True) -> None:
        self.decisions = decisions if isinstance(decisions, list) else [decisions]
        self.seen: list[MemoryHydrationEvidence] = []

    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        self.seen.append(evidence)
        if len(self.decisions) == 1:
            return self.decisions[0]
        index = min(len(self.seen) - 1, len(self.decisions) - 1)
        return self.decisions[index]


class BlockingApproval:
    """Approval that lets a test commit a revocation during a chosen phase."""

    def __init__(self, block_on: int = 1) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_on = block_on
        self.calls = 0

    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        self.calls += 1
        if self.calls == self.block_on:
            self.entered.set()
            if not self.release.wait(timeout=10):
                return False
        return True


class ExplodingApproval:
    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        raise RuntimeError("approval backend failed")


class FixedHydrationAuthority:
    def __init__(self, approval: Any, *, policy_version: int = POLICY_VERSION) -> None:
        self.policy_version = policy_version
        self.approval = approval

    def sample(self) -> MemoryHydrationAuthority:
        return MemoryHydrationAuthority(
            current_policy_version=self.policy_version,
            approval=self.approval,
            scope_authority=AllowScope(),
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
    purpose: str = "memory.retrieval",
    destination: str = "model",
) -> MemoryRecord:
    updated = NOW - timedelta(hours=1)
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
        source_refs=("run-1",),
        created_at=updated - timedelta(days=2),
        updated_at=updated,
        expiry=expiry if expiry is not None else NOW + timedelta(days=30),
        sensitivity=Classification.USER_PRIVATE,
        confidence=0.75,
        retention_policy=RetentionPolicy(
            consent=RetentionConsent.EXPLICIT_OPT_IN,
            policy_ref=POLICY_REF,
            policy_version=POLICY_VERSION,
        ),
        provenance=lineage(owner_id=owner, purposes=(purpose,), destinations=(destination,)),
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    clock: Any = None,
    hydration: Any = None,
    deletion: Any = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=clock if clock is not None else FixedClock(),
        memory_authority=FixedWriteAuthority(),
        memory_payload_authority=AllowPayload(),
        memory_query_authority=FixedQueryAuthority(),
        memory_deletion_authority=deletion,
        memory_hydration_authority=hydration,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _query(text: str = "release", *, scope_refs: tuple[str, ...] = ()) -> MemoryQuery:
    return MemoryQuery(
        query=text,
        allowed_kinds=(MemoryKind.EPISODIC, MemoryKind.SEMANTIC, MemoryKind.PROCEDURAL),
        scope_refs=scope_refs,
    )


def _context(*, purpose: str = "memory.retrieval", destination: str = "model") -> RetrievalContext:
    return RetrievalContext(purpose=purpose, destination=destination)


# ---------------------------------------------------------------------------
# Exact authorized hydration
# ---------------------------------------------------------------------------


async def test_hydrates_only_the_exact_authorized_candidate(tmp_path: Path) -> None:
    path = tmp_path / "hydrate.db"
    admitted = record()
    approval = FixedApproval()

    async with _opened(path, hydration=FixedHydrationAuthority(approval)) as storage:
        await storage.memory.write(admitted, "release checklist")
        selection = await storage.memory_candidates.select(_query())
        (candidate,) = selection.candidates
        assert candidate.record_digest == admitted.digest
        assert candidate.epoch == 0

        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )

        assert result.decision.allowed is True
        assert result.hydrated is not None
        assert result.hydrated.text == "release checklist"
        assert result.receipt is not None
        assert result.receipt.memory_id == admitted.memory_id
        assert result.receipt.record_digest == candidate.record_digest
        assert result.receipt.content_sha256 == hashlib.sha256(b"release checklist").hexdigest()
        assert result.receipt.content_bytes == len(b"release checklist")
        assert result.receipt.snippet_chars == len("release checklist")
        assert result.receipt.truncated is False

        # Pre-read approval sees no content digest; the post-read one is exact.
        assert len(approval.seen) == 2
        first, second = approval.seen
        assert first.content_sha256 is None and first.content_bytes is None
        assert second.content_sha256 == result.receipt.content_sha256
        assert second.content_bytes == result.receipt.content_bytes
        for evidence in approval.seen:
            assert evidence.owner_id == OWNER
            assert evidence.tenant_id == TENANT
            assert evidence.memory_id == admitted.memory_id
            assert evidence.purpose == "memory.retrieval"
            assert evidence.destination == "model"
            assert evidence.source_refs == ("run-1",)
            assert evidence.purposes == ("memory.retrieval",)
            assert evidence.destinations == ("model",)

        # No public capability is advertised by this private surface.
        capabilities = await storage.capabilities()
        assert capabilities.keyword_search is False


async def test_missing_hydration_seam_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "unbound.db"
    async with _opened(path) as storage:
        assert storage.memory_hydrator.enabled is False
        await storage.memory.write(record(), "release checklist")
        selection = await storage.memory_candidates.select(_query())
        (candidate,) = selection.candidates
        with pytest.raises(MemoryHydrationUnavailableError):
            await storage.memory_hydrator.hydrate(candidate, query=_query(), context=_context())


# ---------------------------------------------------------------------------
# Foreign, mutated, stale and invalidated candidates
# ---------------------------------------------------------------------------


async def test_foreign_candidate_is_denied(tmp_path: Path) -> None:
    path = tmp_path / "foreign.db"
    theirs = record(owner=OTHER_OWNER, tenant=OTHER_TENANT)

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        other = storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT))
        await other.memory.write(theirs, "release checklist")
        foreign_selection = await other.memory_candidates.select(_query())
        (foreign_candidate,) = foreign_selection.candidates

        result = await storage.memory_hydrator.hydrate(
            foreign_candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.STALE_CANDIDATE,)
        assert result.hydrated is None
        assert result.receipt is None


async def test_mutated_record_digest_is_denied(tmp_path: Path) -> None:
    path = tmp_path / "mutated.db"
    admitted = record()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_record SET record_digest = ? WHERE owner_id = ? AND memory_id = ?",
            ("0" * 64, str(OWNER), str(admitted.memory_id)),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert MemoryDenialReason.STALE_CANDIDATE in result.decision.reasons
        assert result.hydrated is None


async def test_scope_epoch_bump_stales_candidate(tmp_path: Path) -> None:
    path = tmp_path / "epoch.db"
    target = record()
    doomed = record()
    deleter = Deleter()

    async with _opened(
        path,
        hydration=FixedHydrationAuthority(FixedApproval()),
        deletion=deleter,
    ) as storage:
        await storage.memory.write(target, "release checklist")
        await storage.memory.write(doomed, "release archive")
        (candidate,) = (await storage.memory_candidates.select(_query("checklist"))).candidates
        assert candidate.memory_id == target.memory_id

        await storage.memory.invalidate(
            doomed.memory_id, reason="user-deletion", evidence_digest="a" * 32
        )

        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.STALE_CANDIDATE,)
        assert result.hydrated is None


async def test_revocation_racing_hydration_yields_no_content(tmp_path: Path) -> None:
    path = tmp_path / "racing.db"
    admitted = record()
    approval = BlockingApproval()
    deleter = Deleter()

    async with _opened(
        path,
        hydration=FixedHydrationAuthority(approval),
        deletion=deleter,
    ) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result_task = asyncio.create_task(
            storage.memory_hydrator.hydrate(candidate, query=_query(), context=_context())
        )
        # The approval blocks the reader between the metadata read and the
        # content read; commit a real invalidation on the writer lane in between.
        assert await asyncio.to_thread(approval.entered.wait, 10)
        await storage.memory.invalidate(
            admitted.memory_id, reason="user-deletion", evidence_digest="b" * 32
        )
        approval.release.set()

        result = await result_task
        assert result.decision.allowed is False
        assert MemoryDenialReason.RECORD_INVALIDATED in result.decision.reasons
        assert result.hydrated is None
        assert result.receipt is None


async def test_policy_flip_during_read_denies_hydration(tmp_path: Path) -> None:
    path = tmp_path / "policy-flip.db"
    admitted = record()
    approval = BlockingApproval(block_on=1)
    authority = FixedHydrationAuthority(approval)

    async with _opened(path, hydration=authority) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result_task = asyncio.create_task(
            storage.memory_hydrator.hydrate(candidate, query=_query(), context=_context())
        )
        # The reader blocks inside the pre-read approval, so the live policy is
        # superseded after the original sample but before the post-read one.
        assert await asyncio.to_thread(approval.entered.wait, 10)
        authority.policy_version = POLICY_VERSION + 1
        approval.release.set()

        result = await result_task
        assert result.decision.allowed is False
        assert MemoryDenialReason.POLICY_VERSION_MISMATCH in result.decision.reasons
        assert result.hydrated is None
        assert result.receipt is None


async def test_revocation_inside_final_approval_denies_hydration(tmp_path: Path) -> None:
    path = tmp_path / "final-race.db"
    admitted = record()
    approval = BlockingApproval(block_on=2)
    deleter = Deleter()

    async with _opened(
        path,
        hydration=FixedHydrationAuthority(approval),
        deletion=deleter,
    ) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result_task = asyncio.create_task(
            storage.memory_hydrator.hydrate(candidate, query=_query(), context=_context())
        )
        # The approval blocks after the exact content row was read and bound
        # into the evidence; a real revocation commits before the final release,
        # so the DB-only recheck after the callback must observe it.
        assert await asyncio.to_thread(approval.entered.wait, 10)
        await storage.memory.invalidate(
            admitted.memory_id, reason="user-deletion", evidence_digest="c" * 32
        )
        approval.release.set()

        result = await result_task
        assert result.decision.allowed is False
        assert MemoryDenialReason.RECORD_INVALIDATED in result.decision.reasons
        assert result.hydrated is None
        assert result.receipt is None


# ---------------------------------------------------------------------------
# Purpose, destination, scope and authority refusals
# ---------------------------------------------------------------------------


async def test_purpose_and_destination_are_rechecked(tmp_path: Path) -> None:
    path = tmp_path / "purpose.db"
    approval = FixedApproval()

    async with _opened(path, hydration=FixedHydrationAuthority(approval)) as storage:
        await storage.memory.write(record(), "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        wrong_purpose = await storage.memory_hydrator.hydrate(
            candidate,
            query=_query(),
            context=_context(purpose="memory.evaluation"),
        )
        assert wrong_purpose.decision.allowed is False
        assert wrong_purpose.decision.reasons == (MemoryDenialReason.PURPOSE_NOT_PERMITTED,)
        assert wrong_purpose.hydrated is None

        wrong_destination = await storage.memory_hydrator.hydrate(
            candidate,
            query=_query(),
            context=_context(destination="remote"),
        )
        assert wrong_destination.decision.allowed is False
        assert wrong_destination.decision.reasons == (MemoryDenialReason.DESTINATION_NOT_PERMITTED,)

        # A denied purpose/destination never reaches the host approval.
        assert approval.seen == []


async def test_scoped_query_without_grant_is_denied(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    approval = FixedApproval()

    async with _opened(path, hydration=FixedHydrationAuthority(approval)) as storage:
        await storage.memory.write(record(), "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result = await storage.memory_hydrator.hydrate(
            candidate,
            query=_query(scope_refs=("run-1",)),
            context=_context(),
        )
        assert result.decision.allowed is False
        assert MemoryDenialReason.UNAUTHORIZED_SCOPE in result.decision.reasons
        assert result.hydrated is None
        assert approval.seen == []


async def test_refused_approval_suppresses_content(tmp_path: Path) -> None:
    path = tmp_path / "refused.db"
    approval = FixedApproval(decisions=False)

    async with _opened(path, hydration=FixedHydrationAuthority(approval)) as storage:
        await storage.memory.write(record(), "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.HYDRATION_UNAUTHORIZED,)
        assert result.hydrated is None
        # Only the pre-read approval ran; content was never read.
        assert len(approval.seen) == 1


async def test_revoked_approval_after_read_suppresses_content(tmp_path: Path) -> None:
    path = tmp_path / "revoked.db"
    approval = FixedApproval([True, False])

    async with _opened(path, hydration=FixedHydrationAuthority(approval)) as storage:
        await storage.memory.write(record(), "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.HYDRATION_UNAUTHORIZED,)
        assert result.hydrated is None
        assert result.receipt is None


async def test_raising_approval_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "exploding.db"

    async with _opened(path, hydration=FixedHydrationAuthority(ExplodingApproval())) as storage:
        await storage.memory.write(record(), "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        with pytest.raises(MemoryHydrationUnavailableError):
            await storage.memory_hydrator.hydrate(candidate, query=_query(), context=_context())


# ---------------------------------------------------------------------------
# Byte/digest integrity and truncation
# ---------------------------------------------------------------------------


async def test_changed_content_text_is_a_typed_denial(tmp_path: Path) -> None:
    path = tmp_path / "content-swap.db"
    admitted = record()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_content SET content_text = ? WHERE owner_id = ? AND memory_id = ?",
            ("totally different text", str(OWNER), str(admitted.memory_id)),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.CONTENT_INTEGRITY_MISMATCH,)
        assert result.hydrated is None


async def test_changed_content_digest_is_a_typed_denial(tmp_path: Path) -> None:
    path = tmp_path / "digest-swap.db"
    admitted = record()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_content SET content_sha256 = ? WHERE owner_id = ? AND memory_id = ?",
            ("f" * 64, str(OWNER), str(admitted.memory_id)),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.CONTENT_INTEGRITY_MISMATCH,)
        assert result.hydrated is None


async def test_truncation_is_code_point_safe(tmp_path: Path) -> None:
    path = tmp_path / "truncate.db"
    text = "héllo wörld release checklist"

    async with _opened(path, hydration=FixedHydrationAuthority(FixedApproval())) as storage:
        await storage.memory.write(record(), text)
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context(), max_chars=4
        )
        assert result.decision.allowed is True
        assert result.hydrated is not None
        assert result.hydrated.text == "héll"
        assert result.receipt is not None
        assert result.receipt.truncated is True
        assert result.receipt.snippet_chars == 4
        assert result.receipt.snippet_bytes == len("héll".encode())
        # The receipt still binds the full stored snippet evidence.
        assert result.receipt.content_bytes == len(text.encode())


async def test_clock_advance_past_expiry_denies_hydration(tmp_path: Path) -> None:
    path = tmp_path / "expiry.db"
    admitted = record(expiry=NOW + timedelta(hours=1))

    async with _opened(
        path,
        clock=FixedClock(NOW),
        hydration=FixedHydrationAuthority(FixedApproval()),
    ) as storage:
        await storage.memory.write(admitted, "release checklist")
        (candidate,) = (await storage.memory_candidates.select(_query())).candidates

    async with _opened(
        path,
        clock=FixedClock(NOW + timedelta(days=2)),
        hydration=FixedHydrationAuthority(FixedApproval()),
    ) as storage:
        result = await storage.memory_hydrator.hydrate(
            candidate, query=_query(), context=_context()
        )
        assert result.decision.allowed is False
        assert result.decision.reasons == (MemoryDenialReason.EXPIRED,)
        assert result.hydrated is None
