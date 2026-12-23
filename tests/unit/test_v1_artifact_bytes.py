"""Focused tests for the P05 artifact byte staging and publication primitive.

Every fixture works inside pytest's temporary directory. Filesystem failures
and publication races are injected through the module's private seams, so no
host-wide stress, real artifact store or arbitrary path is touched.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat as stat_module
import sys
from pathlib import Path

import pytest

import yantra.storage.artifact_bytes as artifact_bytes_module
from yantra import hostfs
from yantra.storage.artifact_bytes import (
    ArtifactByteConflictError,
    ArtifactByteDigestMismatchError,
    ArtifactByteInsufficientSpaceError,
    ArtifactByteInvalidRequestError,
    ArtifactByteIOError,
    ArtifactBytePathRejectedError,
    ArtifactBytePolicy,
    ArtifactByteSizeMismatchError,
    ArtifactByteStager,
    ArtifactByteStateError,
    artifact_byte_capabilities,
    stage_artifact_bytes_async,
)

SAMPLE = b"yantra artifact bytes: immutable, content addressed, flushed"
SAMPLE_DIGEST = hashlib.sha256(SAMPLE).hexdigest()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    return root


def _entries(directory: Path) -> set[str]:
    return {entry.name for entry in directory.iterdir()}


def _blob_path(root: Path, digest: str) -> Path:
    return root / "artifacts" / digest[:2] / digest


def _mode(path: Path) -> int:
    return stat_module.S_IMODE(hostfs.stat(path).st_mode)


def _precreate_partition(root: Path, digest: str) -> Path:
    partition = root / "artifacts" / digest[:2]
    partition.mkdir(mode=0o700, parents=True)
    return partition


def test_stages_private_bytes_and_publishes_at_the_content_address(tmp_path: Path) -> None:
    root = _store(tmp_path)
    stager = ArtifactByteStager.open(root)
    receipt = stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert receipt.digest == SAMPLE_DIGEST
    assert receipt.size_bytes == len(SAMPLE)
    assert receipt.content_ref == f"artifacts/{SAMPLE_DIGEST[:2]}/{SAMPLE_DIGEST}"
    assert receipt.deduplicated is False
    assert receipt.file_fsynced is True
    assert receipt.directory_fsynced is True

    blob = _blob_path(root, SAMPLE_DIGEST)
    assert blob.read_bytes() == SAMPLE
    assert _mode(blob) == 0o600
    assert os.stat(blob).st_nlink == 1
    assert _mode(root / ".staging") == 0o700
    assert _mode(root / "artifacts") == 0o700
    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts" / SAMPLE_DIGEST[:2]) == {SAMPLE_DIGEST}


def test_identical_bytes_from_a_fresh_stager_are_proven_before_deduplication(
    tmp_path: Path,
) -> None:
    root = _store(tmp_path)
    with ArtifactByteStager.open(root) as stager:
        first = stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))
        blob = _blob_path(root, SAMPLE_DIGEST)
        inode_before = os.stat(blob).st_ino

    with ArtifactByteStager.open(root) as reopened:
        second = reopened.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert first.deduplicated is False
    assert second.deduplicated is True
    assert second.digest == SAMPLE_DIGEST
    assert second.file_fsynced is True
    assert second.directory_fsynced is True
    assert os.stat(blob).st_ino == inode_before
    assert os.stat(blob).st_nlink == 1
    assert blob.read_bytes() == SAMPLE
    assert _entries(root / ".staging") == set()


def test_empty_artifact_is_a_valid_content_address(tmp_path: Path) -> None:
    root = _store(tmp_path)
    empty_digest = _digest(b"")
    with ArtifactByteStager.open(root) as stager:
        receipt = stager.stage(b"", expected_digest=empty_digest, expected_size=0)
    assert receipt.deduplicated is False
    assert _blob_path(root, empty_digest).read_bytes() == b""


def test_size_mismatch_is_rejected_before_staging_anything(tmp_path: Path) -> None:
    root = _store(tmp_path)
    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactByteSizeMismatchError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE) + 1)
    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts") == set()


def test_size_outside_the_policy_bound_is_rejected(tmp_path: Path) -> None:
    root = _store(tmp_path)
    policy = ArtifactBytePolicy(max_artifact_bytes=8, write_chunk_bytes=4)
    with ArtifactByteStager.open(root, policy=policy) as stager:
        with pytest.raises(ArtifactByteInvalidRequestError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))
    assert _entries(root / ".staging") == set()


@pytest.mark.parametrize(
    "bad_digest",
    [
        "",
        SAMPLE_DIGEST[:-1],
        SAMPLE_DIGEST.upper(),
        SAMPLE_DIGEST[:-2] + "..",
        SAMPLE_DIGEST[:-1] + "/",
        "g" * 64,
    ],
)
def test_invalid_digest_forms_are_refused_before_any_filesystem_work(
    tmp_path: Path, bad_digest: str
) -> None:
    root = _store(tmp_path)
    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactByteInvalidRequestError):
            stager.stage(SAMPLE, expected_digest=bad_digest, expected_size=len(SAMPLE))
    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts") == set()


def test_existing_artifact_does_not_bypass_payload_digest_verification(tmp_path: Path) -> None:
    root = _store(tmp_path)
    with ArtifactByteStager.open(root) as stager:
        stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))
        with pytest.raises(ArtifactByteDigestMismatchError):
            stager.stage(
                b"x" * len(SAMPLE), expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE)
            )

    assert _blob_path(root, SAMPLE_DIGEST).read_bytes() == SAMPLE


def test_digest_mismatch_removes_the_staged_bytes(tmp_path: Path) -> None:
    root = _store(tmp_path)
    wrong_digest = _digest(b"some other artifact")
    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactByteDigestMismatchError):
            stager.stage(SAMPLE, expected_digest=wrong_digest, expected_size=len(SAMPLE))
    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts") == set()


def test_failed_write_removes_a_partial_staging_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    policy = ArtifactBytePolicy(max_artifact_bytes=64, write_chunk_bytes=8)
    stager = ArtifactByteStager.open(root, policy=policy)
    calls = {"count": 0}

    def failing_write(fd: int, view: memoryview) -> int:
        calls["count"] += 1
        if calls["count"] == 1:
            return os.write(fd, view[:8])
        raise OSError(errno.ENOSPC, "no space left on device")

    monkeypatch.setattr(artifact_bytes_module, "_write", failing_write)
    with pytest.raises(ArtifactByteInsufficientSpaceError):
        stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts") == set()
    assert not _blob_path(root, SAMPLE_DIGEST).exists()


def test_failed_file_flush_removes_the_staged_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)

    def failing_fsync(fd: int) -> None:
        del fd
        raise OSError(errno.EIO, "flush failed")

    with ArtifactByteStager.open(root) as stager:
        monkeypatch.setattr(artifact_bytes_module, "_fsync", failing_fsync)
        with pytest.raises(ArtifactByteIOError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert _entries(root / ".staging") == set()
    assert _entries(root / "artifacts") == set()


def test_concurrent_identical_publication_is_proven_and_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    real_link = artifact_bytes_module._link

    def racing_link(
        source: str,
        destination: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        # Another writer publishes the same bytes after our staging flush.
        winner = hostfs.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | hostfs.O_NOFOLLOW,
            0o600,
            dir_fd=dst_dir_fd,
        )
        try:
            os.write(winner, SAMPLE)
            os.fsync(winner)
        finally:
            os.close(winner)
        real_link(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with ArtifactByteStager.open(root) as stager:
        monkeypatch.setattr(artifact_bytes_module, "_link", racing_link)
        receipt = stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert receipt.deduplicated is True
    assert receipt.file_fsynced is True
    assert receipt.directory_fsynced is True
    blob = _blob_path(root, SAMPLE_DIGEST)
    assert blob.read_bytes() == SAMPLE
    assert os.stat(blob).st_nlink == 1
    assert _entries(root / ".staging") == set()


def test_concurrent_different_publication_conflicts_and_keeps_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    foreign = b"X" * len(SAMPLE)
    real_link = artifact_bytes_module._link

    def racing_link(
        source: str,
        destination: str,
        *,
        src_dir_fd: int,
        dst_dir_fd: int,
    ) -> None:
        winner = hostfs.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | hostfs.O_NOFOLLOW,
            0o600,
            dir_fd=dst_dir_fd,
        )
        try:
            os.write(winner, foreign)
            os.fsync(winner)
        finally:
            os.close(winner)
        real_link(source, destination, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with ArtifactByteStager.open(root) as stager:
        monkeypatch.setattr(artifact_bytes_module, "_link", racing_link)
        with pytest.raises(ArtifactByteConflictError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    blob = _blob_path(root, SAMPLE_DIGEST)
    assert blob.read_bytes() == foreign
    assert os.stat(blob).st_nlink == 1
    assert _entries(root / ".staging") == set()


def test_existing_different_bytes_at_the_address_are_refused_not_overwritten(
    tmp_path: Path,
) -> None:
    root = _store(tmp_path)
    _precreate_partition(root, SAMPLE_DIGEST)
    blob = _blob_path(root, SAMPLE_DIGEST)
    foreign = b"Y" * len(SAMPLE)
    blob.write_bytes(foreign)
    os.chmod(blob, 0o600)

    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactByteConflictError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert blob.read_bytes() == foreign
    assert os.stat(blob).st_nlink == 1
    assert _entries(root / ".staging") == set()


def test_existing_bytes_with_a_different_size_are_refused(tmp_path: Path) -> None:
    root = _store(tmp_path)
    _precreate_partition(root, SAMPLE_DIGEST)
    blob = _blob_path(root, SAMPLE_DIGEST)
    blob.write_bytes(SAMPLE[:5])
    os.chmod(blob, 0o600)

    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactByteConflictError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert blob.read_bytes() == SAMPLE[:5]
    assert _entries(root / ".staging") == set()


def test_symlinked_content_address_is_refused_without_following(
    tmp_path: Path,
) -> None:
    root = _store(tmp_path)
    _precreate_partition(root, SAMPLE_DIGEST)
    target = tmp_path / "outside.txt"
    target.write_bytes(SAMPLE)
    blob = _blob_path(root, SAMPLE_DIGEST)
    blob.symlink_to(target)

    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactBytePathRejectedError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert target.read_bytes() == SAMPLE
    assert blob.is_symlink()
    assert _entries(root / ".staging") == set()


def test_directory_at_the_content_address_is_not_a_regular_file(tmp_path: Path) -> None:
    root = _store(tmp_path)
    _precreate_partition(root, SAMPLE_DIGEST)
    blob = _blob_path(root, SAMPLE_DIGEST)
    blob.mkdir()

    with ArtifactByteStager.open(root) as stager:
        with pytest.raises(ArtifactBytePathRejectedError):
            stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert blob.is_dir()
    assert _entries(root / ".staging") == set()


def test_symlinked_root_is_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real-store"
    real.mkdir(mode=0o700)
    link = tmp_path / "linked-store"
    link.symlink_to(real)
    with pytest.raises(ArtifactBytePathRejectedError):
        ArtifactByteStager.open(link)


@pytest.mark.parametrize("name", [".staging", "artifacts"])
def test_symlinked_private_directory_is_rejected(tmp_path: Path, name: str) -> None:
    root = _store(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (root / name).symlink_to(elsewhere)
    with pytest.raises(ArtifactBytePathRejectedError):
        ArtifactByteStager.open(root)
    assert _entries(elsewhere) == set()


def test_relative_root_is_rejected() -> None:
    with pytest.raises(ArtifactBytePathRejectedError):
        ArtifactByteStager.open("relative/store")


@pytest.mark.parametrize("mode", [0o777, 0o770, 0o772])
def test_group_or_world_writable_root_is_rejected(
    tmp_path: Path, mode: int, share_with_others
) -> None:
    root = _store(tmp_path)
    if sys.platform == "win32":
        share_with_others(root, write=True)
    else:
        os.chmod(root, mode)
    try:
        with pytest.raises(ArtifactBytePathRejectedError):
            ArtifactByteStager.open(root)
    finally:
        os.chmod(root, 0o700)


def test_group_writable_private_directory_is_rejected(tmp_path: Path, share_with_others) -> None:
    root = _store(tmp_path)
    staging = root / ".staging"
    staging.mkdir()
    share_with_others(staging, write=True)
    try:
        with pytest.raises(ArtifactBytePathRejectedError):
            ArtifactByteStager.open(root)
    finally:
        os.chmod(staging, 0o700)


def test_closed_stager_refuses_further_staging(tmp_path: Path) -> None:
    root = _store(tmp_path)
    stager = ArtifactByteStager.open(root)
    stager.close()
    stager.close()
    with pytest.raises(ArtifactByteStateError):
        stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))


def test_durability_evidence_covers_the_file_and_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _store(tmp_path)
    real_fsync = artifact_bytes_module._fsync
    flushed_modes: list[int] = []

    def recording_fsync(fd: int) -> None:
        flushed_modes.append(os.fstat(fd).st_mode)
        real_fsync(fd)

    with ArtifactByteStager.open(root) as stager:
        monkeypatch.setattr(artifact_bytes_module, "_fsync", recording_fsync)
        receipt = stager.stage(SAMPLE, expected_digest=SAMPLE_DIGEST, expected_size=len(SAMPLE))

    assert receipt.file_fsynced is True
    assert receipt.directory_fsynced is True
    assert any(stat_module.S_ISREG(mode) for mode in flushed_modes)
    assert any(stat_module.S_ISDIR(mode) for mode in flushed_modes)


async def test_async_wrapper_offloads_the_blocking_stage(tmp_path: Path) -> None:
    root = _store(tmp_path)
    with ArtifactByteStager.open(root) as stager:
        receipt = await stage_artifact_bytes_async(
            stager,
            SAMPLE,
            expected_digest=SAMPLE_DIGEST,
            expected_size=len(SAMPLE),
        )
    assert receipt.digest == SAMPLE_DIGEST
    assert receipt.deduplicated is False
    assert _blob_path(root, SAMPLE_DIGEST).read_bytes() == SAMPLE


def test_host_capabilities_are_probed_not_assumed() -> None:
    capabilities = artifact_byte_capabilities()
    assert capabilities.complete is True
    assert capabilities.dir_relative is True
    assert capabilities.no_follow is True
    assert capabilities.hard_link is True
    assert capabilities.descriptor_fsync is True
