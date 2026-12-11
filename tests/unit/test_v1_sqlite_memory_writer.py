"""Real-writer SQLite durable memory write transaction (§14.2-§14.5).

These tests drive the private durable write surface through the real
single-writer SQLite adapter, not a bare connection and not the ephemeral
store:

* the host binds the trusted clock and live policy/retention authority once;
  the write caller can supply neither, and a caller-declared consent flag is
  still only a claim the host authority must approve;
* admission is re-run inside the writer command, so a foreign owner/tenant,
  stale policy version, expired record or withheld consent writes nothing;
* metadata, bounded content and the deterministic keyword index commit
  together, and a mid-transaction failure leaves no partial row;
* an exact retry is idempotent while changed metadata or content for an
  existing id is a conflict;
* a tombstoned id can never be reused or revived;
* the surface fails closed when the host did not bind both seams.

Every fixture is a temporary local database under ``tmp_path``. Rows are
inspected only through a test-local read connection.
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
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_memory import (
    MAX_MEMORY_KEYWORD_TOKENS,
    MemoryPayloadAuthorization,
    MemoryPayloadDenied,
    MemoryWriteAuthority,
    MemoryWriteConflict,
    MemoryWriteDenied,
    MemoryWriteInvalidRequest,
    MemoryWriteUnavailableError,
)
from yantra.storage.sqlite_memory_schema import (
    MAX_MEMORY_SNIPPET_BYTES,
    MAX_MEMORY_SNIPPET_CHARS,
    MAX_MEMORY_TOKEN_CHARS,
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
    """Host-owned trusted clock; tests move ``now`` explicitly."""

    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class AllowRetention:
    """Host-bound retention authority; records every exact record it sees."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryRecord] = []

    def authorize_retention(self, record: MemoryRecord) -> bool:
        self.seen.append(record)
        return self.allow


class AllowPayload:
    """Host-bound payload authority; records every exact evidence it sees."""

    def __init__(self, allow: bool = True) -> None:
        self.allow = allow
        self.seen: list[MemoryPayloadAuthorization] = []

    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        self.seen.append(evidence)
        return self.allow


class FixedAuthority:
    """Host-owned live policy/retention source."""

    def __init__(
        self,
        *,
        policy_version: int = POLICY_VERSION,
        allow: bool = True,
    ) -> None:
        self.policy_version = policy_version
        self.retention = AllowRetention(allow)

    def sample(self) -> MemoryWriteAuthority:
        return MemoryWriteAuthority(
            current_policy_version=self.policy_version,
            retention_authority=self.retention,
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
    consent: RetentionConsent = RetentionConsent.EXPLICIT_OPT_IN,
    expiry: datetime | None = None,
    missing_expiry: bool = False,
    confidence: float = 0.75,
    policy_version: int = POLICY_VERSION,
    provenance_version: int = POLICY_VERSION,
) -> MemoryRecord:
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
        created_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(hours=1),
        expiry=None if missing_expiry else (NOW + timedelta(days=30) if expiry is None else expiry),
        sensitivity=Classification.USER_PRIVATE,
        confidence=confidence,
        retention_policy=RetentionPolicy(
            consent=consent,
            policy_ref=POLICY_REF,
            policy_version=policy_version,
        ),
        provenance=lineage(provider_policy_version=provenance_version),
    )


_UNBOUND = object()


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    clock: Any = None,
    authority: Any = None,
    payload: Any = _UNBOUND,
) -> AsyncGenerator[SQLiteStorage]:
    # Existing tests exercise admission/transaction behaviour; by default they
    # bind a permissive payload authority. The fail-closed test passes None.
    if payload is _UNBOUND:
        payload = AllowPayload()
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=clock,
        memory_authority=authority,
        memory_payload_authority=payload,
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
    rows = _rows(path, f"SELECT COUNT(*) FROM {table}")  # noqa: S608 - fixed table names
    return int(rows[0][0])


def _owner_rows(path: Path, table: str) -> list[tuple[Any, ...]]:
    return _rows(
        path,
        f"SELECT * FROM {table} WHERE owner_id = ?",  # noqa: S608 - fixed table names
        (str(OWNER),),
    )


# ---------------------------------------------------------------------------
# Commit: metadata, bounded content and keyword index together
# ---------------------------------------------------------------------------


async def test_write_commits_metadata_content_and_keyword_rows(tmp_path: Path) -> None:
    path = tmp_path / "commit.db"
    identity = uuid4()
    text = "Release checklist for the local runtime"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        receipt = await storage.memory.write(record(memory_id=identity), text)
        assert receipt.memory_id == identity
        assert receipt.owner_id == OWNER
        assert receipt.tenant_id == TENANT
        assert receipt.content_sha256 == digest
        assert receipt.content_bytes == len(text.encode("utf-8"))
        assert receipt.created is True
        assert receipt.keyword_tokens > 0

        # The record row carries the exact admitted metadata and active state.
        (row,) = _owner_rows(path, "memory_record")
        assert str(row[0]) == str(OWNER)
        assert str(row[1]) == str(TENANT)
        assert str(row[2]) == str(identity)
        assert str(row[3]) == "episodic"
        assert str(row[4]) == "content-a"
        assert int(row[5]) == 1
        assert int(row[6]) == 128
        assert str(row[7]) == "text/plain"
        assert str(row[8]) == "lineage-a"
        assert str(row[13]) == "user-private"
        assert abs(float(row[14]) - 0.75) < 1e-9
        assert str(row[15]) == "explicit-opt-in"
        assert str(row[16]) == POLICY_REF
        assert int(row[17]) == POLICY_VERSION
        assert str(row[18]) == record(memory_id=identity).digest
        assert str(row[33]) == "active"
        assert row[34] is None and row[35] is None

        content = _owner_rows(path, "memory_content")
        assert len(content) == 1
        assert str(content[0][3]) == text
        assert int(content[0][4]) == len(text.encode("utf-8"))
        assert str(content[0][5]) == digest

        tokens = _owner_rows(path, "memory_keyword")
        assert {str(item[3]) for item in tokens} == {
            "release",
            "checklist",
            "for",
            "the",
            "local",
            "runtime",
        }
        assert all(len(str(item[3])) <= MAX_MEMORY_TOKEN_CHARS for item in tokens)

    # The committed evidence survives a close/reopen unchanged.
    assert _count(path, "memory_record") == 1
    assert _count(path, "memory_content") == 1


async def test_keyword_tokens_are_bounded_and_deterministic(tmp_path: Path) -> None:
    path = tmp_path / "tokens.db"
    within = "k" * MAX_MEMORY_TOKEN_CHARS
    beyond = "k" * (MAX_MEMORY_TOKEN_CHARS + 1)
    text = f"{within} {beyond} release release"

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        await storage.memory.write(record(), text)
        first = {str(item[3]) for item in _owner_rows(path, "memory_keyword")}
        assert within in first
        assert beyond not in first
        assert first == {"release", within}
        assert len(first) <= MAX_MEMORY_KEYWORD_TOKENS


# ---------------------------------------------------------------------------
# Host authority and admission: no write on failure
# ---------------------------------------------------------------------------


async def test_caller_cannot_self_assert_consent_or_install_authority(tmp_path: Path) -> None:
    path = tmp_path / "authority.db"
    async with _opened(path, clock=FixedClock(), authority=FixedAuthority(allow=False)) as storage:
        with pytest.raises(MemoryWriteDenied) as denied:
            await storage.memory.write(record(), "release checklist")
        assert denied.value.decision.allowed is False
        assert denied.value.decision.reasons
        # Nothing was written, and the host authority saw the exact record.
        assert _count(path, "memory_record") == 0
        assert _count(path, "memory_content") == 0
        assert _count(path, "memory_keyword") == 0


async def test_store_fails_closed_without_host_clock_and_authority(tmp_path: Path) -> None:
    path = tmp_path / "disabled.db"
    async with _opened(path) as storage:
        assert storage.memory.enabled is False
        with pytest.raises(MemoryWriteUnavailableError):
            await storage.memory.write(record(), "release checklist")

    # A single bound seam is still not enough.
    async with _opened(path, clock=FixedClock()) as clock_only:
        assert clock_only.memory.enabled is False
        with pytest.raises(MemoryWriteUnavailableError):
            await clock_only.memory.write(record(), "release checklist")

    assert _count(path, "memory_record") == 0


async def test_foreign_owner_and_tenant_are_denied(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        with pytest.raises(MemoryWriteDenied) as wrong_owner:
            await storage.memory.write(record(owner=OTHER_OWNER), "release checklist")
        assert {reason.value for reason in wrong_owner.value.decision.reasons} == {
            "owner_mismatch",
            "provenance_owner_mismatch",
        }
        with pytest.raises(MemoryWriteDenied) as wrong_tenant:
            await storage.memory.write(record(tenant=OTHER_TENANT), "release checklist")
        assert "tenant_mismatch" in {reason.value for reason in wrong_tenant.value.decision.reasons}
        assert _count(path, "memory_record") == 0
        assert _count(path, "memory_content") == 0


async def test_expiry_and_consent_are_rechecked_by_admission(tmp_path: Path) -> None:
    path = tmp_path / "expiry.db"
    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        with pytest.raises(MemoryWriteDenied) as expired:
            await storage.memory.write(
                record(expiry=NOW - timedelta(hours=1)),
                "release checklist",
            )
        assert "expired" in {reason.value for reason in expired.value.decision.reasons}

        with pytest.raises(MemoryWriteDenied) as no_expiry:
            await storage.memory.write(record(missing_expiry=True), "release checklist")
        assert "expiry_required" in {reason.value for reason in no_expiry.value.decision.reasons}

        with pytest.raises(MemoryWriteDenied) as consent:
            await storage.memory.write(
                record(consent=RetentionConsent.NOT_GRANTED),
                "release checklist",
            )
        assert "consent_required" in {reason.value for reason in consent.value.decision.reasons}
        assert _count(path, "memory_record") == 0


async def test_stale_policy_version_is_denied(tmp_path: Path) -> None:
    path = tmp_path / "stale.db"
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(policy_version=POLICY_VERSION + 1),
    ) as storage:
        with pytest.raises(MemoryWriteDenied) as stale:
            await storage.memory.write(record(), "release checklist")
        assert "policy_version_mismatch" in {
            reason.value for reason in stale.value.decision.reasons
        }
        assert _count(path, "memory_record") == 0


# ---------------------------------------------------------------------------
# Bounded payload binding
# ---------------------------------------------------------------------------


async def test_content_bounds_are_enforced_before_any_write(tmp_path: Path) -> None:
    path = tmp_path / "bounds.db"
    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        for text in (
            "",
            "x" * (MAX_MEMORY_SNIPPET_CHARS + 1),
            "é" * (MAX_MEMORY_SNIPPET_BYTES // 2),
        ):
            with pytest.raises(MemoryWriteInvalidRequest):
                await storage.memory.write(record(), text)
        assert _count(path, "memory_record") == 0
        assert _count(path, "memory_content") == 0
        assert _count(path, "memory_keyword") == 0


# ---------------------------------------------------------------------------
# Transactional failure and retry
# ---------------------------------------------------------------------------


async def test_mid_transaction_failure_rolls_back_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollback.db"

    def _fail(self: object, *_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated insert failure")

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        monkeypatch.setattr(sqlite_memory.SQLiteMemoryStore, "_insert_record", _fail)
        with pytest.raises(RuntimeError, match="simulated insert failure"):
            await storage.memory.write(record(), "release checklist")
        assert _count(path, "memory_record") == 0
        assert _count(path, "memory_content") == 0
        assert _count(path, "memory_keyword") == 0


async def test_exact_retry_is_idempotent_and_changed_input_conflicts(tmp_path: Path) -> None:
    path = tmp_path / "retry.db"
    identity = uuid4()
    admitted = record(memory_id=identity)
    text = "release checklist"

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        first = await storage.memory.write(admitted, text)
        assert first.created is True

        second = await storage.memory.write(admitted, text)
        assert second.created is False
        assert second.record_digest == first.record_digest
        assert second.content_sha256 == first.content_sha256
        assert _count(path, "memory_record") == 1
        assert _count(path, "memory_content") == 1
        assert _count(path, "memory_keyword") == first.keyword_tokens

        with pytest.raises(MemoryWriteConflict):
            await storage.memory.write(admitted, "release checklist changed")
        # Different metadata for the same id is also a conflict.
        with pytest.raises(MemoryWriteConflict):
            await storage.memory.write(record(memory_id=identity, confidence=0.5), text)

        assert _count(path, "memory_record") == 1


async def test_concurrent_duplicate_writes_commit_once(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.db"
    identity = uuid4()
    admitted = record(memory_id=identity)
    text = "release checklist"

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        first, second = await asyncio.gather(
            storage.memory.write(admitted, text),
            storage.memory.write(admitted, text),
        )
        assert sorted([first.created, second.created]) == [False, True]
        assert first.record_digest == second.record_digest
        assert _count(path, "memory_record") == 1
        assert _count(path, "memory_content") == 1


# ---------------------------------------------------------------------------
# Tombstone rejection
# ---------------------------------------------------------------------------


async def test_tombstoned_id_cannot_be_reused_or_revived(tmp_path: Path) -> None:
    path = tmp_path / "tombstone.db"
    identity = uuid4()
    text = "release checklist"

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        await storage.memory.write(record(memory_id=identity), text)

    # Mark the committed record tombstoned exactly as a later deletion unit
    # would: complete state marker plus append-only evidence row.
    connection = sqlite3.connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE memory_record SET state = 'tombstoned', tombstoned_at = ?, "
            "tombstone_reason = 'user-deletion' WHERE owner_id = ? AND memory_id = ?",
            (NOW.isoformat(), str(OWNER), str(identity)),
        )
        connection.execute(
            "INSERT INTO memory_tombstone "
            "(owner_id, tenant_id, memory_id, tombstoned_at, reason, "
            "evidence_digest, source_epoch) "
            "VALUES (?, ?, ?, ?, 'user-deletion', 'evidence', 1)",
            (str(OWNER), str(TENANT), str(identity), NOW.isoformat()),
        )
        connection.commit()
    finally:
        connection.close()

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        with pytest.raises(MemoryWriteConflict):
            await storage.memory.write(record(memory_id=identity), text)
        # Nothing was revived, duplicated or overwritten.
        assert _count(path, "memory_record") == 1
        assert _count(path, "memory_content") == 1

    # A purged record leaves the tombstone evidence behind, and the id stays
    # unusable even though no memory_record row exists.
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "DELETE FROM memory_record WHERE owner_id = ? AND memory_id = ?",
            (str(OWNER), str(identity)),
        )
        connection.commit()
    finally:
        connection.close()
    assert _count(path, "memory_record") == 0

    async with _opened(path, clock=FixedClock(), authority=FixedAuthority()) as storage:
        with pytest.raises(MemoryWriteConflict):
            await storage.memory.write(record(memory_id=identity), text)
        assert _count(path, "memory_record") == 0


# ---------------------------------------------------------------------------
# Exact payload authorization at the trusted boundary
# ---------------------------------------------------------------------------


class MatchingPayload:
    """Host authority that approves exactly one precomputed evidence triple."""

    def __init__(self, expected: MemoryPayloadAuthorization) -> None:
        self.expected = expected
        self.seen: list[MemoryPayloadAuthorization] = []

    def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
        self.seen.append(evidence)
        return evidence == self.expected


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


async def test_substituted_equal_size_snippet_is_denied_on_first_insert(tmp_path: Path) -> None:
    path = tmp_path / "payload.db"
    identity = uuid4()
    admitted = record(memory_id=identity)
    approved = "release checklist"
    substituted = "release checklisT"  # same UTF-8 length, different digest
    approved_bytes = approved.encode("utf-8")
    substituted_bytes = substituted.encode("utf-8")
    assert len(substituted_bytes) == len(approved_bytes)
    assert substituted_bytes != approved_bytes

    payload = MatchingPayload(
        MemoryPayloadAuthorization(
            record_digest=admitted.digest,
            content_sha256=hashlib.sha256(approved_bytes).hexdigest(),
            content_bytes=len(approved_bytes),
        )
    )

    async with _opened(
        path, clock=FixedClock(), authority=FixedAuthority(), payload=payload
    ) as storage:
        # The record itself was authorised, but the swapped snippet is not.
        with pytest.raises(MemoryPayloadDenied):
            await storage.memory.write(admitted, substituted)
        assert _count(path, "memory_record") == 0
        assert _count(path, "memory_content") == 0
        assert _count(path, "memory_keyword") == 0
        # The host authority saw the actual substituted bytes, not the record's
        # separate opaque payload size or any optional lineage digest.
        assert payload.seen[0].content_sha256 == hashlib.sha256(substituted_bytes).hexdigest()
        assert payload.seen[0].content_bytes == len(substituted_bytes)
        assert payload.seen[0].record_digest == admitted.digest

        # A denied attempt poisons nothing: the exact authorised snippet works.
        receipt = await storage.memory.write(admitted, approved)
        assert receipt.created is True
        assert receipt.content_sha256 == payload.expected.content_sha256
        assert _count(path, "memory_record") == 1


async def test_denied_admission_never_consults_payload_authority(tmp_path: Path) -> None:
    path = tmp_path / "denied-first.db"
    payload = AllowPayload()
    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(allow=False),
        payload=payload,
    ) as storage:
        with pytest.raises(MemoryWriteDenied):
            await storage.memory.write(record(), "release checklist")
        assert payload.seen == []
        assert _count(path, "memory_record") == 0


async def test_admission_is_rechecked_while_the_write_lock_is_held(tmp_path: Path) -> None:
    path = tmp_path / "lock.db"
    ordered: list[tuple[str, bool]] = []

    class ProbeClock:
        def now(self) -> datetime:
            ordered.append(("clock", _write_locked(path)))
            return NOW

    class ProbeRetention(AllowRetention):
        def authorize_retention(self, record: MemoryRecord) -> bool:
            ordered.append(("retention", _write_locked(path)))
            return super().authorize_retention(record)

    class ProbeAuthority(FixedAuthority):
        def __init__(self) -> None:
            super().__init__()
            self.retention = ProbeRetention(True)

        def sample(self) -> MemoryWriteAuthority:
            ordered.append(("authority", _write_locked(path)))
            return super().sample()

    class ProbePayload(AllowPayload):
        def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
            ordered.append(("payload", _write_locked(path)))
            return super().authorize_payload(evidence)

    async with _opened(
        path,
        clock=ProbeClock(),
        authority=ProbeAuthority(),
        payload=ProbePayload(),
    ) as storage:
        await storage.memory.write(record(), "release checklist")

    # Every trusted sample and check observed that another writer was locked
    # out, i.e. it ran after BEGIN IMMEDIATE and before COMMIT.
    assert [name for name, _ in ordered] == ["clock", "authority", "retention", "payload"]
    assert all(held for _, held in ordered)


async def test_missing_payload_authority_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "no-payload.db"
    async with _opened(
        path, clock=FixedClock(), authority=FixedAuthority(), payload=None
    ) as storage:
        assert storage.memory.enabled is False
        with pytest.raises(MemoryWriteUnavailableError):
            await storage.memory.write(record(), "release checklist")
    assert _count(path, "memory_record") == 0


async def test_payload_authority_error_rolls_back_without_rows(tmp_path: Path) -> None:
    path = tmp_path / "payload-error.db"

    class ExplodingPayload:
        def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
            raise RuntimeError("payload authorization unavailable")

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        payload=ExplodingPayload(),
    ) as storage:
        with pytest.raises(
            MemoryWriteUnavailableError, match="host memory payload authorization failed"
        ):
            await storage.memory.write(record(), "release checklist")
    assert _count(path, "memory_record") == 0
    assert _count(path, "memory_content") == 0
    assert _count(path, "memory_keyword") == 0


async def test_payload_authority_must_return_true_not_truthy(tmp_path: Path) -> None:
    path = tmp_path / "payload-truthy.db"

    class TruthyPayload:
        def authorize_payload(self, evidence: MemoryPayloadAuthorization) -> bool:
            return cast(bool, "yes")

    async with _opened(
        path,
        clock=FixedClock(),
        authority=FixedAuthority(),
        payload=TruthyPayload(),
    ) as storage:
        with pytest.raises(MemoryPayloadDenied):
            await storage.memory.write(record(), "release checklist")
    assert _count(path, "memory_record") == 0


async def test_payload_authorization_is_rechecked_on_exact_retry(tmp_path: Path) -> None:
    path = tmp_path / "payload-retry.db"
    identity = uuid4()
    admitted = record(memory_id=identity)
    text = "release checklist"
    evidence = MemoryPayloadAuthorization(
        record_digest=admitted.digest,
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        content_bytes=len(text.encode("utf-8")),
    )
    payload = MatchingPayload(evidence)

    async with _opened(
        path, clock=FixedClock(), authority=FixedAuthority(), payload=payload
    ) as storage:
        first = await storage.memory.write(admitted, text)
        assert first.created is True
        second = await storage.memory.write(admitted, text)
        assert second.created is False
        # The live authority was consulted again for the replay, not cached.
        assert len(payload.seen) == 2
        assert _count(path, "memory_record") == 1
