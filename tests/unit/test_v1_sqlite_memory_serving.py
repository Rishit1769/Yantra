"""Opt-in SQLite durable keyword memory serving (§14.2-§14.5).

These tests compose the real single-writer SQLite adapter with the pure
``retrieve_memory`` pipeline through the serving adapter:

* only the in-scope, unexpired, current-policy record is served;
* tombstoned, expired, foreign-tenant and stale-policy records never surface;
* an unreleased restore quarantine yields no memories at serve time;
* ``keyword_search`` is false unless the host opts into serving with every
  required host seam bound;
* the adapter is driven both through its async helper and directly through
  ``retrieve_memory`` with the adapter as candidate/hydration/authority port.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.contracts import (
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.memory.retrieval import RetrievalContext, retrieve_memory
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_memory import (
    MemoryHydrationAuthority,
    MemoryHydrationEvidence,
    MemoryPayloadAuthorization,
    MemoryQueryAuthority,
    MemoryWriteAuthority,
)
from yantra.storage.sqlite_restore_quarantine import install_quarantine_marker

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
    def __init__(self, *, policy_version: int = POLICY_VERSION) -> None:
        self.policy_version = policy_version
        self.retention = AllowRetention()

    def sample(self) -> MemoryWriteAuthority:
        return MemoryWriteAuthority(
            current_policy_version=self.policy_version,
            retention_authority=self.retention,
        )


class AllowPayload:
    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        return True


class AllowScope:
    def authorize_scope(self, query: MemoryQuery, grant: Any) -> bool:
        return True


class FixedQueryAuthority:
    def __init__(self, *, policy_version: int = POLICY_VERSION) -> None:
        self.policy_version = policy_version
        self.scope = AllowScope()

    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=self.policy_version,
            scope_authority=self.scope,
        )


class FixedApproval:
    def __init__(self) -> None:
        self.seen: list[MemoryHydrationEvidence] = []

    def authorize_hydration(self, evidence: MemoryHydrationEvidence) -> bool:
        self.seen.append(evidence)
        return True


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


class Deleter:
    def sample(self) -> Deleter:
        return self

    def authorize_deletion(self, evidence: Any) -> bool:
        return True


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
    expiry: datetime | None = None,
    policy_version: int = POLICY_VERSION,
) -> MemoryRecord:
    updated = NOW - timedelta(hours=1)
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
        source_refs=("run-1",),
        created_at=updated - timedelta(days=2),
        updated_at=updated,
        expiry=expiry if expiry is not None else NOW + timedelta(days=30),
        sensitivity=Classification.USER_PRIVATE,
        confidence=0.75,
        retention_policy=RetentionPolicy(
            consent=RetentionConsent.EXPLICIT_OPT_IN,
            policy_ref=POLICY_REF,
            policy_version=policy_version,
        ),
        provenance=lineage(owner_id=owner, provider_policy_version=policy_version),
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    clock: FixedClock | None = None,
    write_authority: FixedWriteAuthority | None = None,
    query_authority: FixedQueryAuthority | None = None,
    hydration: FixedHydrationAuthority | None = None,
    deletion: Deleter | None = None,
    serving: bool = True,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=clock if clock is not None else FixedClock(),
        memory_authority=write_authority if write_authority is not None else FixedWriteAuthority(),
        memory_payload_authority=AllowPayload(),
        memory_query_authority=(
            query_authority if query_authority is not None else FixedQueryAuthority()
        ),
        memory_deletion_authority=deletion,
        memory_hydration_authority=hydration,
        memory_serving=serving,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _query(text: str = "release checklist") -> MemoryQuery:
    return MemoryQuery(
        query=text,
        allowed_kinds=(MemoryKind.EPISODIC, MemoryKind.SEMANTIC, MemoryKind.PROCEDURAL),
    )


def _context() -> RetrievalContext:
    return RetrievalContext(purpose="memory.retrieval", destination="model")


async def test_serving_returns_only_current_in_scope_record(tmp_path: Path) -> None:
    path = tmp_path / "serving.db"
    approval = FixedApproval()
    admitted = record()

    async with _opened(
        path,
        hydration=FixedHydrationAuthority(approval),
        serving=True,
    ) as storage:
        await storage.memory.write(admitted, "release checklist sign-off")
        serving = storage.memory_serving
        assert serving.enabled is True
        capabilities = await storage.capabilities()
        assert capabilities.keyword_search is True

        result = await serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
        )
        assert result.decision.allowed is True
        assert [hit.record_id for hit in result.hits] == [admitted.memory_id]
        assert result.hits[0].snippet == "release checklist sign-off"
        assert result.total_tokens > 0

        # The same adapter composes directly through retrieve_memory.
        direct = await asyncio.to_thread(
            retrieve_memory,
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
            candidates=serving,
            hydrator=serving,
            hydration_authority=serving,
        )
        assert direct.decision.allowed is True
        assert [hit.record_id for hit in direct.hits] == [admitted.memory_id]
        assert direct.hits[0].snippet == "release checklist sign-off"


async def test_excludes_tombstoned_expired_foreign_and_stale_policy(
    tmp_path: Path,
) -> None:
    path = tmp_path / "filtering.db"
    clock = FixedClock()
    write_authority = FixedWriteAuthority(policy_version=1)
    query_authority = FixedQueryAuthority(policy_version=1)
    approval = FixedApproval()
    hydration = FixedHydrationAuthority(approval, policy_version=1)
    deletion = Deleter()

    async with _opened(
        path,
        clock=clock,
        write_authority=write_authority,
        query_authority=query_authority,
        hydration=hydration,
        deletion=deletion,
        serving=True,
    ) as storage:
        # Written under policy version 1, then superseded before serving.
        stale = record(policy_version=1)
        await storage.memory.write(stale, "release checklist stale policy")

        theirs = record(owner=OTHER_OWNER, tenant=OTHER_TENANT, policy_version=1)
        other = storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT))
        await other.memory.write(theirs, "release checklist foreign tenant")

        # Move every host authority to policy version 2.
        write_authority.policy_version = 2
        query_authority.policy_version = 2
        hydration.policy_version = 2

        live = record(policy_version=2)
        await storage.memory.write(live, "release checklist live")

        expired = record(policy_version=2, expiry=NOW + timedelta(hours=1))
        await storage.memory.write(expired, "release checklist expired")

        tombstoned = record(policy_version=2)
        await storage.memory.write(tombstoned, "release checklist tombstoned")
        await storage.memory.invalidate(
            tombstoned.memory_id,
            reason="user-request",
            evidence_digest="a" * 64,
        )

        clock.value = NOW + timedelta(hours=2)
        result = await storage.memory_serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=2,
            now=NOW + timedelta(hours=2),
            context=_context(),
        )
        assert result.decision.allowed is True
        assert [hit.record_id for hit in result.hits] == [live.memory_id]
        assert result.hits[0].snippet == "release checklist live"


async def test_unreleased_restore_quarantine_yields_nothing(tmp_path: Path) -> None:
    path = tmp_path / "quarantine.db"
    approval = FixedApproval()
    admitted = record()

    async with _opened(
        path,
        hydration=FixedHydrationAuthority(approval),
        serving=True,
    ) as storage:
        await storage.memory.write(admitted, "release checklist before quarantine")
        before = await storage.memory_serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
        )
        assert [hit.record_id for hit in before.hits] == [admitted.memory_id]

        connection = sqlite3.connect(path, timeout=5)
        try:
            install_quarantine_marker(
                connection,
                provenance_sha256="b" * 64,
                source_schema_version=6,
            )
        finally:
            connection.close()

        serving = storage.memory_serving
        assert serving.candidates(_query(), principal=principal(), now=NOW, limit=10) == ()
        result = await serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
        )
        assert result.decision.allowed is True
        assert result.hits == ()
        assert result.total_tokens == 0


async def test_capability_requires_serving_opt_in_and_seams(tmp_path: Path) -> None:
    approval = FixedApproval()

    async with _opened(
        tmp_path / "unconfigured.db",
        hydration=FixedHydrationAuthority(approval),
        serving=False,
    ) as storage:
        await storage.memory.write(record(), "release checklist")
        assert storage.memory_serving.enabled is False
        assert (await storage.capabilities()).keyword_search is False
        result = await storage.memory_serving.retrieve(
            _query(),
            principal=principal(),
            current_policy_version=POLICY_VERSION,
            now=NOW,
            context=_context(),
        )
        assert result.hits == ()

    async with _opened(
        tmp_path / "missing-hydration.db",
        hydration=None,
        serving=True,
    ) as storage:
        assert storage.memory_serving.enabled is False
        assert (await storage.capabilities()).keyword_search is False

    async with _opened(
        tmp_path / "configured.db",
        hydration=FixedHydrationAuthority(approval),
        serving=True,
    ) as storage:
        assert storage.memory_serving.enabled is True
        assert (await storage.capabilities()).keyword_search is True
