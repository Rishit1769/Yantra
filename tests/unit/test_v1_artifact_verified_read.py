"""Focused tests for authorized, verified artifact reads.

Every fixture works in pytest's temporary directory with a real staging
primitive, a real temporary SQLite database and an injected revocation race.
No production store, database or host path outside the test directory is used.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, ConfigEpoch, DisclosureSurface, Lineage, SourceKind
from yantra.storage.artifact_bytes import (
    ArtifactByteChangedError,
    ArtifactByteInvalidRequestError,
    ArtifactBytePathRejectedError,
    ArtifactByteReader,
    ArtifactByteReceipt,
    ArtifactByteStager,
    ArtifactByteStateError,
    ArtifactByteUnavailableError,
)
from yantra.storage.artifact_metadata import (
    ArtifactMetadataIntegrityError,
    ArtifactMetadataNotFound,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    get_artifact_metadata,
    normalize_content_ref,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)
from yantra.storage.artifact_read import (
    ArtifactAccessTerms,
    ArtifactAuthoritySample,
    ArtifactReadAuthorityUnavailable,
    ArtifactReadDenied,
    ArtifactReadLimitExceeded,
    ArtifactReadRequest,
    ArtifactReadRevoked,
    ArtifactReadSnapshotError,
    ArtifactReadUnavailable,
    DeletionDependencyProof,
    DeletionDependencyState,
    read_artifact_bytes,
)

SAMPLE = b"yantra verified artifact read fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c1")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
READ_AT = datetime(2026, 1, 1, 12, 10, tzinfo=UTC)

EPOCH = ConfigEpoch(
    version=1,
    schema_version=1,
    preference_digest="a" * 32,
    policy_version=1,
    grant_version=1,
    resource_ceiling_version=1,
)

ADVANCED_EPOCH = ConfigEpoch(
    version=2,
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


def access(**overrides: object) -> ArtifactAccessTerms:
    values: dict[str, object] = {
        "purpose": "artifact.store",
        "destination": "local",
        "surface": DisclosureSurface.LOCAL,
        "snapshot": EPOCH,
    }
    values.update(overrides)
    return ArtifactAccessTerms(**values)  # type: ignore[arg-type]


def sample(
    *,
    current: ConfigEpoch = EPOCH,
    policy: int = 1,
    now: datetime = READ_AT,
    dependencies: tuple[DeletionDependencyProof, ...] = (),
) -> ArtifactAuthoritySample:
    return ArtifactAuthoritySample(
        current=current,
        current_provider_policy_version=policy,
        now=now,
        dependencies=dependencies,
    )


def proof(
    dependency_id: str,
    state: DeletionDependencyState = DeletionDependencyState.ACTIVE,
) -> DeletionDependencyProof:
    return DeletionDependencyProof(dependency_id=dependency_id, state=state)


class SequenceSampler:
    """Trusted sampler double that returns one sample per call, then repeats."""

    def __init__(self, samples: list[ArtifactAuthoritySample]) -> None:
        self.samples = samples
        self.requested: list[tuple[str, ...]] = []

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        self.requested.append(dependency_ids)
        return self.samples[min(len(self.requested), len(self.samples)) - 1]


def sampler(**overrides: object) -> SequenceSampler:
    return SequenceSampler([sample(**overrides)])  # type: ignore[arg-type]


class RaisingSampler:
    """Trusted seam that cannot answer; the read must fail closed."""

    def __init__(self) -> None:
        self.calls = 0

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        self.calls += 1
        raise RuntimeError("trusted source unavailable")


class IntermittentSampler:
    """Answers the first sample and fails every later one."""

    def __init__(self) -> None:
        self.calls = 0

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        self.calls += 1
        if self.calls == 1:
            return sample()
        raise RuntimeError("trusted time unavailable")


def read_request(
    *,
    artifact_id: UUID = ARTIFACT,
    max_bytes: object = None,
    access_context: ArtifactAccessTerms | None = None,
) -> ArtifactReadRequest:
    return ArtifactReadRequest(
        artifact_id=artifact_id,
        max_bytes=len(SAMPLE) if max_bytes is None else max_bytes,  # type: ignore[arg-type]
        access=access_context or access(),
    )


def tombstone_request(*, expected_version: int = 1) -> ArtifactTombstoneRequest:
    return ArtifactTombstoneRequest(
        artifact_id=ARTIFACT,
        expected_version=expected_version,
        reason=ArtifactTombstoneReason.USER_DELETED,
        tombstoned_at=READ_AT,
    )


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    ensure_artifact_metadata_schema(connection)
    return connection


def _blob(root: Path, digest: str = SAMPLE_DIGEST) -> Path:
    return root / "artifacts" / digest[:2] / digest


def _stage(root: Path, payload: bytes = SAMPLE) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    with ArtifactByteStager.open(root) as stager:
        stager.stage(payload, expected_digest=digest, expected_size=len(payload))
    return digest


def _register(
    connection: sqlite3.Connection,
    *,
    artifact_id: UUID = ARTIFACT,
    source_lineage: Lineage | None = None,
    payload: bytes = SAMPLE,
) -> None:
    digest = hashlib.sha256(payload).hexdigest()
    receipt = ArtifactByteReceipt(
        digest=digest,
        size_bytes=len(payload),
        content_ref=normalize_content_ref(digest),
        deduplicated=False,
        file_fsynced=True,
        directory_fsynced=True,
    )
    register_artifact_metadata(
        connection,
        principal=principal(),
        request=ArtifactRegistrationRequest(
            artifact_id=artifact_id,
            receipt=receipt,
            lineage=source_lineage or lineage(),
            registered_at=REGISTERED_AT,
        ),
    )


@pytest.fixture
def store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    _stage(root)
    return root


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "artifact.db")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def reader(store: Path) -> Iterator[ArtifactByteReader]:
    with ArtifactByteReader.open(store) as opened:
        yield opened


def _trap_reads(monkeypatch: pytest.MonkeyPatch, reader: ArtifactByteReader) -> list[str]:
    """Fail the test if the byte layer is reached at all."""
    calls: list[str] = []

    def trap(digest: str, *, expected_size: int, max_bytes: int) -> bytes:
        calls.append(digest)
        raise AssertionError("bytes must not be read")

    monkeypatch.setattr(reader, "read_verified", trap)
    return calls


def _read(
    database: sqlite3.Connection,
    reader: ArtifactByteReader,
    request: ArtifactReadRequest | None = None,
    authority: SequenceSampler | RaisingSampler | IntermittentSampler | None = None,
) -> object:
    return read_artifact_bytes(
        database,
        principal=principal(),
        reader=reader,
        sampler=authority or sampler(),
        request=request or read_request(),
    )


def _assert_unavailable(call: object) -> ArtifactReadUnavailable:
    assert callable(call)
    with pytest.raises(ArtifactReadUnavailable) as caught:
        call()
    assert caught.value.code == "artifact_read_unavailable"
    assert str(caught.value) == "artifact bytes are not available"
    return caught.value


# ---------------------------------------------------------------------------
# Authorized reads.
# ---------------------------------------------------------------------------


def test_reads_exactly_the_bounded_verified_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    record = get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)

    result = read_artifact_bytes(
        database,
        principal=principal(),
        reader=reader,
        sampler=sampler(),
        request=read_request(),
    )

    assert result.data == SAMPLE
    assert result.digest == SAMPLE_DIGEST
    assert result.size_bytes == len(SAMPLE)
    assert result.content_ref == record.content_ref
    assert result.artifact_id == ARTIFACT
    assert result.owner_id == OWNER
    assert result.tenant_id == TENANT
    assert result.version == 1
    assert result.evidence_digest == record.evidence_digest
    assert result.lineage == lineage()
    assert not hasattr(result, "path")


def test_larger_read_limit_returns_the_same_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    result = read_artifact_bytes(
        database,
        principal=principal(),
        reader=reader,
        sampler=sampler(),
        request=read_request(max_bytes=len(SAMPLE) + 1024),
    )
    assert result.data == SAMPLE
    assert result.size_bytes == len(SAMPLE)


def test_zero_byte_artifact_reads_with_a_one_byte_limit(
    tmp_path: Path, database: sqlite3.Connection
) -> None:
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    empty_digest = _stage(root, b"")
    _register(database, payload=b"")
    with ArtifactByteReader.open(root) as opened:
        result = read_artifact_bytes(
            database,
            principal=principal(),
            reader=opened,
            sampler=sampler(),
            request=read_request(max_bytes=1),
        )
    assert result.data == b""
    assert result.size_bytes == 0
    assert result.digest == empty_digest


def test_read_limit_is_enforced_before_any_bytes_are_read(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadLimitExceeded) as caught:
        read_artifact_bytes(
            database,
            principal=principal(),
            reader=reader,
            sampler=sampler(),
            request=read_request(max_bytes=len(SAMPLE) - 1),
        )
    assert caught.value.code == "artifact_read_limit_exceeded"
    assert calls == []


def test_declared_size_and_limit_are_rechecked_by_the_byte_reader(
    reader: ArtifactByteReader,
) -> None:
    with pytest.raises(ArtifactByteInvalidRequestError):
        reader.read_verified(SAMPLE_DIGEST, expected_size=len(SAMPLE), max_bytes=0)
    with pytest.raises(ArtifactByteInvalidRequestError):
        reader.read_verified(SAMPLE_DIGEST, expected_size=len(SAMPLE), max_bytes=len(SAMPLE) - 1)
    with pytest.raises(ArtifactByteInvalidRequestError):
        reader.read_verified(SAMPLE_DIGEST, expected_size=-1, max_bytes=len(SAMPLE))
    with pytest.raises(ArtifactByteInvalidRequestError):
        reader.read_verified("A" * 64, expected_size=len(SAMPLE), max_bytes=len(SAMPLE))


# ---------------------------------------------------------------------------
# Byte availability.
# ---------------------------------------------------------------------------


def test_absent_entry_and_absent_partition_are_unavailable(
    store: Path, database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    _blob(store).unlink()
    _assert_unavailable(lambda: _read(database, reader))
    (store / "artifacts" / SAMPLE_DIGEST[:2]).rmdir()
    _assert_unavailable(lambda: _read(database, reader))


def test_truncated_and_extended_bytes_are_unavailable(
    store: Path, database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    blob = _blob(store)
    blob.write_bytes(SAMPLE[:-1])
    _assert_unavailable(lambda: _read(database, reader))
    blob.write_bytes(SAMPLE + b"tail")
    _assert_unavailable(lambda: _read(database, reader))


def test_corrupt_bytes_with_the_recorded_size_are_unavailable(
    store: Path, database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    corrupt = bytes([SAMPLE[0] ^ 0xFF]) + SAMPLE[1:]
    assert len(corrupt) == len(SAMPLE)
    _blob(store).write_bytes(corrupt)
    _assert_unavailable(lambda: _read(database, reader))
    assert _blob(store).read_bytes() == corrupt


def test_symlinked_content_address_is_refused_without_following(
    tmp_path: Path, store: Path, database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(SAMPLE)
    blob = _blob(store)
    blob.unlink()
    blob.symlink_to(outside)

    _assert_unavailable(lambda: _read(database, reader))
    assert blob.is_symlink()
    assert outside.read_bytes() == SAMPLE


def test_directory_or_wrong_permissions_at_the_address_are_unavailable(
    store: Path, database: sqlite3.Connection, reader: ArtifactByteReader, share_with_others
) -> None:
    _register(database)
    blob = _blob(store)
    blob.unlink()
    blob.mkdir()
    _assert_unavailable(lambda: _read(database, reader))
    blob.rmdir()
    blob.write_bytes(SAMPLE)
    share_with_others(blob)
    _assert_unavailable(lambda: _read(database, reader))


# ---------------------------------------------------------------------------
# Scope and authorization.
# ---------------------------------------------------------------------------


def test_foreign_owner_and_tenant_are_hidden(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    seekers = (
        principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        principal(tenant=OTHER_TENANT),
    )
    for seeker in seekers:
        with pytest.raises(ArtifactMetadataNotFound) as caught:
            read_artifact_bytes(
                database,
                principal=seeker,
                reader=reader,
                sampler=sampler(),
                request=read_request(),
            )
        assert caught.value.code == "record_not_found"


def test_tombstoned_artifact_is_denied_before_reading_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    tombstone_artifact_metadata(database, principal=principal(), request=tombstone_request())
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactMetadataNotFound):
        _read(database, reader)
    assert calls == []


def test_tampered_metadata_is_unavailable_before_reading_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    database.execute("UPDATE artifact_metadata SET evidence_digest = ?", ("0" * 64,))
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactMetadataIntegrityError):
        _read(database, reader)
    assert calls == []


@pytest.mark.parametrize(
    ("context", "reason"),
    [
        ({"purpose": "other.purpose"}, "purpose_not_permitted"),
        ({"destination": "model"}, "destination_not_permitted"),
        ({"purpose": "other.purpose", "destination": "model"}, "purpose_not_permitted"),
    ],
)
def test_purpose_and_destination_must_be_permitted(
    database: sqlite3.Connection,
    reader: ArtifactByteReader,
    monkeypatch: pytest.MonkeyPatch,
    context: dict[str, object],
    reason: str,
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadDenied) as caught:
        _read(database, reader, read_request(access_context=access(**context), max_bytes=1))
    assert {item.value for item in caught.value.reasons} >= {reason}
    assert caught.value.code == "artifact_read_denied"
    assert "not authorized" in str(caught.value)
    assert calls == []


def test_expired_lineage_is_denied(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(expires_at=READ_AT - timedelta(minutes=1)))
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadDenied) as caught:
        _read(database, reader)
    assert {item.value for item in caught.value.reasons} == {"expired"}
    assert calls == []


def test_stale_epoch_and_policy_mismatch_are_denied(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    stale_snapshot = ConfigEpoch(
        version=2,
        schema_version=1,
        preference_digest="b" * 32,
        policy_version=1,
        grant_version=1,
        resource_ceiling_version=1,
    )
    with pytest.raises(ArtifactReadDenied) as caught:
        _read(database, reader, read_request(access_context=access(snapshot=stale_snapshot)))
    assert {item.value for item in caught.value.reasons} == {"stale_authorization"}

    with pytest.raises(ArtifactReadDenied) as caught:
        _read(database, reader, authority=sampler(policy=2))
    assert {item.value for item in caught.value.reasons} == {"policy_version_mismatch"}
    assert calls == []


def test_credential_lineage_is_local_only(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(classification=Classification.CREDENTIAL))
    local = _read(database, reader)
    assert isinstance(local, object) and local.data == SAMPLE  # type: ignore[attr-defined]

    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadDenied) as caught:
        _read(
            database,
            reader,
            read_request(access_context=access(surface=DisclosureSurface.MODEL)),
        )
    assert {item.value for item in caught.value.reasons} == {"credential_disclosure"}
    assert calls == []


def test_unknown_provenance_is_denied(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(source_kind=SourceKind.UNKNOWN))
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadDenied) as caught:
        _read(database, reader)
    assert "unknown_provenance" in {item.value for item in caught.value.reasons}
    assert calls == []


def test_declared_deletion_dependencies_require_fresh_trusted_proof(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(
        database,
        source_lineage=lineage(deletion_dependency_ids=("account.dep", "run.dep")),
    )

    authority = sampler(
        dependencies=(proof("account.dep"), proof("run.dep")),
    )
    result = read_artifact_bytes(
        database,
        principal=principal(),
        reader=reader,
        sampler=authority,
        request=read_request(),
    )
    assert result.data == SAMPLE
    assert result.lineage.deletion_dependency_ids == ("account.dep", "run.dep")
    assert authority.requested == [("account.dep", "run.dep"), ("account.dep", "run.dep")]


def test_missing_dependency_evidence_is_refused_before_any_byte_is_read(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(
        database,
        source_lineage=lineage(deletion_dependency_ids=("account.dep", "run.dep")),
    )
    incomplete = (
        (),
        (proof("account.dep"),),
        (proof("account.dep"), proof("other.dep")),
    )
    for dependencies in incomplete:
        calls = _trap_reads(monkeypatch, reader)
        with pytest.raises(ArtifactReadAuthorityUnavailable) as caught:
            _read(database, reader, authority=sampler(dependencies=dependencies))
        assert caught.value.code == "artifact_read_authority_unavailable"
        assert "incomplete" in str(caught.value)
        assert calls == []


def test_revoked_dependency_evidence_is_refused_before_any_byte_is_read(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(deletion_dependency_ids=("account.dep",)))
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadAuthorityUnavailable) as caught:
        _read(
            database,
            reader,
            authority=sampler(
                dependencies=(proof("account.dep", DeletionDependencyState.REVOKED),)
            ),
        )
    assert caught.value.code == "artifact_read_authority_unavailable"
    assert "revoked" in str(caught.value)
    assert calls == []


def test_undeclared_dependency_proofs_are_refused(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    with pytest.raises(ArtifactReadAuthorityUnavailable) as caught:
        _read(database, reader, authority=sampler(dependencies=(proof("other.dep"),)))
    assert "incomplete" in str(caught.value)
    assert calls == []


def test_raised_or_foreign_sampler_output_fails_closed(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    failing = RaisingSampler()
    with pytest.raises(ArtifactReadAuthorityUnavailable):
        _read(database, reader, authority=failing)
    assert failing.calls == 1
    assert calls == []

    with pytest.raises(TypeError):
        read_artifact_bytes(
            database,
            principal=principal(),
            reader=reader,
            sampler=object(),  # type: ignore[arg-type]
            request=read_request(),
        )


# ---------------------------------------------------------------------------
# Revocation during the read.
# ---------------------------------------------------------------------------


def test_tombstone_committed_during_the_read_returns_no_bytes(
    store: Path,
    tmp_path: Path,
    database: sqlite3.Connection,
    reader: ArtifactByteReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register(database)
    real_read = reader.read_verified
    database_path = tmp_path / "artifact.db"

    def racing_read(digest: str, *, expected_size: int, max_bytes: int) -> bytes:
        data = real_read(digest, expected_size=expected_size, max_bytes=max_bytes)
        revoker = connect(database_path)
        try:
            tombstone_artifact_metadata(revoker, principal=principal(), request=tombstone_request())
        finally:
            revoker.close()
        return data

    monkeypatch.setattr(reader, "read_verified", racing_read)
    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader)
    assert caught.value.code == "artifact_read_revoked"
    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    assert _blob(store).read_bytes() == SAMPLE


def test_tampering_committed_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    real_read = reader.read_verified

    def racing_read(digest: str, *, expected_size: int, max_bytes: int) -> bytes:
        data = real_read(digest, expected_size=expected_size, max_bytes=max_bytes)
        database.execute("UPDATE artifact_metadata SET purposes = ?", ('["other.term"]',))
        return data

    monkeypatch.setattr(reader, "read_verified", racing_read)
    with pytest.raises(ArtifactReadRevoked):
        _read(database, reader)


# ---------------------------------------------------------------------------
# Fresh authority and time around the byte read.
# ---------------------------------------------------------------------------


def _record_reads(reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Wrap the real byte read and record every digest that was read."""
    calls: list[str] = []
    real_read = reader.read_verified

    def recording_read(digest: str, *, expected_size: int, max_bytes: int) -> bytes:
        calls.append(digest)
        return real_read(digest, expected_size=expected_size, max_bytes=max_bytes)

    monkeypatch.setattr(reader, "read_verified", recording_read)
    return calls


def test_epoch_advancing_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler([sample(current=EPOCH), sample(current=ADVANCED_EPOCH)])

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert caught.value.code == "artifact_read_revoked"
    assert "epoch" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]
    assert len(authority.requested) == 2


def test_expiry_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(expires_at=READ_AT + timedelta(minutes=5)))
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler([sample(now=READ_AT), sample(now=READ_AT + timedelta(minutes=10))])

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert caught.value.code == "artifact_read_revoked"
    assert "no longer authorized" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]


def test_provider_policy_change_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler([sample(policy=1), sample(policy=2)])

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert "provider policy" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]


def test_trusted_time_regressing_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler([sample(now=READ_AT), sample(now=READ_AT - timedelta(seconds=1))])

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert "time regressed" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]


def test_dependency_revoked_during_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(deletion_dependency_ids=("account.dep",)))
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler(
        [
            sample(dependencies=(proof("account.dep"),)),
            sample(dependencies=(proof("account.dep", DeletionDependencyState.REVOKED),)),
        ]
    )

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert caught.value.code == "artifact_read_revoked"
    assert "revoked" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]


def test_dependency_evidence_missing_after_the_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database, source_lineage=lineage(deletion_dependency_ids=("account.dep",)))
    calls = _record_reads(reader, monkeypatch)
    authority = SequenceSampler(
        [sample(dependencies=(proof("account.dep"),)), sample(dependencies=())]
    )

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=authority)

    assert "incomplete" in str(caught.value)
    assert calls == [SAMPLE_DIGEST]


def test_sampler_failing_after_the_bytes_are_read_returns_no_bytes(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _record_reads(reader, monkeypatch)
    failing = IntermittentSampler()

    with pytest.raises(ArtifactReadRevoked) as caught:
        _read(database, reader, authority=failing)

    assert "could not be revalidated" in str(caught.value)
    assert failing.calls == 2
    assert calls == [SAMPLE_DIGEST]


# ---------------------------------------------------------------------------
# The metadata recheck must stay outside a retained SQLite snapshot.
# ---------------------------------------------------------------------------


def test_open_read_transaction_is_refused_before_any_byte_is_read(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    database.execute("BEGIN")
    get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    calls = _trap_reads(monkeypatch, reader)
    try:
        with pytest.raises(ArtifactReadSnapshotError) as caught:
            _read(database, reader)
        assert caught.value.code == "artifact_read_snapshot_error"
        assert "transaction" in str(caught.value)
        assert calls == []
    finally:
        database.execute("ROLLBACK")


def test_deferred_autocommit_connection_is_refused_before_any_byte_is_read(
    database: sqlite3.Connection, reader: ArtifactByteReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register(database)
    calls = _trap_reads(monkeypatch, reader)
    database.autocommit = False
    try:
        with pytest.raises(ArtifactReadSnapshotError) as caught:
            _read(database, reader)
        assert "autocommit" in str(caught.value)
        assert calls == []
    finally:
        database.autocommit = sqlite3.LEGACY_TRANSACTION_CONTROL


# ---------------------------------------------------------------------------
# Reader trust boundary and value validation.
# ---------------------------------------------------------------------------


def test_reader_opens_an_absent_store_without_creating_it(tmp_path: Path) -> None:
    root = tmp_path / "empty-store"
    root.mkdir(mode=0o700)
    with pytest.raises(ArtifactByteUnavailableError):
        ArtifactByteReader.open(root)
    assert not (root / "artifacts").exists()


def test_reader_does_not_create_remove_or_rewrite_anything(store: Path) -> None:
    artifacts = store / "artifacts"
    before = sorted(entry.name for entry in artifacts.rglob("*"))
    with ArtifactByteReader.open(store) as reader:
        with pytest.raises(ArtifactByteUnavailableError):
            reader.read_verified("f" * 64, expected_size=0, max_bytes=1)
        os.chmod(_blob(store), 0o600)
        with pytest.raises(ArtifactByteUnavailableError):
            reader.read_verified(
                SAMPLE_DIGEST, expected_size=len(SAMPLE) - 1, max_bytes=len(SAMPLE)
            )
    after = sorted(entry.name for entry in artifacts.rglob("*"))
    assert before == after
    assert _blob(store).read_bytes() == SAMPLE


def test_symlinked_root_and_replaced_root_are_refused(tmp_path: Path, store: Path) -> None:
    link = tmp_path / "linked-store"
    link.symlink_to(store)
    with pytest.raises(ArtifactBytePathRejectedError):
        ArtifactByteReader.open(link)

    reader = ArtifactByteReader.open(store)
    moved = tmp_path / "moved-store"
    store.rename(moved)
    store.mkdir(mode=0o700)
    (store / "artifacts").mkdir(mode=0o700)
    try:
        with pytest.raises(ArtifactByteChangedError):
            reader.read_verified(SAMPLE_DIGEST, expected_size=len(SAMPLE), max_bytes=len(SAMPLE))
    finally:
        reader.close()
    with pytest.raises(ArtifactByteStateError):
        reader.read_verified(SAMPLE_DIGEST, expected_size=len(SAMPLE), max_bytes=len(SAMPLE))


@pytest.mark.parametrize(
    "value",
    [0, -1, True, 2**63],
)
def test_read_requests_require_a_bounded_positive_limit(value: object) -> None:
    with pytest.raises(ValueError):
        read_request(max_bytes=value)


def test_access_terms_reject_untrusted_or_unbounded_inputs() -> None:
    with pytest.raises(ValueError):
        access(purpose="")
    with pytest.raises(ValueError):
        access(destination="x" * 65)
    with pytest.raises(ValueError):
        access(surface="local")
    with pytest.raises(ValueError):
        access(snapshot="epoch")


def test_authority_samples_are_bounded_and_typed() -> None:
    with pytest.raises(ValueError):
        sample(policy=0)
    with pytest.raises(ValueError):
        sample(now=datetime(2026, 1, 1, 12, 10))
    with pytest.raises(ValueError):
        sample(now=datetime(2026, 1, 1, 12, 10, tzinfo=timezone(timedelta(hours=2))))
    with pytest.raises(ValueError):
        ArtifactAuthoritySample(
            current="epoch",  # type: ignore[arg-type]
            current_provider_policy_version=1,
            now=READ_AT,
        )
    with pytest.raises(ValueError):
        sample(dependencies=(proof("account.dep"), proof("account.dep")))
    with pytest.raises(ValueError):
        DeletionDependencyProof(
            dependency_id="../escape",
            state=DeletionDependencyState.ACTIVE,
        )
    with pytest.raises(ValueError):
        DeletionDependencyProof(  # type: ignore[arg-type]
            dependency_id="account.dep",
            state="revoked",
        )


def test_read_requires_typed_principal_reader_sampler_and_request(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    _register(database)
    with pytest.raises(TypeError):
        read_artifact_bytes(  # type: ignore[arg-type]
            database,
            principal=object(),
            reader=reader,
            sampler=sampler(),
            request=read_request(),
        )
    with pytest.raises(TypeError):
        read_artifact_bytes(  # type: ignore[arg-type]
            database,
            principal=principal(),
            reader=object(),
            sampler=sampler(),
            request=read_request(),
        )
    with pytest.raises(TypeError):
        read_artifact_bytes(  # type: ignore[arg-type]
            database,
            principal=principal(),
            reader=reader,
            sampler=object(),
            request=read_request(),
        )
    with pytest.raises(TypeError):
        read_artifact_bytes(  # type: ignore[arg-type]
            database,
            principal=principal(),
            reader=reader,
            sampler=sampler(),
            request=object(),
        )


def test_absent_artifact_id_is_not_found(
    database: sqlite3.Connection, reader: ArtifactByteReader
) -> None:
    with pytest.raises(ArtifactMetadataNotFound):
        _read(database, reader, read_request(artifact_id=uuid4()))
