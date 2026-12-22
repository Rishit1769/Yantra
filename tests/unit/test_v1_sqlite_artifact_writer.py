"""Real-writer SQLite artifact publication, metadata and read-lease integration.

These tests exercise the reviewed artifact primitives through the real
single-writer SQLite adapter, not a bare connection and not an in-memory store:

* migration 4 is additive and checksummed; migrations 1-3 keep their frozen
  checksums and a v3 database upgrades with a verified pre-migration snapshot;
* publication stages, validates and flushes bytes before one ordinary writer
  command commits the owner/tenant-scoped metadata row, so staged bytes stay
  invisible until that commit;
* exact replay reuses the originally committed registration time, while changed
  lineage is a conflict;
* existing bytes are re-proved before deduplication: missing content is staged
  again and changed content fails closed;
* publication, tombstone, lease issue and lease release all run through the same
  bounded writer lane, and metadata/leases survive a reopen;
* artifacts are owner- and tenant-scoped, and the surface fails closed when the
  host did not bind an artifact root and a trusted clock.

Every fixture is a temporary local database and a private artifact root under
``tmp_path``. No production store, path or database is touched, and no bytes are
unlinked by the adapter.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

import yantra.storage.sqlite as sqlite_module
import yantra.storage.sqlite_artifacts as sqlite_artifacts
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_bytes import ArtifactByteConflictError
from yantra.storage.artifact_leases import (
    ArtifactLeaseNotFound,
    ArtifactLeaseState,
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataConflict,
    ArtifactMetadataDenied,
    ArtifactMetadataNotFound,
    ArtifactMetadataState,
    ArtifactTombstoneReason,
)
from yantra.storage.disk_reserve import (
    DEFAULT_RESERVE_FILENAME,
    DiskReservePolicy,
    SpaceSample,
)
from yantra.storage.sqlite import SQLiteDiskReserveError, SQLiteReserveConfig, SQLiteStorage
from yantra.storage.sqlite_artifacts import ArtifactStoreUnavailableError
from yantra.storage.sqlite_effect_schema import MIGRATION_3_STATEMENTS

SAMPLE = b"yantra sqlite artifact writer fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c1")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
LATER = REGISTERED_AT + timedelta(minutes=10)

# Frozen checksums of the migrations this repository has ever shipped. Hard-coding
# them proves an applied migration body is never silently rewritten: a v4
# database must still record the exact v1-v3 checksums it applied.
V1_CHECKSUM = "2debc76c585816f302de265ab2f999c33a5974e06284ee727f44a7f3556bb517"
V2_CHECKSUM = "a986b58317355966adedf475336c2dcb8b5fd5d15f1bec4e60b59217b4949422"
V3_CHECKSUM = "0b10e589a0d6e859a16d41acbe1a963ad3c602073764bf9d9d829c653de50647"
V4_CHECKSUM = "b10dde88dd8871fc213376127aac0c4a4ee77c9037076a14c0d8539b36a5e39a"
V5_CHECKSUM = "95b6c4c185f2f3101604aca39f43bf0a8af7a3f23a7b93444034c49794d7c88f"
V6_CHECKSUM = "beda2d2480e7bb8500c3113bdf81ab14166d7f453104c408042f18be6d97f8a4"

ARTIFACT_TABLES = {"artifact_metadata", "artifact_leases"}

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 8 * MIB
ORDINARY_DEMAND = 1 * MIB
CRITICAL_DEMAND = 1 * MIB
# With the reserve present, admission needs demand + margin + reserve. A 3.5 MiB
# free pool therefore admits the 1 MiB ordinary demand (3 MiB) and a small
# payload, but not 1 MiB + a 2 MiB blob (5 MiB).
POOL = 4 * MIB + MIB // 2


def _policy() -> DiskReservePolicy:
    return DiskReservePolicy(
        reserve_bytes=RESERVE,
        safety_margin_bytes=MARGIN,
        write_chunk_bytes=CHUNK,
        max_demand_bytes=MAX_DEMAND,
    )


class VolumeModelProbe:
    """Simulate a volume where the reserve file occupies its allocated bytes."""

    def __init__(self, directory: Path, *, pool: int) -> None:
        self.directory = directory
        self.pool = pool

    def __call__(self, path: str) -> SpaceSample:
        del path
        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = self.pool - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def _reserve_config(directory: Path, probe: VolumeModelProbe) -> SQLiteReserveConfig:
    return SQLiteReserveConfig(
        directory=directory,
        policy=_policy(),
        probe=probe,
        ordinary_demand_bytes=ORDINARY_DEMAND,
        critical_demand_bytes=CRITICAL_DEMAND,
    )


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def lineage(**overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "source_kind": SourceKind.LOCAL,
        "source_ref": "artifact-source",
        "source_version": "v1",
        "classification": Classification.USER_PRIVATE,
        "provider_policy_version": 1,
        "purposes": ("artifact.store",),
        "destinations": ("local",),
        "content_digest": None,
        "deletion_dependency_ids": (),
    }
    values.update(overrides)
    return Lineage.model_validate(values)


class FixedClock:
    """Host-owned trusted clock; tests move ``now`` explicitly."""

    def __init__(self, value: datetime = REGISTERED_AT) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


def _private_root(tmp_path: Path) -> Path:
    root = tmp_path / "artifact-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    return root


@asynccontextmanager
async def _opened(
    path: Path,
    *,
    root: Path | None,
    clock: FixedClock | None,
    who: Principal | None = None,
    reserve: SQLiteReserveConfig | None = None,
) -> AsyncGenerator[SQLiteStorage]:
    storage = await SQLiteStorage.open(
        path,
        principal=who or principal(),
        artifact_root=root,
        artifact_clock=clock,
        emergency_reserve=reserve,
    )
    try:
        yield storage
    finally:
        await storage.close()


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
        return [(int(version), str(checksum)) for version, checksum in rows]
    finally:
        connection.close()


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        connection.close()


def _write_v3_database(path: Path) -> None:
    """Create a valid v1+v2+v3 ledger database using only frozen statements."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN EXCLUSIVE")
        for statement in sqlite_module._SCHEMA_STATEMENTS:
            connection.execute(statement)
        for statement in sqlite_module._MIGRATION_2_STATEMENTS:
            connection.execute(statement)
        for statement in MIGRATION_3_STATEMENTS:
            connection.execute(statement)
        for version, checksum in ((1, V1_CHECKSUM), (2, V2_CHECKSUM), (3, V3_CHECKSUM)):
            connection.execute(
                "INSERT INTO yantra_schema_migration (version, checksum, applied_at)"
                " VALUES (?, ?, ?)",
                (version, checksum, datetime.now(UTC).isoformat()),
            )
        connection.execute("COMMIT")
    finally:
        connection.close()


def _blob_path(root: Path, digest: str = SAMPLE_DIGEST) -> Path:
    return root / "artifacts" / digest[:2] / digest


# ---------------------------------------------------------------------------
# Migration 4: additive, checksummed and preserved over a v3 upgrade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fresh_database_applies_the_frozen_artifact_migration(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    root = _private_root(tmp_path)
    async with _opened(path, root=root, clock=FixedClock()) as storage:
        assert storage.guarantees.schema_version == 7
        assert storage.artifacts.enabled is True

    assert sqlite_module._SCHEMA_CHECKSUM == V1_CHECKSUM
    assert sqlite_module._MIGRATION_2_CHECKSUM == V2_CHECKSUM
    assert sqlite_module._MIGRATION_3_CHECKSUM == V3_CHECKSUM
    assert sqlite_module._MIGRATION_4_CHECKSUM == V4_CHECKSUM
    assert sqlite_module._MIGRATION_5_CHECKSUM == V5_CHECKSUM
    assert sqlite_module._MIGRATION_6_CHECKSUM == V6_CHECKSUM
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
        (4, V4_CHECKSUM),
        (5, V5_CHECKSUM),
        (6, V6_CHECKSUM),
        (7, sqlite_module._MIGRATION_7_CHECKSUM),
    ]
    assert ARTIFACT_TABLES <= _tables(path)

    # Reopening an already current ledger is not a migration.
    async with _opened(path, root=root, clock=FixedClock()) as reopened:
        assert reopened.guarantees.schema_version == 7
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
        (4, V4_CHECKSUM),
        (5, V5_CHECKSUM),
        (6, V6_CHECKSUM),
        (7, sqlite_module._MIGRATION_7_CHECKSUM),
    ]
    assert sorted(tmp_path.glob("*.pre-migration-v6-*.bak")) == []


@pytest.mark.asyncio
async def test_v3_database_upgrades_additively_with_a_pre_migration_backup(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v3.db"
    root = _private_root(tmp_path)
    _write_v3_database(path)
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
    ]
    assert ARTIFACT_TABLES.isdisjoint(_tables(path))

    async with _opened(path, root=root, clock=FixedClock()) as storage:
        assert storage.guarantees.schema_version == 7

    snapshots = sorted(tmp_path.glob("*.pre-migration-v3-*.bak"))
    assert len(snapshots) == 1
    from yantra.storage.sqlite_backup import verify_snapshot

    report = verify_snapshot(snapshots[0], expected_schema_version=3)
    assert report.ok is True
    assert report.schema_version == 3
    assert ARTIFACT_TABLES.isdisjoint(_tables(snapshots[0]))
    assert _ledger(snapshots[0]) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
    ]
    assert _ledger(path) == [
        (1, V1_CHECKSUM),
        (2, V2_CHECKSUM),
        (3, V3_CHECKSUM),
        (4, V4_CHECKSUM),
        (5, V5_CHECKSUM),
        (6, V6_CHECKSUM),
        (7, sqlite_module._MIGRATION_7_CHECKSUM),
    ]
    assert ARTIFACT_TABLES <= _tables(path)


# ---------------------------------------------------------------------------
# Publication: staged bytes stay invisible until the metadata commit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publication_commits_scope_and_returns_typed_evidence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "publish.db"
    root = _private_root(tmp_path)
    async with _opened(path, root=root, clock=FixedClock()) as storage:
        published = await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        assert published.digest == SAMPLE_DIGEST
        assert published.size_bytes == len(SAMPLE)
        assert published.version == 1
        assert published.created is True
        assert published.deduplicated is False
        assert published.owner_id == OWNER
        assert published.tenant_id == TENANT
        assert _blob_path(root).read_bytes() == SAMPLE

        record = await storage.artifacts.get_artifact(ARTIFACT)
        assert record.state is ArtifactMetadataState.ACTIVE
        assert record.version == 1
        assert record.registered_at == REGISTERED_AT


@pytest.mark.asyncio
async def test_staged_bytes_are_invisible_until_the_metadata_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "invisible.db"
    root = _private_root(tmp_path)
    clock = FixedClock()

    def _fail(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("simulated metadata commit failure")

    async with _opened(path, root=root, clock=clock) as storage:
        original = sqlite_artifacts.register_artifact_metadata
        monkeypatch.setattr(sqlite_artifacts, "register_artifact_metadata", _fail)
        try:
            with pytest.raises(RuntimeError, match="simulated metadata commit failure"):
                await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        finally:
            monkeypatch.setattr(sqlite_artifacts, "register_artifact_metadata", original)

        # Bytes are durable on disk, but no metadata row exists, so the artifact
        # is invisible through every read surface.
        assert _blob_path(root).read_bytes() == SAMPLE
        with pytest.raises(ArtifactMetadataNotFound):
            await storage.artifacts.get_artifact(ARTIFACT)

        # A later publication reuses those bytes and then commits metadata.
        committed = await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        assert committed.created is True
        assert committed.deduplicated is True
        assert (await storage.artifacts.get_artifact(ARTIFACT)).version == 1


# ---------------------------------------------------------------------------
# Replay: exact evidence reuses the original registration time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exact_replay_reuses_canonical_evidence_and_rejects_changes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "replay.db"
    root = _private_root(tmp_path)
    clock = FixedClock()
    async with _opened(path, root=root, clock=clock) as storage:
        first = await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        assert first.created is True
        assert first.registered_at == REGISTERED_AT

        # Time moves on, the same bytes and lineage are published again: the
        # commit reuses the originally committed registration time.
        clock.value = LATER
        second = await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        assert second.created is False
        assert second.deduplicated is True
        assert second.registered_at == REGISTERED_AT
        assert second.evidence_digest == first.evidence_digest
        assert (await storage.artifacts.get_artifact(ARTIFACT)).version == 1

        # Different lineage for the same artifact id is a conflict, not a replay.
        with pytest.raises(ArtifactMetadataConflict):
            await storage.artifacts.publish(
                SAMPLE,
                artifact_id=ARTIFACT,
                lineage=lineage(source_ref="other-source"),
            )

        # The failed publish changed nothing.
        assert (await storage.artifacts.get_artifact(ARTIFACT)).evidence_digest == (
            first.evidence_digest
        )


# ---------------------------------------------------------------------------
# Existing bytes are re-proved before deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_content_is_restaged_and_changed_content_fails_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "content.db"
    root = _private_root(tmp_path)
    async with _opened(path, root=root, clock=FixedClock()) as storage:
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())

        # Metadata does not assert availability: removing the bytes leaves the
        # active row readable but unproven.
        blob = _blob_path(root)
        blob.unlink()
        assert (await storage.artifacts.get_artifact(ARTIFACT)).state is (
            ArtifactMetadataState.ACTIVE
        )

        # Re-publishing finds no bytes, stages them again and proves replay.
        restaged = await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        assert restaged.created is False
        assert restaged.deduplicated is False
        assert blob.read_bytes() == SAMPLE

        # Bytes that do not hash to their content address are refused, never
        # mistaken for a valid duplicate.
        os.chmod(blob, 0o600)
        blob.write_bytes(b"X" * len(SAMPLE))
        with pytest.raises(ArtifactByteConflictError):
            await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())


# ---------------------------------------------------------------------------
# Tenancy and ownership scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_surface_is_owner_and_tenant_scoped(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    root = _private_root(tmp_path)
    async with _opened(path, root=root, clock=FixedClock()) as storage:
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=timedelta(minutes=5)
        )

    # The same owner under a different tenant sees nothing, through metadata or
    # leases, and cannot release the foreign lease.
    async with _opened(
        path, root=root, clock=FixedClock(), who=principal(tenant=OTHER_TENANT)
    ) as other_tenant:
        with pytest.raises(ArtifactMetadataNotFound):
            await other_tenant.artifacts.get_artifact(ARTIFACT)
        with pytest.raises(ArtifactMetadataNotFound):
            await other_tenant.artifacts.acquire_lease(
                artifact_id=ARTIFACT,
                expected_version=1,
                lifetime=timedelta(minutes=5),
            )
        with pytest.raises(ArtifactLeaseNotFound):
            await other_tenant.artifacts.get_lease(lease.lease_id)
        with pytest.raises(ArtifactLeaseNotFound):
            await other_tenant.artifacts.release_lease(lease_id=lease.lease_id)

    # A different owner cannot publish a lineage it does not own.
    async with _opened(
        path, root=root, clock=FixedClock(), who=principal(owner=OTHER_OWNER)
    ) as other_owner:
        with pytest.raises(ArtifactMetadataDenied):
            await other_owner.artifacts.publish(
                b"other bytes", artifact_id=UUID(int=99), lineage=lineage()
            )


# ---------------------------------------------------------------------------
# Tombstone and lease ordering through the shared writer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tombstone_revokes_access_and_an_active_lease_stays_evidence(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tombstone.db"
    root = _private_root(tmp_path)
    clock = FixedClock()
    async with _opened(path, root=root, clock=clock) as storage:
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=timedelta(minutes=5)
        )
        assert lease.state is ArtifactLeaseState.LIVE
        assert lease.digest == SAMPLE_DIGEST
        assert lease.artifact_version == 1

        clock.value = LATER
        tombstoned = await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        assert tombstoned.version == 2
        assert tombstoned.tombstoned_at == LATER

        # Access is revoked immediately; bytes and both evidence rows remain.
        with pytest.raises(ArtifactMetadataNotFound):
            await storage.artifacts.get_artifact(ARTIFACT)
        with pytest.raises(ArtifactMetadataNotFound):
            await storage.artifacts.acquire_lease(
                artifact_id=ARTIFACT,
                expected_version=2,
                lifetime=timedelta(minutes=5),
            )
        assert _blob_path(root).read_bytes() == SAMPLE
        retained = await storage.artifacts.get_lease(lease.lease_id)
        assert retained.state is ArtifactLeaseState.LIVE

        # A tombstoned artifact can never be revived.
        with pytest.raises(ArtifactMetadataConflict):
            await storage.artifacts.tombstone(
                artifact_id=ARTIFACT,
                expected_version=2,
                reason=ArtifactTombstoneReason.USER_DELETED,
            )
        with pytest.raises(ArtifactMetadataConflict):
            await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())

        # Release runs through the same writer and is idempotent.
        clock.value = LATER + timedelta(minutes=1)
        released = await storage.artifacts.release_lease(lease_id=lease.lease_id)
        assert released.state is ArtifactLeaseState.RELEASED
        again = await storage.artifacts.release_lease(lease_id=lease.lease_id)
        assert again == released

    # Reopen: the tombstone and released lease are committed evidence.
    async with _opened(path, root=root, clock=FixedClock(), who=principal()) as reopened:
        with pytest.raises(ArtifactMetadataNotFound):
            await reopened.artifacts.get_artifact(ARTIFACT)
        persisted = await reopened.artifacts.get_lease(lease.lease_id)
        assert persisted.state is ArtifactLeaseState.RELEASED
        assert persisted.released_at == LATER + timedelta(minutes=1)


@pytest.mark.asyncio
async def test_lease_release_before_tombstone_is_ordered(tmp_path: Path) -> None:
    path = tmp_path / "order.db"
    root = _private_root(tmp_path)
    clock = FixedClock()
    async with _opened(path, root=root, clock=clock) as storage:
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=timedelta(minutes=5)
        )
        clock.value = LATER
        released = await storage.artifacts.release_lease(lease_id=lease.lease_id)
        assert released.state is ArtifactLeaseState.RELEASED

        # Re-release is idempotent and returns the recorded evidence unchanged,
        # even after time has moved on.
        clock.value = LATER + timedelta(minutes=5)
        assert await storage.artifacts.release_lease(lease_id=lease.lease_id) == released

        tombstoned = await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.RETENTION_EXPIRED,
        )
        assert tombstoned.version == 2


# ---------------------------------------------------------------------------
# Enablement: the surface fails closed without a host-bound root and clock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_artifact_surface_fails_closed_without_host_enablement(
    tmp_path: Path,
) -> None:
    path = tmp_path / "disabled.db"
    async with _opened(path, root=None, clock=None) as storage:
        assert storage.artifacts.enabled is False
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.tombstone(
                artifact_id=ARTIFACT,
                expected_version=1,
                reason=ArtifactTombstoneReason.USER_DELETED,
            )
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.acquire_lease(
                artifact_id=ARTIFACT,
                expected_version=1,
                lifetime=timedelta(minutes=5),
            )

    # The ordinary data surface still migrated to the current schema without
    # artifact enablement.
    assert _ledger(path)[-1] == (7, sqlite_module._MIGRATION_7_CHECKSUM)
    assert ARTIFACT_TABLES <= _tables(path)


@pytest.mark.asyncio
async def test_a_root_without_a_trusted_clock_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "no-clock.db"
    root = _private_root(tmp_path)
    async with _opened(path, root=root, clock=None) as storage:
        assert storage.artifacts.enabled is False
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
    # Partial configuration must create no blob and no staging entry.
    assert not _blob_path(root).exists()
    assert list((root / ".staging").iterdir()) == []


# ---------------------------------------------------------------------------
# Admission: the payload is charged with the ordinary DB/WAL growth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reserve_admission_includes_the_payload_and_stages_nothing_on_refusal(
    tmp_path: Path,
) -> None:
    path = tmp_path / "reserve.db"
    root = _private_root(tmp_path)
    probe = VolumeModelProbe(tmp_path, pool=POOL)
    small_id = UUID("00000000-0000-4000-8000-0000000000e1")
    big_id = UUID("00000000-0000-4000-8000-0000000000e2")
    small = b"admitted artifact" * 64
    big = b"B" * (2 * MIB)
    big_digest = hashlib.sha256(big).hexdigest()

    async with _opened(
        path, root=root, clock=FixedClock(), reserve=_reserve_config(tmp_path, probe)
    ) as storage:
        diagnostics = storage.emergency_reserve_diagnostics()
        assert diagnostics.configured is True
        assert diagnostics.ordinary_demand_bytes == ORDINARY_DEMAND

        # The ordinary DB/WAL demand (1 MiB) plus a small payload fits the pool.
        healthy = await storage.artifacts.publish(small, artifact_id=small_id, lineage=lineage())
        assert healthy.created is True
        assert _blob_path(root, healthy.digest).read_bytes() == small
        assert storage.emergency_reserve_diagnostics().free_bytes == POOL - RESERVE

        # The same ordinary demand plus a 2 MiB blob does not fit, and refusal
        # happens before any physical payload appears.
        with pytest.raises(SQLiteDiskReserveError):
            await storage.artifacts.publish(big, artifact_id=big_id, lineage=lineage())
        assert not _blob_path(root, big_digest).exists()
        assert list((root / "artifacts").glob("*/" + big_digest)) == []
        assert list((root / ".staging").iterdir()) == []

        # The refused artifact left no metadata row.
        with pytest.raises(ArtifactMetadataNotFound):
            await storage.artifacts.get_artifact(big_id)

        # The healthy fixture still works after the refusal.
        replay = await storage.artifacts.publish(small, artifact_id=small_id, lineage=lineage())
        assert replay.created is False
        assert replay.deduplicated is True
