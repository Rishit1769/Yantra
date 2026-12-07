"""Bounded artifact sweep over a real temporary SQLite writer and artifact root.

Every fixture is a disposable local database and a private root under
``tmp_path`` with real staged bytes. The tests prove:

* eligible old tombstones and old metadata-free orphans are physically
  removed while the durable tombstone rows stay;
* a newer orphan, an active duplicate, a live cross-owner lease and an
  unresolved deletion dependency all block physical deletion;
* non-conforming entries (symlink, side file, unknown partition name) are
  deferred and never removed;
* a replaced root or a non-regular node refuses the sweep;
* a missing blob is reported as already absent, and repeated sweeps are
  idempotent;
* the batch limit bounds each call; failure paths leave the conservative
  pending state intact.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

import yantra.storage.artifact_bytes as artifact_bytes
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_bytes import (
    ArtifactByteChangedError,
    ArtifactByteStager,
    ArtifactByteSweeper,
)
from yantra.storage.artifact_cleanup import ArtifactSweepReport
from yantra.storage.artifact_metadata import (
    ArtifactMetadataNotFound,
    ArtifactTombstoneReason,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_artifacts import ArtifactStoreUnavailableError

SAMPLE = b"yantra artifact sweep fixture bytes"
ORPHAN = b"yantra artifact sweep orphan payload"
ORPHAN_TWO = b"yantra artifact sweep orphan payload two"
ORPHAN_THREE = b"yantra artifact sweep orphan payload three"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c1")
ARTIFACT_TWO = UUID("00000000-0000-4000-8000-0000000000c2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
GRACE = timedelta(hours=1)


def principal(*, owner: UUID = OWNER, tenant: UUID = TENANT) -> Principal:
    return Principal(
        owner_id=owner,
        tenant_id=tenant,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def lineage(
    *,
    owner: UUID = OWNER,
    dependencies: tuple[str, ...] = (),
) -> Lineage:
    return Lineage.model_validate(
        {
            "owner_id": owner,
            "source_kind": SourceKind.LOCAL,
            "source_ref": "artifact-source",
            "source_version": "v1",
            "classification": Classification.USER_PRIVATE,
            "provider_policy_version": 1,
            "purposes": ("artifact.store",),
            "destinations": ("local",),
            "content_digest": None,
            "deletion_dependency_ids": dependencies,
        }
    )


class MutableClock:
    """Host-owned trusted clock the tests move explicitly."""

    def __init__(self, value: datetime = REGISTERED_AT) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


def _private_root(path: Path) -> Path:
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


def _blob(root: Path, digest: str = SAMPLE_DIGEST) -> Path:
    return root / "artifacts" / digest[:2] / digest


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _stage_orphan(root: Path, payload: bytes) -> Path:
    digest = _digest(payload)
    with ArtifactByteStager.open(root) as stager:
        stager.stage(payload, expected_digest=digest, expected_size=len(payload))
    return _blob(root, digest)


def _age(path: Path, at: datetime) -> None:
    stamp = at.timestamp()
    os.utime(path, (stamp, stamp))


@asynccontextmanager
async def _opened(
    tmp_path: Path,
) -> AsyncGenerator[tuple[SQLiteStorage, Path, MutableClock]]:
    root = _private_root(tmp_path / "artifact-root")
    clock = MutableClock()
    storage = await SQLiteStorage.open(
        tmp_path / "artifacts.db",
        principal=principal(),
        artifact_root=root,
        artifact_clock=clock,
    )
    try:
        yield storage, root, clock
    finally:
        await storage.close()


async def _sweep(
    storage: SQLiteStorage,
    root: Path,
    clock: MutableClock,
    *,
    now: datetime,
    grace: timedelta = GRACE,
    limit: int = 16,
) -> ArtifactSweepReport:
    clock.value = now
    with ArtifactByteSweeper.open(root) as sweeper:
        store = storage.artifacts.bind_sweep(sweeper=sweeper)
        return await store.sweep(orphan_grace=grace, limit=limit)


def _metadata_rows(path: Path, digest: str = SAMPLE_DIGEST) -> list[tuple[str, int]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT state, version FROM artifact_metadata WHERE digest = ?", (digest,)
        ).fetchall()
        return [(str(state), int(version)) for state, version in rows]
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Eligibility: old content is reclaimed, newer content survives.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_old_metadata_free_orphan_is_removed(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        blob = _stage_orphan(root, ORPHAN)
        _age(blob, REGISTERED_AT - timedelta(hours=2))

        report = await _sweep(storage, root, clock, now=REGISTERED_AT)

        assert report.removed_orphans == 1
        assert report.removed_tombstoned == 0
        assert report.already_absent == 0
        assert not blob.exists()
        assert len(report.evidence_digest) == 64


@pytest.mark.asyncio
async def test_newer_orphan_survives_the_grace_period(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        blob = _stage_orphan(root, ORPHAN)
        _age(blob, REGISTERED_AT - timedelta(minutes=1))

        report = await _sweep(storage, root, clock, now=REGISTERED_AT)

        assert report.removed_orphans == 0
        assert report.retained >= 1
        assert blob.exists()


@pytest.mark.asyncio
async def test_eligible_tombstone_blob_is_removed_and_tombstone_is_retained(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        blob = _blob(root)
        assert blob.exists()

        report = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(hours=2))

        assert report.removed_tombstoned == 1
        assert report.removed_orphans == 0
        assert not blob.exists()
        assert _metadata_rows(tmp_path / "artifacts.db") == [("tombstoned", 2)]
        with pytest.raises(ArtifactMetadataNotFound):
            await storage.artifacts.get_artifact(ARTIFACT)


@pytest.mark.asyncio
async def test_active_duplicate_from_another_owner_prevents_deletion(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        other = storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT))
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await other.artifacts.publish(
            SAMPLE, artifact_id=ARTIFACT, lineage=lineage(owner=OTHER_OWNER)
        )
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )

        report = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(hours=2))

        assert report.removed_tombstoned == 0
        assert report.retained >= 1
        assert _blob(root).exists()
        assert sorted(_metadata_rows(tmp_path / "artifacts.db")) == [
            ("active", 1),
            ("tombstoned", 2),
        ]


@pytest.mark.asyncio
async def test_live_cross_owner_lease_prevents_deletion(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        other = storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT))
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await other.artifacts.publish(
            SAMPLE, artifact_id=ARTIFACT, lineage=lineage(owner=OTHER_OWNER)
        )
        await other.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=timedelta(minutes=5)
        )
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        await other.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )

        report = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(minutes=2))

        assert report.removed_tombstoned == 0
        assert report.retained >= 1
        assert _blob(root).exists()


@pytest.mark.asyncio
async def test_unresolved_dependency_blocks_deletion(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(
            SAMPLE,
            artifact_id=ARTIFACT,
            lineage=lineage(dependencies=("dep-1",)),
        )
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )

        report = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(hours=2))

        assert report.removed_tombstoned == 0
        assert report.retained >= 1
        assert _blob(root).exists()


# ---------------------------------------------------------------------------
# Layout and tampering.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_symlinks_side_files_and_unknown_names_are_never_removed(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        partition = root / "artifacts" / SAMPLE_DIGEST[:2]
        link = partition / ("f" * 64)
        os.symlink(_blob(root), link)
        side = partition / "notes.txt"
        side.write_text("side file", encoding="utf-8")
        os.chmod(side, 0o600)
        unknown_partition = root / "artifacts" / "zz"
        unknown_partition.write_text("not a partition", encoding="utf-8")
        staging_side = root / ".staging" / "junk.tmp"
        staging_side.write_text("unknown", encoding="utf-8")
        os.chmod(staging_side, 0o600)

        report = await _sweep(storage, root, clock, now=REGISTERED_AT)

        assert report.removed_orphans == 0
        assert report.removed_tombstoned == 0
        assert report.deferred >= 2
        assert link.is_symlink()
        assert side.exists()
        assert unknown_partition.exists()
        assert staging_side.exists()
        assert _blob(root).exists()


@pytest.mark.asyncio
async def test_replaced_root_refuses_the_sweep_and_keeps_pending_state(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        blob = _stage_orphan(root, ORPHAN)
        _age(blob, REGISTERED_AT - timedelta(hours=2))
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(root))
        moved = tmp_path / "moved-root"
        os.rename(root, moved)
        _private_root(root)

        clock.value = REGISTERED_AT
        with pytest.raises(ArtifactByteChangedError):
            await store.sweep(orphan_grace=GRACE, limit=8)

        assert (moved / "artifacts" / _digest(ORPHAN)[:2] / _digest(ORPHAN)).exists()


@pytest.mark.asyncio
async def test_directory_at_a_tombstoned_address_refuses_the_sweep(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        blob = _blob(root)
        blob.unlink()
        blob.mkdir(mode=0o700)
        clock.value = REGISTERED_AT + timedelta(hours=2)
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(root))

        with pytest.raises(ArtifactByteChangedError):
            await store.sweep(orphan_grace=GRACE, limit=8)

        assert blob.is_dir()
        assert _metadata_rows(tmp_path / "artifacts.db") == [("tombstoned", 2)]


# ---------------------------------------------------------------------------
# Idempotency, batching and host composition.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_tombstoned_blob_is_reported_and_retry_is_idempotent(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        _blob(root).unlink()

        first = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(hours=2))
        second = await _sweep(storage, root, clock, now=REGISTERED_AT + timedelta(hours=2))

        assert first.already_absent == 1
        assert first.removed_tombstoned == 0
        assert second.removed_orphans == 0
        assert second.removed_tombstoned == 0
        assert _metadata_rows(tmp_path / "artifacts.db") == [("tombstoned", 2)]


@pytest.mark.asyncio
async def test_batch_limit_bounds_each_sweep(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        blobs = [_stage_orphan(root, payload) for payload in (ORPHAN, ORPHAN_TWO, ORPHAN_THREE)]
        for blob in blobs:
            _age(blob, REGISTERED_AT - timedelta(hours=2))

        first = await _sweep(storage, root, clock, now=REGISTERED_AT, limit=1)
        second = await _sweep(storage, root, clock, now=REGISTERED_AT, limit=2)

        assert first.removed_orphans == 1
        assert second.removed_orphans == 2
        assert not any(blob.exists() for blob in blobs)


@pytest.mark.asyncio
async def test_sweep_fails_closed_without_a_host_bound_sweeper(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, _root, _clock):
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.sweep(orphan_grace=GRACE, limit=8)


@pytest.mark.asyncio
async def test_sweeper_root_must_match_the_host_bound_root(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, _root, clock):
        other = _private_root(tmp_path / "other-root")
        _private_root(other / "artifacts")
        _private_root(other / ".staging")
        clock.value = REGISTERED_AT
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(other))

        with pytest.raises(ArtifactStoreUnavailableError):
            await store.sweep(orphan_grace=GRACE, limit=8)


# ---------------------------------------------------------------------------
# Bounded progress: a retained iterator resumes instead of rescanning.
# ---------------------------------------------------------------------------


class _NamedEntry:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


class _OrderedScanNames:
    """Test-only iterator yielding fixed names and counting pulls."""

    def __init__(self, names: list[str], pulls: dict[str, int]) -> None:
        self._names = names
        self._index = 0
        self._pulls = pulls

    def __iter__(self) -> _OrderedScanNames:
        return self

    def __next__(self) -> _NamedEntry:
        if self._index >= len(self._names):
            raise StopIteration
        name = self._names[self._index]
        self._index += 1
        self._pulls["count"] += 1
        return _NamedEntry(name)

    def close(self) -> None:
        return


def _install_ordered_staging_scandir(
    monkeypatch: pytest.MonkeyPatch, staging_inode: int, names: list[str]
) -> dict[str, int]:
    """Force a deterministic staging order while leaving the real store order.

    Only the staging directory descriptor is intercepted; the content scan keeps
    using the real ``os.scandir``. ``pulls`` counts how many names the staging
    iterator actually yields so the test can bound per-pass directory work.
    """
    real = artifact_bytes._scandir  # pyright: ignore[reportPrivateUsage]
    pulls = {"count": 0}

    def fake_scandir(fd: int) -> _OrderedScanNames:  # type: ignore[override]
        try:
            inode = os.fstat(fd).st_ino
        except OSError:
            inode = None
        if inode == staging_inode:
            return _OrderedScanNames(list(names), pulls)
        return real(fd)  # type: ignore[arg-type]

    monkeypatch.setattr(artifact_bytes, "_scandir", fake_scandir)
    return pulls


def _staged_file(root: Path, name: str, payload: bytes, at: datetime) -> Path:
    path = root / ".staging" / name
    path.write_bytes(payload)
    os.chmod(path, 0o600)
    _age(path, at)
    return path


@pytest.mark.asyncio
async def test_bounded_progress_reaches_later_staged_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reuse one bound sweeper with limit one.

    Malformed and recent names lead the deterministic order; the eligible old
    orphan sits last. Repeated bounded passes must advance past the protected
    head and eventually reclaim it, consuming at most one scan window per pass.
    """
    async with _opened(tmp_path) as (storage, root, clock):
        junk = _staged_file(root, "junk.tmp", b"x", REGISTERED_AT - timedelta(hours=3))
        recent_names: list[str] = []
        for index in range(8):
            name = f".stage-{index:032x}.partial"
            _staged_file(root, name, b"r", REGISTERED_AT - timedelta(minutes=1))
            recent_names.append(name)
        old_name = f".stage-{'f' * 32}.partial"
        old = _staged_file(root, old_name, b"old", REGISTERED_AT - timedelta(hours=2))

        staging_inode = os.stat(root / ".staging").st_ino
        order = [junk.name, *recent_names, old_name]
        pulls = _install_ordered_staging_scandir(monkeypatch, staging_inode, order)

        clock.value = REGISTERED_AT
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(root))

        removed = False
        for _ in range(40):
            before = pulls["count"]
            report = await store.sweep(orphan_grace=GRACE, limit=1)
            assert pulls["count"] - before <= 8
            if report.removed_orphans >= 1:
                removed = True
                break

        assert removed
        assert not old.exists()
        # A protected/recent name must survive; progress did not force deletion.
        assert (root / ".staging" / recent_names[0]).exists()


@pytest.mark.asyncio
async def test_retained_iterator_wraps_cleanly_and_repeats(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (_storage, root, _clock):
        for index in range(3):
            _staged_file(
                root,
                f".stage-{index:032x}.partial",
                b"x",
                REGISTERED_AT - timedelta(hours=2),
            )
        sweeper = ArtifactByteSweeper.open(root)
        try:
            lengths = [len(sweeper.list_staged(limit=1).entries) for _ in range(5)]
        finally:
            sweeper.close()

        # Three single-entry pages, one clean wrap (empty), then a fresh repeat.
        assert lengths == [1, 1, 1, 0, 1]


@pytest.mark.asyncio
async def test_tombstone_keyset_progress_skips_absent_head(tmp_path: Path) -> None:
    """An old tombstone whose bytes are gone must not starve a newer candidate."""
    async with _opened(tmp_path) as (storage, root, clock):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        _blob(root, SAMPLE_DIGEST).unlink()

        clock.value = REGISTERED_AT + timedelta(minutes=5)
        await storage.artifacts.publish(ORPHAN, artifact_id=ARTIFACT_TWO, lineage=lineage())
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT_TWO,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        newer_blob = _blob(root, _digest(ORPHAN))
        assert newer_blob.exists()

        clock.value = REGISTERED_AT + timedelta(hours=2)
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(root))

        first = await store.sweep(orphan_grace=GRACE, limit=1)
        second = await store.sweep(orphan_grace=GRACE, limit=1)

        assert first.already_absent == 1
        assert first.removed_tombstoned == 0
        assert second.removed_tombstoned == 1
        assert not newer_blob.exists()
        assert _metadata_rows(tmp_path / "artifacts.db", _digest(SAMPLE)) == [("tombstoned", 2)]
        assert _metadata_rows(tmp_path / "artifacts.db", _digest(ORPHAN)) == [("tombstoned", 2)]


# ---------------------------------------------------------------------------
# Root identity: replacement at the same path and a missing root fail closed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replaced_same_path_root_is_refused_by_identity(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        moved = tmp_path / "old-root"
        os.rename(root, moved)
        _private_root(root)
        _private_root(root / "artifacts")
        _private_root(root / ".staging")
        clock.value = REGISTERED_AT

        # The new root has the same path but a different device/inode.
        store = storage.artifacts.bind_sweep(sweeper=ArtifactByteSweeper.open(root))

        with pytest.raises(ArtifactStoreUnavailableError):
            await store.sweep(orphan_grace=GRACE, limit=8)

        assert moved.exists()


@pytest.mark.asyncio
async def test_missing_writer_root_fails_closed(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root, clock):
        sweeper = ArtifactByteSweeper.open(root)
        store = storage.artifacts.bind_sweep(sweeper=sweeper)
        shutil.rmtree(root)
        clock.value = REGISTERED_AT

        with pytest.raises(ArtifactByteChangedError):
            await store.sweep(orphan_grace=GRACE, limit=8)
