"""Principal-bound verified artifact reads through the SQLite artifact surface.

These tests exercise one real, temporary SQLite database with a private
artifact root under ``tmp_path`` and the real published bytes. They prove that
the composed read seam:

* returns the exact verified blob exactly once for a valid live lease and a
  consistent trusted authority sample;
* refuses a missing, expired, foreign-owner or wrong-version lease before any
  byte is read;
* refuses a tombstone committed before the read even when a live lease exists,
  because a lease protects bytes and never authorizes a read;
* discards the bytes when the lease is released or expires during the read and
  when a tombstone is committed during the read;
* refuses truncated or corrupted bytes;
* fails closed when the host did not bind the trusted sampler.

No production database, root or path outside the test directory is used, and
nothing is unlinked, swept or exported.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, ConfigEpoch, DisclosureSurface, Lineage, SourceKind
from yantra.storage.artifact_bytes import ArtifactByteReader, ArtifactByteStager
from yantra.storage.artifact_leases import release_artifact_lease
from yantra.storage.artifact_metadata import (
    ArtifactMetadataNotFound,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    tombstone_artifact_metadata,
)
from yantra.storage.artifact_read import (
    ArtifactAccessTerms,
    ArtifactAuthoritySample,
    ArtifactReadDenied,
    ArtifactReadLeaseUnavailable,
    ArtifactReadRequest,
    ArtifactReadRevoked,
    ArtifactReadUnavailable,
)
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.sqlite_artifacts import ArtifactStoreUnavailableError

SAMPLE = b"yantra sqlite composed artifact read fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c1")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
READ_AT = REGISTERED_AT + timedelta(minutes=1)
LIFETIME = timedelta(minutes=5)

EPOCH = ConfigEpoch(
    version=1,
    schema_version=1,
    preference_digest="a" * 32,
    policy_version=1,
    grant_version=1,
    resource_ceiling_version=1,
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


def lineage(*, owner: UUID = OWNER) -> Lineage:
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
            "deletion_dependency_ids": (),
        }
    )


def access() -> ArtifactAccessTerms:
    return ArtifactAccessTerms(
        purpose="artifact.store",
        destination="local",
        surface=DisclosureSurface.LOCAL,
        snapshot=EPOCH,
    )


def read_request(
    *, artifact_id: UUID = ARTIFACT, max_bytes: int = len(SAMPLE)
) -> ArtifactReadRequest:
    return ArtifactReadRequest(artifact_id=artifact_id, max_bytes=max_bytes, access=access())


class FixedClock:
    """Host-owned trusted clock for artifact writes."""

    def __init__(self, value: datetime = REGISTERED_AT) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


class ScriptedSampler:
    """Trusted sampler that returns one sample per call, then repeats the last.

    ``on_call`` runs synchronously on the reader thread before the sample is
    returned, which lets a test commit a real competing writer transition
    between the pre-read and post-read samples.
    """

    def __init__(
        self,
        moments: list[datetime],
        *,
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        self._moments = moments
        self._on_call = on_call
        self.calls = 0

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        del dependency_ids
        self.calls += 1
        if self._on_call is not None:
            self._on_call(self.calls)
        moment = self._moments[min(self.calls, len(self._moments)) - 1]
        return ArtifactAuthoritySample(
            current=EPOCH,
            current_provider_policy_version=1,
            now=moment,
            dependencies=(),
        )


def _private_root(tmp_path: Path) -> Path:
    root = tmp_path / "artifact-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    return root


def _blob(root: Path, digest: str = SAMPLE_DIGEST) -> Path:
    return root / "artifacts" / digest[:2] / digest


@asynccontextmanager
async def _opened(
    tmp_path: Path,
    *,
    who: Principal | None = None,
) -> AsyncGenerator[tuple[SQLiteStorage, Path]]:
    root = _private_root(tmp_path)
    storage = await SQLiteStorage.open(
        tmp_path / "artifacts.db",
        principal=who or principal(),
        artifact_root=root,
        artifact_clock=FixedClock(),
    )
    try:
        yield storage, root
    finally:
        await storage.close()


@contextmanager
def _write_connection(path: Path) -> Generator[sqlite3.Connection]:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout = 5000")
        yield connection
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_valid_lease_and_authority_return_the_exact_verified_blob(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            result = await store.read(request=read_request(), lease_id=lease.lease_id)

        assert result.data == SAMPLE
        assert result.digest == SAMPLE_DIGEST
        assert result.size_bytes == len(SAMPLE)
        assert result.size_bytes == len(result.data)
        assert result.artifact_id == ARTIFACT
        assert result.owner_id == OWNER
        assert result.tenant_id == TENANT
        assert result.version == 1


@pytest.mark.asyncio
async def test_read_refuses_a_reader_bound_to_another_root(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, _):
        other_root = tmp_path / "other-root"
        other_root.mkdir(mode=0o700)
        with ArtifactByteStager.open(other_root), ArtifactByteReader.open(other_root) as reader:
            bound = storage.artifacts.bind_verified_read(
                reader=reader, authority_sampler=ScriptedSampler([READ_AT])
            )
            with pytest.raises(ArtifactStoreUnavailableError, match="does not match"):
                await bound.read(request=read_request(), lease_id=uuid4())


@pytest.mark.asyncio
async def test_read_refuses_a_lease_before_its_issue_time(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, _):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        bound = storage.artifacts.bind_verified_read(
            authority_sampler=ScriptedSampler([REGISTERED_AT - timedelta(seconds=1)])
        )
        with pytest.raises(ArtifactReadLeaseUnavailable):
            await bound.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_missing_lease_is_refused_before_any_byte_is_read(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadLeaseUnavailable):
                await store.read(request=read_request(), lease_id=uuid4())


@pytest.mark.asyncio
async def test_expired_lease_is_refused_before_any_byte_is_read(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([lease.expires_at]),
            )
            with pytest.raises(ArtifactReadLeaseUnavailable):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_foreign_owner_lease_cannot_be_borrowed(tmp_path: Path) -> None:
    root = _private_root(tmp_path)
    storage = await SQLiteStorage.open(
        tmp_path / "artifacts.db",
        principal=principal(),
        artifact_root=root,
        artifact_clock=FixedClock(),
    )
    try:
        other = storage.bind_principal(principal(owner=OTHER_OWNER, tenant=OTHER_TENANT))
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        await other.artifacts.publish(
            SAMPLE, artifact_id=ARTIFACT, lineage=lineage(owner=OTHER_OWNER)
        )
        foreign = await other.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadLeaseUnavailable):
                await store.read(request=read_request(), lease_id=foreign.lease_id)
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_wrong_version_lease_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "artifacts.db"
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with _write_connection(path) as connection:
            connection.execute(
                "UPDATE artifact_leases SET artifact_version = 2 WHERE lease_id = ?",
                (str(lease.lease_id),),
            )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadLeaseUnavailable):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_active_lease_does_not_authorize_a_tombstoned_read(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        await storage.artifacts.tombstone(
            artifact_id=ARTIFACT,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactMetadataNotFound):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_lease_released_during_the_read_discards_the_bytes(tmp_path: Path) -> None:
    path = tmp_path / "artifacts.db"
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )

        def release_after_first_sample(call: int) -> None:
            if call != 2:
                return
            with _write_connection(path) as connection:
                release_artifact_lease(
                    connection,
                    principal=principal(),
                    lease_id=lease.lease_id,
                    released_at=READ_AT,
                )

        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler(
                    [READ_AT, READ_AT], on_call=release_after_first_sample
                ),
            )
            with pytest.raises(ArtifactReadRevoked):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_lease_expiring_during_the_read_discards_the_bytes(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT, lease.expires_at]),
            )
            with pytest.raises(ArtifactReadRevoked):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_tombstone_committed_during_the_read_discards_the_bytes(tmp_path: Path) -> None:
    path = tmp_path / "artifacts.db"
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )

        def tombstone_after_first_sample(call: int) -> None:
            if call != 2:
                return
            with _write_connection(path) as connection:
                tombstone_artifact_metadata(
                    connection,
                    principal=principal(),
                    request=ArtifactTombstoneRequest(
                        artifact_id=ARTIFACT,
                        expected_version=1,
                        reason=ArtifactTombstoneReason.USER_DELETED,
                        tombstoned_at=READ_AT,
                    ),
                )

        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler(
                    [READ_AT, READ_AT], on_call=tombstone_after_first_sample
                ),
            )
            with pytest.raises(ArtifactReadRevoked):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_truncated_bytes_are_unavailable(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        blob = _blob(root)
        blob.write_bytes(SAMPLE[:-1])
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadUnavailable):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_corrupt_bytes_with_the_recorded_size_are_unavailable(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        blob = _blob(root)
        blob.write_bytes(b"x" * len(SAMPLE))
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadUnavailable):
                await store.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_read_fails_closed_without_a_bound_sampler(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, _root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        with pytest.raises(ArtifactStoreUnavailableError):
            await storage.artifacts.read(request=read_request(), lease_id=lease.lease_id)


@pytest.mark.asyncio
async def test_denied_lineage_returns_no_bytes_even_with_a_live_lease(tmp_path: Path) -> None:
    async with _opened(tmp_path) as (storage, root):
        await storage.artifacts.publish(SAMPLE, artifact_id=ARTIFACT, lineage=lineage())
        lease = await storage.artifacts.acquire_lease(
            artifact_id=ARTIFACT, expected_version=1, lifetime=LIFETIME
        )
        denied = ArtifactReadRequest(
            artifact_id=ARTIFACT,
            max_bytes=len(SAMPLE),
            access=ArtifactAccessTerms(
                purpose="artifact.export",
                destination="local",
                surface=DisclosureSurface.LOCAL,
                snapshot=EPOCH,
            ),
        )
        with ArtifactByteReader.open(root) as reader:
            store = storage.artifacts.bind_verified_read(
                reader=reader,
                authority_sampler=ScriptedSampler([READ_AT]),
            )
            with pytest.raises(ArtifactReadDenied):
                await store.read(request=denied, lease_id=lease.lease_id)
