"""Focused tests for owner-scoped artifact metadata commits and tombstones.

Every fixture works in pytest's temporary directory. Staging uses the real
small-file primitive; failures are injected with SQLite triggers and races with
two short-lived connections. No production database or artifact store is used.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.storage.artifact_bytes import ArtifactByteReceipt, ArtifactByteStager
from yantra.storage.artifact_metadata import (
    ArtifactMetadataConflict,
    ArtifactMetadataDenied,
    ArtifactMetadataError,
    ArtifactMetadataInitializationError,
    ArtifactMetadataIntegrityError,
    ArtifactMetadataNotFound,
    ArtifactMetadataState,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    get_artifact_metadata,
    load_artifact_metadata_record,
    normalize_content_ref,
    register_artifact_metadata,
    tombstone_artifact_metadata,
    tombstone_artifact_metadata_in_transaction,
)

SAMPLE = b"yantra protected artifact metadata fixture bytes"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
OTHER_OWNER = UUID("00000000-0000-4000-8000-0000000000b1")
OTHER_TENANT = UUID("00000000-0000-4000-8000-0000000000b2")
ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c1")
OTHER_ARTIFACT = UUID("00000000-0000-4000-8000-0000000000c2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000d1")

REGISTERED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TOMBSTONED_AT = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)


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


def receipt(
    *,
    digest: str = SAMPLE_DIGEST,
    size: int | None = None,
    content_ref: str | None = None,
    file_fsynced: bool = True,
    directory_fsynced: bool = True,
) -> ArtifactByteReceipt:
    return ArtifactByteReceipt(
        digest=digest,
        size_bytes=len(SAMPLE) if size is None else size,
        content_ref=normalize_content_ref(digest) if content_ref is None else content_ref,
        deduplicated=False,
        file_fsynced=file_fsynced,
        directory_fsynced=directory_fsynced,
    )


def registration(
    *,
    artifact_id: UUID = ARTIFACT,
    byte_receipt: ArtifactByteReceipt | None = None,
    source_lineage: Lineage | None = None,
    registered_at: datetime = REGISTERED_AT,
) -> ArtifactRegistrationRequest:
    return ArtifactRegistrationRequest(
        artifact_id=artifact_id,
        receipt=byte_receipt or receipt(),
        lineage=source_lineage or lineage(),
        registered_at=registered_at,
    )


def tombstone_request(
    *,
    artifact_id: UUID = ARTIFACT,
    expected_version: int = 1,
    reason: ArtifactTombstoneReason = ArtifactTombstoneReason.USER_DELETED,
    tombstoned_at: datetime = TOMBSTONED_AT,
) -> ArtifactTombstoneRequest:
    return ArtifactTombstoneRequest(
        artifact_id=artifact_id,
        expected_version=expected_version,
        reason=reason,
        tombstoned_at=tombstoned_at,
    )


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    ensure_artifact_metadata_schema(connection)
    return connection


@pytest.fixture
def database(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "artifact-metadata.db")
    try:
        yield connection
    finally:
        connection.close()


def _count(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT COUNT(*) FROM artifact_metadata").fetchone()
    assert row is not None
    return int(row[0])


def _row(connection: sqlite3.Connection) -> tuple[object, ...]:
    row = connection.execute(
        "SELECT tenant_id, state, version, content_ref, digest, size_bytes,"
        " tombstoned_at, tombstone_reason FROM artifact_metadata"
    ).fetchone()
    assert row is not None
    return tuple(row)


def _staged_store(tmp_path: Path) -> tuple[Path, ArtifactByteReceipt]:
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    with ArtifactByteStager.open(root) as stager:
        byte_receipt = stager.stage(
            SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE)
        )
    return root, byte_receipt


def test_staged_bytes_are_invisible_until_metadata_commits(
    tmp_path: Path, database: sqlite3.Connection
) -> None:
    root, byte_receipt = _staged_store(tmp_path)
    blob = root / "artifacts" / SAMPLE_DIGEST[:2] / SAMPLE_DIGEST
    assert blob.read_bytes() == SAMPLE

    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    assert _count(database) == 0

    committed = register_artifact_metadata(
        database,
        principal=principal(),
        request=registration(byte_receipt=byte_receipt),
    )
    assert committed.created is True
    record = get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    assert record.digest == SAMPLE_DIGEST
    assert record.content_ref == byte_receipt.content_ref
    assert blob.read_bytes() == SAMPLE


def test_registration_binds_the_exact_owner_scope_and_typed_evidence(
    database: sqlite3.Connection,
) -> None:
    source_lineage = lineage()
    committed = register_artifact_metadata(
        database,
        principal=principal(),
        request=registration(source_lineage=source_lineage),
    )

    record = get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    assert record.artifact_id == ARTIFACT
    assert record.owner_id == OWNER
    assert record.tenant_id == TENANT
    assert record.digest == SAMPLE_DIGEST
    assert record.size_bytes == len(SAMPLE)
    assert record.content_ref == normalize_content_ref(SAMPLE_DIGEST)
    assert record.lineage == source_lineage
    assert record.state is ArtifactMetadataState.ACTIVE
    assert record.version == 1
    assert committed.version == 1
    assert committed.created is True
    assert committed.evidence_digest == record.evidence_digest
    assert len(record.evidence_digest) == 64
    assert _count(database) == 1

    stored = _row(database)
    assert str(stored[0]) == str(TENANT)
    assert stored[1] == "active"
    assert stored[6] is None and stored[7] is None

    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(
            database, principal=principal(tenant=OTHER_TENANT), artifact_id=ARTIFACT
        )
    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(
            database, principal=principal(owner=OTHER_OWNER), artifact_id=ARTIFACT
        )

    other = register_artifact_metadata(
        database,
        principal=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        request=registration(source_lineage=lineage(owner_id=OTHER_OWNER)),
    )
    assert other.created is True
    assert _count(database) == 2
    assert (
        get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT).owner_id
        == OWNER
    )


def test_exact_replay_is_idempotent_and_changed_evidence_conflicts(
    database: sqlite3.Connection,
) -> None:
    first = register_artifact_metadata(database, principal=principal(), request=registration())
    replay = register_artifact_metadata(database, principal=principal(), request=registration())
    assert first.created is True
    assert replay.created is False
    assert replay.version == 1
    assert replay.evidence_digest == first.evidence_digest
    assert _count(database) == 1

    with pytest.raises(ArtifactMetadataConflict):
        register_artifact_metadata(
            database,
            principal=principal(),
            request=registration(registered_at=REGISTERED_AT + timedelta(seconds=1)),
        )
    with pytest.raises(ArtifactMetadataConflict):
        register_artifact_metadata(
            database,
            principal=principal(),
            request=registration(byte_receipt=receipt(size=len(SAMPLE) + 1)),
        )
    with pytest.raises(ArtifactMetadataConflict):
        register_artifact_metadata(
            database,
            principal=principal(),
            request=registration(source_lineage=lineage(classification=Classification.SENSITIVE)),
        )
    assert _count(database) == 1
    assert _row(database)[5] == len(SAMPLE)


def test_unordered_lineage_terms_do_not_change_the_evidence(
    database: sqlite3.Connection,
) -> None:
    first = register_artifact_metadata(
        database,
        principal=principal(),
        request=registration(
            source_lineage=lineage(purposes=("b.term", "a.term"), destinations=("z.dest", "a.dest"))
        ),
    )
    replay = register_artifact_metadata(
        database,
        principal=principal(),
        request=registration(
            source_lineage=lineage(purposes=("a.term", "b.term"), destinations=("a.dest", "z.dest"))
        ),
    )
    assert replay.created is False
    assert replay.evidence_digest == first.evidence_digest
    record = get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
    assert record.lineage.purposes == ("a.term", "b.term")
    assert record.lineage.destinations == ("a.dest", "z.dest")


def test_registration_requests_require_durable_and_normalized_evidence() -> None:
    with pytest.raises(ValueError):
        registration(byte_receipt=receipt(file_fsynced=False))
    with pytest.raises(ValueError):
        registration(byte_receipt=receipt(directory_fsynced=False))
    with pytest.raises(ValueError):
        registration(byte_receipt=receipt(content_ref="/etc/passwd"))
    with pytest.raises(ValueError):
        registration(byte_receipt=receipt(content_ref=f"artifacts/../{SAMPLE_DIGEST}"))
    with pytest.raises(ValueError):
        registration(byte_receipt=receipt(digest="A" * 64, content_ref="artifacts/AA/" + "A" * 64))
    with pytest.raises(ValueError):
        registration(source_lineage=lineage(content_digest="b" * 64))
    with pytest.raises(ValueError):
        registration(registered_at=datetime(2026, 1, 1, 12, 0))


def test_metadata_cannot_record_a_size_beyond_the_byte_store_limit() -> None:
    with pytest.raises(ValueError, match="supported bound"):
        registration(byte_receipt=receipt(size=2**63))


def test_lineage_owner_must_match_the_authenticated_principal(
    database: sqlite3.Connection,
) -> None:
    with pytest.raises(ArtifactMetadataDenied):
        register_artifact_metadata(
            database,
            principal=principal(),
            request=registration(source_lineage=lineage(owner_id=OTHER_OWNER)),
        )
    assert _count(database) == 0


def test_tombstone_denies_retrieval_immediately_without_removing_bytes(
    tmp_path: Path,
) -> None:
    root, byte_receipt = _staged_store(tmp_path)
    connection = connect(tmp_path / "artifact-metadata.db")
    try:
        register_artifact_metadata(
            connection,
            principal=principal(),
            request=registration(byte_receipt=byte_receipt),
        )
        revoked = tombstone_artifact_metadata(
            connection, principal=principal(), request=tombstone_request()
        )
        assert revoked.version == 2
        assert revoked.reason is ArtifactTombstoneReason.USER_DELETED
        assert revoked.evidence_digest
        blob = root / "artifacts" / SAMPLE_DIGEST[:2] / SAMPLE_DIGEST
        assert blob.read_bytes() == SAMPLE

        with pytest.raises(ArtifactMetadataNotFound):
            get_artifact_metadata(connection, principal=principal(), artifact_id=ARTIFACT)
        with pytest.raises(ArtifactMetadataConflict):
            tombstone_artifact_metadata(
                connection, principal=principal(), request=tombstone_request()
            )
        with pytest.raises(ArtifactMetadataConflict):
            register_artifact_metadata(
                connection,
                principal=principal(),
                request=registration(byte_receipt=byte_receipt),
            )
        assert _count(connection) == 1
        stored = _row(connection)
        assert stored[1] == "tombstoned"
        assert int(str(stored[2])) == 2
        assert stored[6] is not None
        assert stored[7] == ArtifactTombstoneReason.USER_DELETED.value
        assert blob.read_bytes() == SAMPLE
    finally:
        connection.close()


def test_tombstone_requires_the_current_version_and_a_later_time(
    database: sqlite3.Connection,
) -> None:
    register_artifact_metadata(database, principal=principal(), request=registration())
    with pytest.raises(ArtifactMetadataConflict):
        tombstone_artifact_metadata(
            database, principal=principal(), request=tombstone_request(expected_version=2)
        )
    assert get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT).version == 1
    with pytest.raises(ArtifactMetadataDenied):
        tombstone_artifact_metadata(
            database,
            principal=principal(),
            request=tombstone_request(tombstoned_at=REGISTERED_AT - timedelta(seconds=1)),
        )
    revoked = tombstone_artifact_metadata(
        database, principal=principal(), request=tombstone_request()
    )
    assert revoked.version == 2


def test_absent_foreign_and_tombstoned_lookups_share_one_missing_category(
    database: sqlite3.Connection,
) -> None:
    register_artifact_metadata(database, principal=principal(), request=registration())
    tombstone_artifact_metadata(database, principal=principal(), request=tombstone_request())
    register_artifact_metadata(
        database,
        principal=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        request=registration(
            artifact_id=OTHER_ARTIFACT, source_lineage=lineage(owner_id=OTHER_OWNER)
        ),
    )

    failures: list[ArtifactMetadataNotFound] = []
    for artifact_id, seeker in (
        (uuid4(), principal()),
        (OTHER_ARTIFACT, principal()),
        (ARTIFACT, principal()),
    ):
        with pytest.raises(ArtifactMetadataNotFound) as caught:
            get_artifact_metadata(database, principal=seeker, artifact_id=artifact_id)
        failures.append(caught.value)
    assert {failure.code for failure in failures} == {"record_not_found"}
    assert {str(failure) for failure in failures} == {"artifact metadata is not available"}


def test_cross_tenant_operations_are_hidden(
    database: sqlite3.Connection,
) -> None:
    register_artifact_metadata(database, principal=principal(), request=registration())
    intruder = principal(tenant=OTHER_TENANT)
    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(database, principal=intruder, artifact_id=ARTIFACT)
    with pytest.raises(ArtifactMetadataNotFound):
        tombstone_artifact_metadata(database, principal=intruder, request=tombstone_request())
    with pytest.raises(ArtifactMetadataNotFound):
        register_artifact_metadata(database, principal=intruder, request=registration())
    assert _count(database) == 1
    stored = _row(database)
    assert str(stored[0]) == str(TENANT)
    assert stored[1] == "active"
    assert int(str(stored[2])) == 1


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("evidence_digest", "0" * 64),
        ("size_bytes", 9999),
        ("content_ref", "artifacts/aa/not-the-artifact"),
        ("digest", "f" * 64),
        ("purposes", '["other.term"]'),
        ("lineage_source_ref", "changed-source"),
    ],
)
def test_tampered_rows_are_refused(tmp_path: Path, column: str, value: object) -> None:
    connection = connect(tmp_path / "artifact-metadata.db")
    try:
        register_artifact_metadata(connection, principal=principal(), request=registration())
        connection.execute(f"UPDATE artifact_metadata SET {column} = ?", (value,))
        with pytest.raises(ArtifactMetadataIntegrityError):
            get_artifact_metadata(connection, principal=principal(), artifact_id=ARTIFACT)
        with pytest.raises(ArtifactMetadataIntegrityError):
            register_artifact_metadata(connection, principal=principal(), request=registration())
    finally:
        connection.close()


def test_registration_rolls_back_when_the_insert_fails(
    database: sqlite3.Connection,
) -> None:
    database.execute(
        "CREATE TRIGGER fail_artifact_insert BEFORE INSERT ON artifact_metadata"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
    )
    with pytest.raises(ArtifactMetadataConflict):
        register_artifact_metadata(database, principal=principal(), request=registration())
    assert _count(database) == 0
    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)

    database.execute("DROP TRIGGER fail_artifact_insert")
    committed = register_artifact_metadata(database, principal=principal(), request=registration())
    assert committed.created is True


def test_tombstone_rolls_back_when_the_update_fails(
    database: sqlite3.Connection,
) -> None:
    register_artifact_metadata(database, principal=principal(), request=registration())
    database.execute(
        "CREATE TRIGGER fail_artifact_update BEFORE UPDATE ON artifact_metadata"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
    )
    with pytest.raises(ArtifactMetadataConflict):
        tombstone_artifact_metadata(database, principal=principal(), request=tombstone_request())
    stored = _row(database)
    assert stored[1] == "active"
    assert int(str(stored[2])) == 1
    assert get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT).version == 1


def test_committed_metadata_does_not_assert_that_bytes_remain_readable(
    tmp_path: Path,
) -> None:
    root, byte_receipt = _staged_store(tmp_path)
    blob = root / "artifacts" / SAMPLE_DIGEST[:2] / SAMPLE_DIGEST
    connection = connect(tmp_path / "artifact-metadata.db")
    try:
        register_artifact_metadata(
            connection,
            principal=principal(),
            request=registration(byte_receipt=byte_receipt),
        )
        blob.unlink()
        record = get_artifact_metadata(connection, principal=principal(), artifact_id=ARTIFACT)
        assert record.digest == SAMPLE_DIGEST
        assert not hasattr(record, "available")
        assert not hasattr(record, "readable")
        revoked = tombstone_artifact_metadata(
            connection, principal=principal(), request=tombstone_request()
        )
        assert revoked.version == 2
    finally:
        connection.close()


def test_tombstone_of_absent_or_foreign_artifact_is_not_found(
    database: sqlite3.Connection,
) -> None:
    with pytest.raises(ArtifactMetadataNotFound):
        tombstone_artifact_metadata(
            database, principal=principal(), request=tombstone_request(artifact_id=uuid4())
        )
    register_artifact_metadata(
        database,
        principal=principal(owner=OTHER_OWNER, tenant=OTHER_TENANT),
        request=registration(
            artifact_id=OTHER_ARTIFACT, source_lineage=lineage(owner_id=OTHER_OWNER)
        ),
    )
    with pytest.raises(ArtifactMetadataNotFound):
        tombstone_artifact_metadata(
            database,
            principal=principal(),
            request=tombstone_request(artifact_id=OTHER_ARTIFACT),
        )
    with pytest.raises(ArtifactMetadataNotFound):
        tombstone_artifact_metadata(
            database,
            principal=principal(tenant=OTHER_TENANT),
            request=tombstone_request(),
        )


def test_schema_setup_is_idempotent_and_requires_an_idle_connection(
    tmp_path: Path,
) -> None:
    connection = connect(tmp_path / "artifact-metadata.db")
    try:
        ensure_artifact_metadata_schema(connection)
        ensure_artifact_metadata_schema(connection)
        connection.execute("BEGIN")
        try:
            with pytest.raises(ArtifactMetadataInitializationError):
                ensure_artifact_metadata_schema(connection)
        finally:
            connection.execute("ROLLBACK")
    finally:
        connection.close()


def test_concurrent_register_and_tombstone_never_revive(tmp_path: Path) -> None:
    database_path = tmp_path / "artifact-metadata.db"
    setup = connect(database_path)
    setup.close()
    outcomes: dict[str, object] = {}
    failures: list[BaseException] = []

    def tombstone_worker(artifact_id: UUID, barrier: threading.Barrier) -> None:
        connection = connect(database_path)
        try:
            barrier.wait(timeout=10)
            outcomes[f"tombstone:{artifact_id}"] = tombstone_artifact_metadata(
                connection,
                principal=principal(),
                request=tombstone_request(artifact_id=artifact_id),
            )
        except BaseException as exc:  # surfaced by the assertions below
            failures.append(exc)
        finally:
            connection.close()

    def register_worker(
        artifact_id: UUID,
        request: ArtifactRegistrationRequest,
        barrier: threading.Barrier,
    ) -> None:
        connection = connect(database_path)
        try:
            barrier.wait(timeout=10)
            outcomes[f"register:{artifact_id}"] = register_artifact_metadata(
                connection, principal=principal(), request=request
            )
        except ArtifactMetadataConflict as exc:
            outcomes[f"conflict:{artifact_id}"] = exc
        except BaseException as exc:  # surfaced by the assertions below
            failures.append(exc)
        finally:
            connection.close()

    for _ in range(3):
        artifact_id = uuid4()
        request = registration(artifact_id=artifact_id)
        preparer = connect(database_path)
        register_artifact_metadata(preparer, principal=principal(), request=request)
        preparer.close()

        barrier = threading.Barrier(2)
        threads = [
            threading.Thread(target=tombstone_worker, args=(artifact_id, barrier)),
            threading.Thread(target=register_worker, args=(artifact_id, request, barrier)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        assert not failures
        assert all(not thread.is_alive() for thread in threads)
        assert f"tombstone:{artifact_id}" in outcomes

        verifier = connect(database_path)
        try:
            with pytest.raises(ArtifactMetadataNotFound):
                get_artifact_metadata(verifier, principal=principal(), artifact_id=artifact_id)
        finally:
            verifier.close()


def test_load_record_returns_a_tombstoned_row_for_reconciliation(
    database: sqlite3.Connection,
) -> None:
    committed = register_artifact_metadata(database, principal=principal(), request=registration())
    active = load_artifact_metadata_record(
        database, owner_id=OWNER, tenant_id=TENANT, artifact_id=ARTIFACT
    )
    assert active.state is ArtifactMetadataState.ACTIVE
    assert active.evidence_digest == committed.evidence_digest

    tombstone_artifact_metadata(database, principal=principal(), request=tombstone_request())
    revoked = load_artifact_metadata_record(
        database, owner_id=OWNER, tenant_id=TENANT, artifact_id=ARTIFACT
    )
    assert revoked.state is ArtifactMetadataState.TOMBSTONED
    assert revoked.version == 2
    with pytest.raises(ArtifactMetadataNotFound):
        load_artifact_metadata_record(
            database, owner_id=OWNER, tenant_id=OTHER_TENANT, artifact_id=ARTIFACT
        )


def test_in_transaction_tombstone_reuses_the_exact_cas(database: sqlite3.Connection) -> None:
    committed = register_artifact_metadata(database, principal=principal(), request=registration())
    with pytest.raises(ArtifactMetadataError):
        tombstone_artifact_metadata_in_transaction(
            database, principal=principal(), request=tombstone_request()
        )

    database.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(ArtifactMetadataConflict):
            tombstone_artifact_metadata_in_transaction(
                database,
                principal=principal(),
                request=ArtifactTombstoneRequest(
                    artifact_id=ARTIFACT,
                    expected_version=1,
                    reason=ArtifactTombstoneReason.USER_DELETED,
                    tombstoned_at=TOMBSTONED_AT,
                    expected_digest="f" * 64,
                ),
            )
        with pytest.raises(ArtifactMetadataConflict):
            tombstone_artifact_metadata_in_transaction(
                database,
                principal=principal(),
                request=ArtifactTombstoneRequest(
                    artifact_id=ARTIFACT,
                    expected_version=1,
                    reason=ArtifactTombstoneReason.USER_DELETED,
                    tombstoned_at=TOMBSTONED_AT,
                    expected_digest=committed.digest,
                    expected_evidence_digest="0" * 64,
                ),
            )
    finally:
        database.execute("ROLLBACK")
    assert get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT).version == 1

    database.execute("BEGIN IMMEDIATE")
    try:
        revoked = tombstone_artifact_metadata_in_transaction(
            database,
            principal=principal(),
            request=ArtifactTombstoneRequest(
                artifact_id=ARTIFACT,
                expected_version=1,
                reason=ArtifactTombstoneReason.USER_DELETED,
                tombstoned_at=TOMBSTONED_AT,
                expected_digest=committed.digest,
                expected_evidence_digest=committed.evidence_digest,
            ),
        )
    except BaseException:
        database.execute("ROLLBACK")
        raise
    else:
        database.execute("COMMIT")
    assert revoked.version == 2
    with pytest.raises(ArtifactMetadataNotFound):
        get_artifact_metadata(database, principal=principal(), artifact_id=ARTIFACT)
