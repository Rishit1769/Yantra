"""Retained-memory reconciliation for a quarantined SQLite restore (§14.5).

These tests drive the private restore seam against real verified backups and
restored quarantine copies. They pin that an attested current tombstone removes
revived restored memory without releasing quarantine, that exact replay is
idempotent, that newer evidence may add but never withdraw or contradict a
tombstone, and that missing, stale, foreign, over-bound, regressing or failing
evidence leaves the quarantined snapshot untouched. Every fixture is a temporary
local database under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, PayloadRef, SourceKind
from yantra.memory.contracts import (
    MemoryKind,
    MemoryRecord,
    RetentionConsent,
    RetentionPolicy,
)
from yantra.storage.sqlite import SQLiteQuarantinedError, SQLiteStorage
from yantra.storage.sqlite_backup import backup_database, restore_database
from yantra.storage.sqlite_memory import (
    MemoryInvalidationAuthority,
    MemoryPayloadAuthorization,
    MemoryQueryAuthority,
    MemoryWriteAuthority,
)
from yantra.storage.sqlite_restore_memory import (
    MAX_RESTORE_MEMORY_TOMBSTONES,
    MemoryRestoreScope,
    RestoreMemoryAttestation,
    RestoreMemoryConflict,
    RestoreMemoryRefused,
    RetainedMemoryEvidence,
    RetainedMemoryTombstone,
    canonical_retained_memory_evidence_digest,
    merge_restored_memory_evidence,
)
from yantra.storage.sqlite_restore_quarantine import (
    RestoreQuarantineMarker,
    inspect_quarantine_path,
)
from yantra.storage.sqlite_restore_release import (
    RestoreReleaseAttestation,
    RestoreReleaseConflict,
    RestoreReleaseRefused,
    RestoreReleaseReport,
    RestoreReleaseState,
    inspect_restore_release_state,
    release_restored_database,
)

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
POLICY_REF = "memory.default"
POLICY_VERSION = 1
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
TENANT = UUID("223e4567-e89b-12d3-a456-426614174001")
OTHER_OWNER = UUID("0f8fad5b-d9cb-469f-a165-70867728950e")
OTHER_TENANT = UUID("0f8fad5b-d9cb-469f-a165-70867728950f")
THIRD_OWNER = UUID("3f8fad5b-d9cb-469f-a165-70867728950e")
THIRD_TENANT = UUID("3f8fad5b-d9cb-469f-a165-70867728950f")
INSTANCE = UUID("323e4567-e89b-12d3-a456-426614174002")
REASON = "user-deletion"
EVIDENCE = hashlib.sha256(b"deletion-request-1").hexdigest()
EVIDENCE_B = hashlib.sha256(b"deletion-request-2").hexdigest()
T_GENERATED = datetime(2026, 12, 7, 13, 0, tzinfo=UTC)
T_NOW = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)
T_EXPIRES = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value

    def sample(self) -> datetime:
        return self.value


class SequenceClock:
    def __init__(self, *values: datetime) -> None:
        self.values = list(values)
        self.count = 0

    def sample(self) -> datetime:
        value = self.values[min(self.count, len(self.values) - 1)]
        self.count += 1
        return value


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


class FixedQueryAuthority:
    def sample(self) -> MemoryQueryAuthority:
        return MemoryQueryAuthority(
            current_policy_version=POLICY_VERSION,
            scope_authority=None,
        )


class Deleter:
    def __init__(self, allow: bool = True) -> None:
        self.allow = allow

    def sample(self) -> MemoryInvalidationAuthority:
        return self

    def authorize_deletion(self, evidence: object) -> bool:
        del evidence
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
    memory_id: UUID,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id,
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
        embedding_ref="embedding-1",
        embedding_model="model-1",
    )


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    who: Principal | None = None,
    deletion: Any = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        memory_clock=FixedClock(),
        memory_authority=FixedWriteAuthority(),
        memory_payload_authority=AllowPayload(),
        memory_query_authority=FixedQueryAuthority(),
        memory_deletion_authority=deletion,
    )
    try:
        yield storage
    finally:
        await storage.close()


class Recorder:
    """Host-bound authority returning the exact echo or a controllable verdict."""

    def __init__(
        self,
        *,
        allow: bool = True,
        probe: Any = None,
        owner: UUID | None = None,
        tenant: UUID | None = None,
        marker_digest: str | None = None,
        raise_error: bool = False,
    ) -> None:
        self.allow = allow
        self.probe = probe
        self.owner = owner
        self.tenant = tenant
        self.marker_digest = marker_digest
        self.raise_error = raise_error
        self.calls: list[str] = []

    def attest(
        self,
        *,
        bundle_digest: str,
        marker: RestoreQuarantineMarker,
        scope: MemoryRestoreScope,
    ) -> RestoreMemoryAttestation | None:
        self.calls.append(bundle_digest)
        if self.probe is not None:
            self.probe()
        if self.raise_error:
            raise RuntimeError("authority failed")
        if not self.allow:
            return None
        return RestoreMemoryAttestation(
            bundle_digest=bundle_digest,
            marker_digest=(
                marker.marker_digest if self.marker_digest is None else self.marker_digest
            ),
            provenance_sha256=marker.provenance_sha256,
            owner_id=scope.owner_id if self.owner is None else self.owner,
            tenant_id=scope.tenant_id if self.tenant is None else self.tenant,
        )


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _count(
    path: Path,
    table: str,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
) -> int:
    rows = _rows(
        path,
        f"SELECT COUNT(*) FROM {table} WHERE owner_id = ? AND tenant_id = ?",  # noqa: S608
        (str(owner), str(tenant)),
    )
    return int(rows[0][0])


def _table_exists(path: Path, table: str) -> bool:
    rows = _rows(
        path,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    return bool(rows)


def _state(path: Path, memory_id: UUID, *, owner: UUID = OWNER) -> str:
    rows = _rows(
        path,
        "SELECT state FROM memory_record WHERE owner_id = ? AND memory_id = ?",
        (str(owner), str(memory_id)),
    )
    return "" if not rows else str(rows[0][0])


def _write_locked(path: Path) -> bool:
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


def _execute(path: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(sql, params)
        connection.commit()
    finally:
        connection.close()


async def _build_restore(
    directory: Path,
    records: list[tuple[Principal, UUID, str]],
) -> tuple[Path, Path, RestoreQuarantineMarker]:
    """Create a real source database, back it up and restore it quarantined."""
    source = directory / "source.db"
    async with _opened(source) as storage:
        for who, memory_id, text in records:
            await storage.bind_principal(who).memory.write(
                record(
                    memory_id=memory_id,
                    owner=who.owner_id,
                    tenant=who.tenant_id,
                ),
                text,
            )
    backup = directory / "backup.db"
    restored = directory / "restored.db"
    backup_database(source, backup)
    report = restore_database(backup, restored)
    marker = report.snapshot.quarantine
    assert marker is not None
    return source, restored, marker


async def _invalidate_on_source(
    source: Path,
    memory_id: UUID,
    *,
    who: Principal | None = None,
    reason: str = REASON,
    evidence: str = EVIDENCE,
) -> None:
    async with _opened(source, who=who, deletion=Deleter()) as storage:
        await storage.bind_principal(who or principal()).memory.invalidate(
            memory_id, reason=reason, evidence_digest=evidence
        )


def _source_tombstone(
    source: Path,
    memory_id: UUID,
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
) -> tuple[datetime, str, str, int]:
    rows = _rows(
        source,
        "SELECT tombstoned_at, reason, evidence_digest, source_epoch"
        " FROM memory_tombstone WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
        (str(owner), str(tenant), str(memory_id)),
    )
    assert len(rows) == 1
    return (
        datetime.fromisoformat(str(rows[0][0])),
        str(rows[0][1]),
        str(rows[0][2]),
        int(rows[0][3]),
    )


def _source_epoch(source: Path, *, owner: UUID = OWNER, tenant: UUID = TENANT) -> int:
    rows = _rows(
        source,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(owner), str(tenant)),
    )
    assert len(rows) == 1
    return int(rows[0][0])


def _evidence_from_source(
    source: Path,
    memory_ids: list[UUID],
    *,
    owner: UUID = OWNER,
    tenant: UUID = TENANT,
    marker: RestoreQuarantineMarker,
    generated_at: datetime = T_GENERATED,
    expires_at: datetime = T_EXPIRES,
    current_epoch: int | None = None,
) -> RetainedMemoryEvidence:
    tombstones: list[RetainedMemoryTombstone] = []
    for memory_id in memory_ids:
        tombstoned_at, reason, digest, source_epoch = _source_tombstone(
            source, memory_id, owner=owner, tenant=tenant
        )
        tombstones.append(
            RetainedMemoryTombstone(
                memory_id=memory_id,
                tombstoned_at=tombstoned_at,
                reason=reason,
                evidence_digest=digest,
                source_epoch=source_epoch,
            )
        )
    epoch = (
        _source_epoch(source, owner=owner, tenant=tenant)
        if current_epoch is None
        else current_epoch
    )
    return RetainedMemoryEvidence(
        provenance_sha256=marker.provenance_sha256,
        scope=MemoryRestoreScope(owner_id=owner, tenant_id=tenant),
        current_epoch=epoch,
        tombstones=tuple(tombstones),
        generated_at=generated_at,
        expires_at=expires_at,
    )


def _merge(
    path: Path,
    *,
    marker: RestoreQuarantineMarker,
    evidence: RetainedMemoryEvidence,
    authority: Any,
    who: Principal | None = None,
    clock_value: datetime = T_NOW,
) -> Any:
    return merge_restored_memory_evidence(
        path,
        marker=marker,
        principal=who or principal(owner=evidence.scope.owner_id, tenant=evidence.scope.tenant_id),
        evidence=evidence,
        clock=FixedClock(clock_value),
        authority=authority,
    )


# ---------------------------------------------------------------------------
# Applying an attested current tombstone
# ---------------------------------------------------------------------------


async def test_attested_tombstone_removes_restored_memory_and_keeps_quarantine(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    survivor = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path,
        [
            (principal(), memory_id, "release checklist"),
            (principal(), survivor, "release checklist"),
        ],
    )
    assert _state(restored, memory_id) == "active"
    assert _count(restored, "memory_content") == 2

    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)
    ordered: list[tuple[str, bool]] = []

    class ProbeClock(FixedClock):
        def sample(self) -> datetime:
            ordered.append(("clock", _write_locked(restored)))
            return self.value

    authority = Recorder(probe=lambda: ordered.append(("attest", _write_locked(restored))))
    report = merge_restored_memory_evidence(
        restored,
        marker=marker,
        principal=principal(),
        evidence=evidence,
        clock=ProbeClock(T_NOW),
        authority=authority,
    )

    assert ordered == [("clock", True), ("attest", True), ("clock", True)]
    assert len(authority.calls) == 1
    assert authority.calls[0] == canonical_retained_memory_evidence_digest(evidence)
    assert report.changed is True
    assert report.first_merge is True
    assert report.tombstone_count == 1
    assert report.applied_count == 1
    assert report.marked_records == 1
    assert report.removed_content_rows == 1
    assert report.removed_keyword_rows >= 1
    assert report.epoch_before == 0
    assert report.epoch_after == 1
    assert report.marker_digest == marker.marker_digest

    # The revived record is permanently fenced and its derived rows are gone.
    assert _state(restored, memory_id) == "tombstoned"
    assert _state(restored, survivor) == "active"
    row = _rows(
        restored,
        "SELECT tombstoned_at, tombstone_reason, embedding_ref, embedding_model"
        " FROM memory_record WHERE owner_id = ? AND memory_id = ?",
        (str(OWNER), str(memory_id)),
    )[0]
    assert str(row[0]) == NOW.isoformat()
    assert str(row[1]) == REASON
    assert row[2] is None and row[3] is None
    assert _rows(
        restored,
        "SELECT memory_id FROM memory_content WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    ) == [(str(survivor),)]
    assert all(
        str(value[0]) == str(survivor)
        for value in _rows(
            restored,
            "SELECT DISTINCT memory_id FROM memory_keyword WHERE owner_id = ? AND tenant_id = ?",
            (str(OWNER), str(TENANT)),
        )
    )
    tombstone = _rows(
        restored,
        "SELECT memory_id, tombstoned_at, reason, evidence_digest, source_epoch"
        " FROM memory_tombstone",
    )
    assert tombstone == [(str(memory_id), NOW.isoformat(), REASON, EVIDENCE, 1)]
    assert _rows(
        restored,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    ) == [(1,)]
    assert _table_exists(restored, "yantra_restore_memory_merge")
    assert _table_exists(restored, "yantra_restore_memory_tombstone")
    assert _count(restored, "yantra_restore_memory_tombstone") == 1
    merge_row = _rows(
        restored,
        "SELECT provenance_sha256, source_schema_version, marker_digest,"
        " evidence_digest, tombstone_count, epoch_before, epoch_after"
        " FROM yantra_restore_memory_merge",
    )
    assert merge_row == [
        (
            marker.provenance_sha256,
            marker.source_schema_version,
            marker.marker_digest,
            canonical_retained_memory_evidence_digest(evidence),
            1,
            0,
            1,
        )
    ]

    # Quarantine remains active and ordinary opens still fail closed.
    assert inspect_quarantine_path(str(restored)) == marker
    with pytest.raises(SQLiteQuarantinedError):
        await SQLiteStorage.open(restored, principal=principal())


async def test_exact_replay_is_idempotent(tmp_path: Path) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)

    first = _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    assert first.changed is True
    before = _rows(
        restored,
        "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
    )
    counts_before = {
        name: _count(restored, name)
        for name in ("memory_content", "memory_keyword", "memory_tombstone", "memory_epoch")
    }

    second = _merge(
        restored,
        marker=marker,
        evidence=evidence,
        authority=Recorder(),
        clock_value=T_NOW + timedelta(minutes=5),
    )
    assert second.changed is False
    assert second.first_merge is False
    assert second.applied_count == 0
    assert second.marked_records == 0
    assert second.removed_content_rows == 0
    assert second.removed_keyword_rows == 0
    assert second.tombstone_count == 1
    assert second.epoch_before == 1
    assert second.epoch_after == 1
    assert (
        _rows(
            restored,
            "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
        )
        == before
    )
    for name, expected in counts_before.items():
        assert _count(restored, name) == expected
    assert inspect_quarantine_path(str(restored)) == marker


async def test_newer_evidence_adds_but_never_withdraws_or_contradicts(
    tmp_path: Path,
) -> None:
    first_id = uuid4()
    second_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path,
        [
            (principal(), first_id, "release checklist"),
            (principal(), second_id, "release checklist"),
        ],
    )
    await _invalidate_on_source(source, first_id)
    first_evidence = _evidence_from_source(source, [first_id], marker=marker)
    _merge(restored, marker=marker, evidence=first_evidence, authority=Recorder())

    await _invalidate_on_source(source, second_id, evidence=EVIDENCE_B)
    full_evidence = _evidence_from_source(source, [first_id, second_id], marker=marker)
    assert full_evidence.current_epoch == 2
    second = _merge(restored, marker=marker, evidence=full_evidence, authority=Recorder())
    assert second.changed is True
    assert second.first_merge is False
    assert second.applied_count == 1
    assert second.marked_records == 1
    assert second.tombstone_count == 2
    assert second.epoch_before == 1
    assert second.epoch_after == 2
    assert _state(restored, first_id) == "tombstoned"
    assert _state(restored, second_id) == "tombstoned"

    # Withdrawing the newly merged tombstone is refused and changes nothing.
    withdrawn = _evidence_from_source(
        source,
        [first_id],
        marker=marker,
        current_epoch=1,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=withdrawn, authority=Recorder())

    # Contradicting an already merged tombstone is refused.
    changed = RetainedMemoryEvidence(
        provenance_sha256=marker.provenance_sha256,
        scope=MemoryRestoreScope(owner_id=OWNER, tenant_id=TENANT),
        current_epoch=2,
        tombstones=(
            RetainedMemoryTombstone(
                memory_id=first_id,
                tombstoned_at=NOW + timedelta(minutes=1),
                reason="other-deletion",
                evidence_digest=EVIDENCE_B,
                source_epoch=1,
            ),
            *full_evidence.tombstones[1:],
        ),
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreMemoryConflict):
        _merge(restored, marker=marker, evidence=changed, authority=Recorder())

    # The durable state is still the two-tombstone attestation.
    assert _count(restored, "memory_tombstone") == 2
    assert _rows(
        restored,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    ) == [(2,)]
    assert _state(restored, first_id) == "tombstoned"
    assert _state(restored, second_id) == "tombstoned"


# ---------------------------------------------------------------------------
# Refusals preserve the quarantined snapshot
# ---------------------------------------------------------------------------


async def test_missing_stale_foreign_and_overbound_evidence_write_nothing(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    own_text = "release checklist"
    source, restored, marker = await _build_restore(tmp_path, [(principal(), memory_id, own_text)])
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)

    def assert_untouched() -> None:
        assert _state(restored, memory_id) == "active"
        assert _count(restored, "memory_content") == 1
        assert _count(restored, "memory_keyword") >= 1
        assert _count(restored, "memory_tombstone") == 0
        assert _count(restored, "memory_epoch") == 0
        assert not _table_exists(restored, "yantra_restore_memory_merge")
        assert not _table_exists(restored, "yantra_restore_memory_tombstone")
        assert inspect_quarantine_path(str(restored)) == marker

    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=evidence, authority=None)
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder(allow=False))
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder(raise_error=True))
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(
            restored,
            marker=marker,
            evidence=evidence,
            authority=Recorder(owner=OTHER_OWNER),
        )
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(
            restored,
            marker=marker,
            evidence=evidence,
            authority=Recorder(marker_digest="0" * 64),
        )
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(
            restored,
            marker=marker,
            evidence=evidence,
            authority=Recorder(),
            who=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        )
    assert_untouched()

    with pytest.raises(RestoreMemoryRefused):
        _merge(
            restored,
            marker=marker,
            evidence=evidence,
            authority=Recorder(),
            clock_value=T_EXPIRES,
        )
    assert_untouched()

    future_generated = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=evidence.tombstones,
        generated_at=T_NOW + timedelta(hours=1),
        expires_at=T_EXPIRES + timedelta(hours=2),
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=future_generated, authority=Recorder())
    assert_untouched()

    wrong_provenance = RetainedMemoryEvidence(
        provenance_sha256="a" * 64,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=evidence.tombstones,
        generated_at=evidence.generated_at,
        expires_at=evidence.expires_at,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=wrong_provenance, authority=Recorder())
    assert_untouched()

    last_generated = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=tuple(
            [
                RetainedMemoryTombstone(
                    memory_id=memory_id,
                    tombstoned_at=T_GENERATED + timedelta(minutes=1),
                    reason=REASON,
                    evidence_digest=EVIDENCE,
                    source_epoch=1,
                )
            ]
        ),
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=last_generated, authority=Recorder())
    assert_untouched()

    duplicate = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=(evidence.tombstones[0], evidence.tombstones[0]),
        generated_at=evidence.generated_at,
        expires_at=evidence.expires_at,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=duplicate, authority=Recorder())
    assert_untouched()

    bad_reason = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=(
            RetainedMemoryTombstone(
                memory_id=memory_id,
                tombstoned_at=NOW,
                reason="Not A Label",
                evidence_digest=EVIDENCE,
                source_epoch=1,
            ),
        ),
        generated_at=evidence.generated_at,
        expires_at=evidence.expires_at,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=bad_reason, authority=Recorder())
    assert_untouched()

    beyond_epoch = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=0,
        tombstones=evidence.tombstones,
        generated_at=evidence.generated_at,
        expires_at=evidence.expires_at,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=beyond_epoch, authority=Recorder())
    assert_untouched()

    foreign_scope = RetainedMemoryEvidence(
        provenance_sha256=marker.provenance_sha256,
        scope=MemoryRestoreScope(owner_id=THIRD_OWNER, tenant_id=THIRD_TENANT),
        current_epoch=0,
        tombstones=(),
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(
            restored,
            marker=marker,
            evidence=foreign_scope,
            authority=Recorder(),
            who=principal(owner=THIRD_OWNER, tenant=THIRD_TENANT),
        )
    assert_untouched()

    overbound = RetainedMemoryEvidence(
        provenance_sha256=evidence.provenance_sha256,
        scope=evidence.scope,
        current_epoch=evidence.current_epoch,
        tombstones=(evidence.tombstones[0],) * (MAX_RESTORE_MEMORY_TOMBSTONES + 1),
        generated_at=evidence.generated_at,
        expires_at=evidence.expires_at,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored, marker=marker, evidence=overbound, authority=Recorder())
    assert_untouched()

    # An unquarantined source is not a restore target.
    with pytest.raises(RestoreMemoryRefused):
        _merge(source, marker=marker, evidence=evidence, authority=Recorder())
    assert inspect_quarantine_path(str(source)) is None


async def test_restored_ledger_completeness_contradiction_and_epoch_regression(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, _restored, _marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    # Snapshot a database that already carries the tombstone and epoch.
    backup = tmp_path / "backup-after.db"
    restored_after = tmp_path / "restored-after.db"
    backup_database(source, backup)
    report = restore_database(backup, restored_after)
    marker_after = report.snapshot.quarantine
    assert marker_after is not None
    assert _state(restored_after, memory_id) == "tombstoned"
    assert _count(restored_after, "memory_tombstone") == 1

    complete = _evidence_from_source(source, [memory_id], marker=marker_after)

    missing = RetainedMemoryEvidence(
        provenance_sha256=marker_after.provenance_sha256,
        scope=complete.scope,
        current_epoch=complete.current_epoch,
        tombstones=(),
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreMemoryRefused):
        _merge(restored_after, marker=marker_after, evidence=missing, authority=Recorder())
    assert _count(restored_after, "memory_tombstone") == 1
    assert not _table_exists(restored_after, "yantra_restore_memory_merge")

    contradictory = RetainedMemoryEvidence(
        provenance_sha256=marker_after.provenance_sha256,
        scope=complete.scope,
        current_epoch=complete.current_epoch,
        tombstones=(
            RetainedMemoryTombstone(
                memory_id=memory_id,
                tombstoned_at=NOW,
                reason="other-deletion",
                evidence_digest=EVIDENCE,
                source_epoch=1,
            ),
        ),
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreMemoryConflict):
        _merge(restored_after, marker=marker_after, evidence=contradictory, authority=Recorder())
    assert _rows(
        restored_after,
        "SELECT reason, evidence_digest FROM memory_tombstone",
    ) == [(REASON, EVIDENCE)]
    assert not _table_exists(restored_after, "yantra_restore_memory_merge")

    # Simulate a restored scope whose epoch is already stronger; regression is
    # refused and that existing stronger evidence is preserved untouched.
    connection = sqlite3.connect(restored_after)
    try:
        connection.execute(
            "UPDATE memory_epoch SET epoch = 5 WHERE owner_id = ? AND tenant_id = ?",
            (str(OWNER), str(TENANT)),
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(RestoreMemoryConflict):
        _merge(restored_after, marker=marker_after, evidence=complete, authority=Recorder())
    assert _rows(
        restored_after,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    ) == [(5,)]
    assert not _table_exists(restored_after, "yantra_restore_memory_merge")
    assert inspect_quarantine_path(str(restored_after)) == marker_after

    # Restore the tampered epoch to the truth and verify a stronger snapshot
    # tombstone is preserved while newer evidence adds another tombstone.
    connection = sqlite3.connect(restored_after)
    try:
        connection.execute(
            "UPDATE memory_epoch SET epoch = 1 WHERE owner_id = ? AND tenant_id = ?",
            (str(OWNER), str(TENANT)),
        )
        connection.commit()
    finally:
        connection.close()
    # Applying the identical complete evidence records the merge while leaving
    # the already-present restored tombstone untouched.
    applied = _merge(restored_after, marker=marker_after, evidence=complete, authority=Recorder())
    assert applied.changed is True
    assert applied.applied_count == 0
    assert applied.marked_records == 0
    original = _rows(
        restored_after,
        "SELECT tombstoned_at, reason, evidence_digest, source_epoch FROM memory_tombstone",
    )
    assert original == [(NOW.isoformat(), REASON, EVIDENCE, 1)]
    assert inspect_quarantine_path(str(restored_after)) == marker_after


async def test_only_the_attested_scope_is_modified(tmp_path: Path) -> None:
    own_id = uuid4()
    other_id = uuid4()
    other = principal(owner=OTHER_OWNER, tenant=OTHER_TENANT)
    source, restored, marker = await _build_restore(
        tmp_path,
        [
            (principal(), own_id, "release checklist"),
            (other, other_id, "release checklist"),
        ],
    )
    await _invalidate_on_source(source, own_id)
    evidence = _evidence_from_source(source, [own_id], marker=marker)
    assert evidence.scope == MemoryRestoreScope(owner_id=OWNER, tenant_id=TENANT)

    report = _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    assert report.changed is True
    assert report.marked_records == 1
    assert _state(restored, own_id) == "tombstoned"
    assert _state(restored, other_id, owner=OTHER_OWNER) == "active"
    assert _count(restored, "memory_content", owner=OTHER_OWNER, tenant=OTHER_TENANT) == 1
    assert _count(restored, "memory_keyword", owner=OTHER_OWNER, tenant=OTHER_TENANT) >= 1
    assert _count(restored, "memory_tombstone", owner=OTHER_OWNER, tenant=OTHER_TENANT) == 0
    assert _count(restored, "memory_epoch", owner=OTHER_OWNER, tenant=OTHER_TENANT) == 0
    assert (
        _count(
            restored,
            "yantra_restore_memory_merge",
            owner=OTHER_OWNER,
            tenant=OTHER_TENANT,
        )
        == 0
    )
    assert (
        _count(
            restored,
            "yantra_restore_memory_tombstone",
            owner=OTHER_OWNER,
            tenant=OTHER_TENANT,
        )
        == 0
    )
    other_row = _rows(
        restored,
        "SELECT tombstoned_at, tombstone_reason, embedding_ref FROM memory_record"
        " WHERE owner_id = ? AND memory_id = ?",
        (str(OTHER_OWNER), str(other_id)),
    ) == [(None, None, "embedding-1")]
    assert other_row
    assert inspect_quarantine_path(str(restored)) == marker


async def test_failure_rolls_back_every_change_and_keeps_quarantine(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)

    connection = sqlite3.connect(restored)
    try:
        connection.execute(
            "CREATE TRIGGER fail_memory_content_delete"
            " BEFORE DELETE ON memory_content"
            " BEGIN SELECT RAISE(ABORT, 'injected restore failure'); END"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(sqlite3.DatabaseError):
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder())

    assert _state(restored, memory_id) == "active"
    assert _count(restored, "memory_content") == 1
    assert _count(restored, "memory_keyword") >= 1
    assert _count(restored, "memory_tombstone") == 0
    assert _count(restored, "memory_epoch") == 0
    assert not _table_exists(restored, "yantra_restore_memory_merge")
    assert not _table_exists(restored, "yantra_restore_memory_tombstone")
    assert inspect_quarantine_path(str(restored)) == marker
    with pytest.raises(SQLiteQuarantinedError):
        await SQLiteStorage.open(restored, principal=principal())


# ---------------------------------------------------------------------------
# Clock recheck, attestation validation and baseline epoch
# ---------------------------------------------------------------------------


async def test_clock_is_rechecked_after_attestation_and_prechecks_precede_authority(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)

    def assert_untouched() -> None:
        assert _state(restored, memory_id) == "active"
        assert _count(restored, "memory_content") == 1
        assert _count(restored, "memory_keyword") >= 1
        assert _count(restored, "memory_tombstone") == 0
        assert _count(restored, "memory_epoch") == 0
        assert not _table_exists(restored, "yantra_restore_memory_merge")
        assert not _table_exists(restored, "yantra_restore_memory_tombstone")
        assert inspect_quarantine_path(str(restored)) == marker

    # Clock crosses expiry while the attestation authority is running.
    advancing = SequenceClock(T_NOW, T_EXPIRES)
    authority = Recorder()
    with pytest.raises(RestoreMemoryRefused):
        merge_restored_memory_evidence(
            restored,
            marker=marker,
            principal=principal(),
            evidence=evidence,
            clock=advancing,
            authority=authority,
        )
    assert advancing.count == 2
    assert len(authority.calls) == 1
    assert_untouched()

    # Clock regresses during attestation.
    regressed = SequenceClock(T_NOW, T_NOW - timedelta(minutes=1))
    authority = Recorder()
    with pytest.raises(RestoreMemoryRefused):
        merge_restored_memory_evidence(
            restored,
            marker=marker,
            principal=principal(),
            evidence=evidence,
            clock=regressed,
            authority=authority,
        )
    assert regressed.count == 2
    assert len(authority.calls) == 1
    assert_untouched()

    # Already expired evidence is refused before the authority is consulted.
    authority = Recorder()
    with pytest.raises(RestoreMemoryRefused):
        merge_restored_memory_evidence(
            restored,
            marker=marker,
            principal=principal(),
            evidence=evidence,
            clock=FixedClock(T_EXPIRES),
            authority=authority,
        )
    assert authority.calls == []
    assert_untouched()

    # A mismatched durable marker is refused before the authority is consulted.
    altered_marker = RestoreQuarantineMarker(
        format_version=marker.format_version,
        provenance_sha256=marker.provenance_sha256,
        source_schema_version=marker.source_schema_version,
        marker_digest="0" * 64,
    )
    authority = Recorder()
    with pytest.raises(RestoreMemoryRefused):
        merge_restored_memory_evidence(
            restored,
            marker=altered_marker,
            principal=principal(),
            evidence=evidence,
            clock=FixedClock(T_NOW),
            authority=authority,
        )
    assert authority.calls == []
    assert_untouched()


async def test_malformed_attestation_and_authority_errors_do_not_leak_callback_data(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)

    class RawAuthority:
        def __init__(self, result: object) -> None:
            self.result = result
            self.calls = 0

        def attest(
            self,
            *,
            bundle_digest: str,
            marker: RestoreQuarantineMarker,
            scope: MemoryRestoreScope,
        ) -> Any:
            del bundle_digest, marker, scope
            self.calls += 1
            return self.result

    malformed_results: list[object] = [
        object(),
        "not-an-attestation",
        {"bundle_digest": "x"},
        RestoreMemoryAttestation(
            bundle_digest="a" * 64,
            marker_digest=marker.marker_digest,
            provenance_sha256=marker.provenance_sha256,
            owner_id=cast(Any, "not-a-uuid"),
            tenant_id=TENANT,
        ),
    ]
    for result in malformed_results:
        authority = RawAuthority(result)
        with pytest.raises(RestoreMemoryRefused) as info:
            _merge(restored, marker=marker, evidence=evidence, authority=authority)
        assert authority.calls == 1
        assert info.value.__cause__ is None
        assert _state(restored, memory_id) == "active"
        assert not _table_exists(restored, "yantra_restore_memory_merge")

    with pytest.raises(RestoreMemoryRefused) as errored:
        _merge(
            restored,
            marker=marker,
            evidence=evidence,
            authority=Recorder(raise_error=True),
        )
    assert errored.value.__cause__ is None
    assert errored.value.__suppress_context__ is True
    assert "authority failed" not in str(errored.value)
    assert _state(restored, memory_id) == "active"
    assert _count(restored, "memory_tombstone") == 0
    assert not _table_exists(restored, "yantra_restore_memory_merge")
    assert inspect_quarantine_path(str(restored)) == marker


async def test_empty_ledger_epoch_zero_first_merge_and_replay(tmp_path: Path) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    assert _count(restored, "memory_epoch") == 0
    evidence = _evidence_from_source(source, [], marker=marker, current_epoch=0)

    first = _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    assert first.changed is True
    assert first.first_merge is True
    assert first.tombstone_count == 0
    assert first.applied_count == 0
    assert first.epoch_before == 0
    assert first.epoch_after == 0
    assert _rows(
        restored,
        "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
        (str(OWNER), str(TENANT)),
    ) == [(0,)]
    assert inspect_quarantine_path(str(restored)) == marker

    updated_before = _rows(
        restored,
        "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
    )
    replay = _merge(
        restored,
        marker=marker,
        evidence=evidence,
        authority=Recorder(),
        clock_value=T_NOW + timedelta(minutes=5),
    )
    assert replay.changed is False
    assert replay.first_merge is False
    assert replay.tombstone_count == 0
    assert replay.epoch_before == 0
    assert replay.epoch_after == 0
    assert (
        _rows(
            restored,
            "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
        )
        == updated_before
    )
    assert _state(restored, memory_id) == "active"
    assert inspect_quarantine_path(str(restored)) == marker


# ---------------------------------------------------------------------------
# Exact replay drift and persisted identifier integrity
# ---------------------------------------------------------------------------


async def test_exact_replay_refuses_ledger_or_enforcement_drift(tmp_path: Path) -> None:
    cases: list[tuple[str, list[tuple[str, tuple[object, ...]]]]] = [
        (
            "missing-stored-tombstone",
            [
                (
                    "DELETE FROM memory_tombstone WHERE owner_id = ? AND tenant_id = ?",
                    (str(OWNER), str(TENANT)),
                )
            ],
        ),
        (
            "missing-applied-tombstone",
            [
                (
                    "DELETE FROM yantra_restore_memory_tombstone"
                    " WHERE owner_id = ? AND tenant_id = ?",
                    (str(OWNER), str(TENANT)),
                )
            ],
        ),
        (
            "missing-epoch",
            [
                (
                    "DELETE FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
                    (str(OWNER), str(TENANT)),
                )
            ],
        ),
    ]
    for name, statements in cases:
        directory = tmp_path / name
        directory.mkdir()
        memory_id = uuid4()
        source, restored, marker = await _build_restore(
            directory, [(principal(), memory_id, "release checklist")]
        )
        await _invalidate_on_source(source, memory_id)
        evidence = _evidence_from_source(source, [memory_id], marker=marker)
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
        for sql, params in statements:
            _execute(restored, sql, params)
        merge_before = _rows(
            restored,
            "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
        )
        with pytest.raises(RestoreMemoryConflict):
            _merge(
                restored,
                marker=marker,
                evidence=evidence,
                authority=Recorder(),
                clock_value=T_NOW + timedelta(minutes=5),
            )
        assert (
            _rows(
                restored,
                "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
            )
            == merge_before
        )
        assert inspect_quarantine_path(str(restored)) == marker

    revive_cases: list[tuple[str, str, tuple[object, ...]]] = [
        (
            "revived-record",
            "UPDATE memory_record SET state = 'active', tombstoned_at = NULL,"
            " tombstone_reason = NULL"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (str(OWNER), str(TENANT), ""),
        ),
        (
            "revived-embedding",
            "UPDATE memory_record SET embedding_ref = 'embedding-x',"
            " embedding_model = 'model-x'"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (str(OWNER), str(TENANT), ""),
        ),
        (
            "revived-content",
            "INSERT INTO memory_content"
            " (owner_id, tenant_id, memory_id, content_text, content_bytes, content_sha256)"
            " VALUES (?, ?, ?, 'revived content', 15, ?)",
            (str(OWNER), str(TENANT), "", "a" * 64),
        ),
        (
            "revived-keyword",
            "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token)"
            " VALUES (?, ?, ?, 'revived')",
            (str(OWNER), str(TENANT), ""),
        ),
    ]
    for name, sql, params in revive_cases:
        directory = tmp_path / name
        directory.mkdir()
        memory_id = uuid4()
        source, restored, marker = await _build_restore(
            directory, [(principal(), memory_id, "release checklist")]
        )
        await _invalidate_on_source(source, memory_id)
        evidence = _evidence_from_source(source, [memory_id], marker=marker)
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
        bound = tuple(str(memory_id) if value == "" else value for value in params)
        _execute(restored, sql, bound)
        merge_before = _rows(
            restored,
            "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
        )
        with pytest.raises(RestoreMemoryConflict):
            _merge(
                restored,
                marker=marker,
                evidence=evidence,
                authority=Recorder(),
                clock_value=T_NOW + timedelta(minutes=5),
            )
        assert (
            _rows(
                restored,
                "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
            )
            == merge_before
        )
        assert inspect_quarantine_path(str(restored)) == marker


async def test_duplicate_and_malformed_persisted_identifiers_are_refused(
    tmp_path: Path,
) -> None:
    cases: list[tuple[str, str, type[Exception]]] = [
        (
            "restored-normalized-duplicate",
            "INSERT INTO memory_tombstone"
            " (owner_id, tenant_id, memory_id, tombstoned_at, reason,"
            "  evidence_digest, source_epoch)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            RestoreMemoryRefused,
        ),
        (
            "restored-malformed-form",
            "UPDATE memory_tombstone SET memory_id = ? WHERE owner_id = ? AND tenant_id = ?",
            RestoreMemoryRefused,
        ),
        (
            "applied-normalized-duplicate",
            "INSERT INTO yantra_restore_memory_tombstone"
            " (owner_id, tenant_id, memory_id, tombstoned_at, reason, evidence_digest,"
            "  source_epoch, applied_at, merge_evidence_digest)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            RestoreMemoryConflict,
        ),
        (
            "applied-malformed-form",
            "UPDATE yantra_restore_memory_tombstone SET memory_id = ?"
            " WHERE owner_id = ? AND tenant_id = ?",
            RestoreMemoryConflict,
        ),
    ]
    for name, sql, expected in cases:
        directory = tmp_path / name
        directory.mkdir()
        memory_id = uuid4()
        source, restored, marker = await _build_restore(
            directory, [(principal(), memory_id, "release checklist")]
        )
        await _invalidate_on_source(source, memory_id)
        evidence = _evidence_from_source(source, [memory_id], marker=marker)
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
        digest = canonical_retained_memory_evidence_digest(evidence)
        alternate = str(memory_id).upper() if "duplicate" in name else "{" + str(memory_id) + "}"
        owner_text = str(OWNER)
        tenant_text = str(TENANT)
        if name == "restored-normalized-duplicate":
            bound = (
                owner_text,
                tenant_text,
                alternate,
                NOW.isoformat(),
                REASON,
                EVIDENCE,
                1,
            )
        elif name == "applied-normalized-duplicate":
            bound = (
                owner_text,
                tenant_text,
                alternate,
                NOW.isoformat(),
                REASON,
                EVIDENCE,
                1,
                T_NOW.isoformat(),
                digest,
            )
        else:
            bound = (alternate, owner_text, tenant_text)
        _execute(restored, sql, bound)
        merge_before = _rows(
            restored,
            "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
        )
        with pytest.raises(expected):
            _merge(
                restored,
                marker=marker,
                evidence=evidence,
                authority=Recorder(),
                clock_value=T_NOW + timedelta(minutes=5),
            )
        assert (
            _rows(
                restored,
                "SELECT updated_at, merged_at FROM yantra_restore_memory_merge",
            )
            == merge_before
        )
        assert inspect_quarantine_path(str(restored)) == marker


# ---------------------------------------------------------------------------
# Retained-memory deletion proof before authorized release
# ---------------------------------------------------------------------------


class ReleaseAuthority:
    """Host-owned release verdict over one exact inspected state."""

    def __init__(
        self,
        state: RestoreReleaseState,
        *,
        allow: bool = True,
        state_digest: str | None = None,
        valid_until: datetime = T_EXPIRES,
    ) -> None:
        self.state = state
        self.allow = allow
        self.state_digest = state.digest if state_digest is None else state_digest
        self.valid_until = valid_until
        self.calls = 0

    def attest(self, *, state: RestoreReleaseState) -> RestoreReleaseAttestation | None:
        del state
        self.calls += 1
        if not self.allow:
            return None
        return RestoreReleaseAttestation(
            marker_digest=self.state.marker.marker_digest,
            provenance_sha256=self.state.marker.provenance_sha256,
            inventory_digest=self.state.inventory.digest,
            state_digest=self.state_digest,
            run_ids=self.state.run_ids,
            artifact_ids=self.state.artifact_ids,
            enforced_tombstone_digests=self.state.tombstone_digests,
            valid_until=self.valid_until,
        )


def _release(
    restored: Path,
    *,
    marker: RestoreQuarantineMarker,
    state: RestoreReleaseState,
    evidence: RetainedMemoryEvidence | None = None,
    memory_authority: Any = "default",
    release_authority: Any = None,
    clock: Any = None,
    who: Principal | None = None,
) -> RestoreReleaseReport:
    if memory_authority == "default":
        authority_value = Recorder() if evidence is not None else None
    else:
        authority_value = memory_authority
    return release_restored_database(
        restored,
        marker=marker,
        principal=who or principal(),
        state_digest=state.digest,
        clock=clock if clock is not None else FixedClock(T_NOW),
        authority=(release_authority if release_authority is not None else ReleaseAuthority(state)),
        memory_evidence=evidence,
        memory_authority=authority_value,
    )


def _release_rows(path: Path) -> list[tuple[Any, ...]]:
    if not _table_exists(path, "yantra_restore_release"):
        return []
    return _rows(path, "SELECT owner_id, tenant_id, state_digest FROM yantra_restore_release")


async def test_memory_bearing_restore_denies_release_before_reconciliation(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)
    state = inspect_restore_release_state(restored)
    assert state.memory_scope == MemoryRestoreScope(owner_id=OWNER, tenant_id=TENANT)
    assert state.memory_evidence_digest is None
    assert state.memory_tombstone_count == 0

    with pytest.raises(RestoreReleaseRefused, match="current deletion evidence"):
        _release(restored, marker=marker, state=state)
    with pytest.raises(RestoreReleaseRefused, match="durable reconciliation merge"):
        _release(restored, marker=marker, state=state, evidence=evidence)

    assert _state(restored, memory_id) == "active"
    assert _release_rows(restored) == []
    assert inspect_quarantine_path(str(restored)) == marker


async def test_memory_bearing_restore_releases_only_with_exact_trusted_proof(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)
    _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    state = inspect_restore_release_state(restored)
    assert state.memory_scope == MemoryRestoreScope(owner_id=OWNER, tenant_id=TENANT)
    assert state.memory_evidence_digest == canonical_retained_memory_evidence_digest(evidence)
    assert state.memory_tombstone_count == 1

    report = _release(restored, marker=marker, state=state, evidence=evidence)

    assert report.marker_digest == marker.marker_digest
    assert inspect_quarantine_path(str(restored)) is None
    assert len(_release_rows(restored)) == 1
    assert _state(restored, memory_id) == "tombstoned"
    assert _count(restored, "memory_content") == 0
    assert _count(restored, "memory_keyword") == 0
    assert _count(restored, "memory_tombstone") == 1
    assert _count(restored, "yantra_restore_memory_tombstone") == 1
    assert _count(restored, "yantra_restore_memory_merge") == 1

    # The released store reopens normally and keeps the audit rows.
    async with _opened(restored):
        pass
    assert _state(restored, memory_id) == "tombstoned"
    assert _count(restored, "memory_tombstone") == 1


async def test_memory_bearing_release_denies_wrong_scope_and_missing_authority(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)
    _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    state = inspect_restore_release_state(restored)

    with pytest.raises(RestoreReleaseRefused, match="host-owned memory authority"):
        _release(restored, marker=marker, state=state, evidence=evidence, memory_authority=None)
    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            memory_authority=Recorder(allow=False),
        )
    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            memory_authority=Recorder(raise_error=True),
        )
    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            memory_authority=Recorder(owner=OTHER_OWNER),
        )
    with pytest.raises(RestoreReleaseRefused, match="outside the authenticated"):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            who=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        )
    foreign_evidence = RetainedMemoryEvidence(
        provenance_sha256=marker.provenance_sha256,
        scope=MemoryRestoreScope(owner_id=OTHER_OWNER, tenant_id=OTHER_TENANT),
        current_epoch=evidence.current_epoch,
        tombstones=evidence.tombstones,
        generated_at=T_GENERATED,
        expires_at=T_EXPIRES,
    )
    with pytest.raises(RestoreReleaseRefused, match="outside the authenticated"):
        _release(restored, marker=marker, state=state, evidence=foreign_evidence)

    assert _release_rows(restored) == []
    assert inspect_quarantine_path(str(restored)) == marker


async def test_memory_bearing_release_denies_stale_evidence_and_expired_authority(
    tmp_path: Path,
) -> None:
    memory_id = uuid4()
    source, restored, marker = await _build_restore(
        tmp_path, [(principal(), memory_id, "release checklist")]
    )
    await _invalidate_on_source(source, memory_id)
    evidence = _evidence_from_source(source, [memory_id], marker=marker)
    _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    state = inspect_restore_release_state(restored)

    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            clock=FixedClock(T_EXPIRES),
        )
    # Expiry crossed during the attestation callbacks.
    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            clock=SequenceClock(T_NOW, T_EXPIRES),
        )
    with pytest.raises(RestoreReleaseRefused):
        _release(
            restored,
            marker=marker,
            state=state,
            evidence=evidence,
            release_authority=ReleaseAuthority(state, valid_until=T_NOW),
        )

    assert _release_rows(restored) == []
    assert inspect_quarantine_path(str(restored)) == marker


async def test_memory_bearing_release_denies_newer_deletion_ledger_or_revived_payload(
    tmp_path: Path,
) -> None:
    # A newer trusted ledger than the durable merge cannot release or auto-merge.
    first_id = uuid4()
    second_id = uuid4()
    newer_dir = tmp_path / "newer"
    newer_dir.mkdir()
    source, restored, marker = await _build_restore(
        newer_dir,
        [
            (principal(), first_id, "release checklist"),
            (principal(), second_id, "release checklist"),
        ],
    )
    await _invalidate_on_source(source, first_id)
    first_evidence = _evidence_from_source(source, [first_id], marker=marker)
    _merge(restored, marker=marker, evidence=first_evidence, authority=Recorder())
    await _invalidate_on_source(source, second_id, evidence=EVIDENCE_B)
    newer_evidence = _evidence_from_source(source, [first_id, second_id], marker=marker)
    state = inspect_restore_release_state(restored)
    with pytest.raises(RestoreReleaseConflict):
        _release(restored, marker=marker, state=state, evidence=newer_evidence)
    assert _state(restored, second_id) == "active"
    assert _count(restored, "memory_tombstone") == 1
    assert _release_rows(restored) == []
    assert inspect_quarantine_path(str(restored)) == marker

    cases: list[tuple[str, str, tuple[object, ...]]] = [
        (
            "revived-record",
            "UPDATE memory_record SET state = 'active', tombstoned_at = NULL,"
            " tombstone_reason = NULL"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (str(OWNER), str(TENANT), ""),
        ),
        (
            "revived-embedding",
            "UPDATE memory_record SET embedding_ref = 'embedding-x',"
            " embedding_model = 'model-x'"
            " WHERE owner_id = ? AND tenant_id = ? AND memory_id = ?",
            (str(OWNER), str(TENANT), ""),
        ),
        (
            "revived-content",
            "INSERT INTO memory_content"
            " (owner_id, tenant_id, memory_id, content_text, content_bytes, content_sha256)"
            " VALUES (?, ?, ?, 'revived content', 15, ?)",
            (str(OWNER), str(TENANT), "", "a" * 64),
        ),
        (
            "revived-keyword",
            "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token)"
            " VALUES (?, ?, ?, 'revived')",
            (str(OWNER), str(TENANT), ""),
        ),
    ]
    for name, sql, params in cases:
        directory = tmp_path / name
        directory.mkdir()
        memory_id = uuid4()
        source, restored, marker = await _build_restore(
            directory, [(principal(), memory_id, "release checklist")]
        )
        await _invalidate_on_source(source, memory_id)
        evidence = _evidence_from_source(source, [memory_id], marker=marker)
        _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
        bound = tuple(str(memory_id) if value == "" else value for value in params)
        _execute(restored, sql, bound)
        state = inspect_restore_release_state(restored)
        with pytest.raises(RestoreReleaseConflict):
            _release(restored, marker=marker, state=state, evidence=evidence)
        assert _count(restored, "yantra_restore_memory_merge") == 1
        assert _release_rows(restored) == []
        assert inspect_quarantine_path(str(restored)) == marker


async def test_memory_bearing_release_denies_multiple_scopes_in_restore(
    tmp_path: Path,
) -> None:
    own_id = uuid4()
    other_id = uuid4()
    other = principal(owner=OTHER_OWNER, tenant=OTHER_TENANT)
    source, restored, marker = await _build_restore(
        tmp_path,
        [
            (principal(), own_id, "release checklist"),
            (other, other_id, "release checklist"),
        ],
    )
    await _invalidate_on_source(source, own_id)
    evidence = _evidence_from_source(source, [own_id], marker=marker)
    _merge(restored, marker=marker, evidence=evidence, authority=Recorder())
    with pytest.raises(RestoreReleaseRefused, match="more than one owner/tenant scope"):
        inspect_restore_release_state(restored)
    assert inspect_quarantine_path(str(restored)) == marker
