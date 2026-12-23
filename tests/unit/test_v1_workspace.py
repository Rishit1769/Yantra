"""Focused tests for scoped workspace reads, checked atomic writes and leases.

All fixtures use temporary roots. Nothing here inspects a real user workspace,
and the tests assert only the controls this module actually provides.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from yantra import hostfs
from yantra.tools import workspace
from yantra.tools.workspace import (
    WorkspaceCapabilities,
    WorkspaceConflictError,
    WorkspaceDigestMismatchError,
    WorkspaceInvalidRequestError,
    WorkspaceLeaseTimeoutError,
    WorkspaceLimitExceededError,
    WorkspaceLimits,
    WorkspaceNotFoundError,
    WorkspaceNotRegularFileError,
    WorkspacePathRejectedError,
    WorkspaceRoot,
    WorkspaceRootChangedError,
    WorkspaceSymlinkRejectedError,
    WorkspaceUnsupportedError,
    WorkspaceWriteMode,
    normalize_relative_path,
)

OWNER = uuid4()
_CAPABILITIES = workspace.workspace_capabilities()
requires_workspace_io = pytest.mark.skipif(
    not (_CAPABILITIES.safe_read and _CAPABILITIES.safe_create and _CAPABILITIES.safe_replace),
    reason="host lacks the required workspace filesystem primitives",
)


def _limits(**overrides: object) -> WorkspaceLimits:
    values: dict[str, object] = {"lease_wait_seconds": 2.0}
    values.update(overrides)
    return WorkspaceLimits(**values)  # type: ignore[arg-type]


def _root(path: Path, **limit_overrides: object) -> WorkspaceRoot:
    return WorkspaceRoot.open(path, owner_id=OWNER, limits=_limits(**limit_overrides))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _staging_files(directory: Path) -> list[Path]:
    return [p for p in directory.iterdir() if p.name.startswith(".yantra-ws-")]


# ---------------------------------------------------------------------------
# Path validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative_path",
    [
        "",
        "../escape",
        "a/../b",
        "./a",
        "a/./b",
        "a//b",
        "a/",
        "/abs/path",
        "\\abs\\path",
        "C:\\windows\\system32",
        "\\\\server\\share",
        "a\\b",
        "a:b",
        "a\x00b",
    ],
)
def test_relative_paths_reject_traversal_and_platform_aliases(relative_path: str) -> None:
    limits = WorkspaceLimits()
    with pytest.raises(WorkspacePathRejectedError):
        normalize_relative_path(relative_path, limits=limits)


def test_relative_path_accepts_nested_components() -> None:
    assert normalize_relative_path("src/pkg/module.py", limits=WorkspaceLimits()) == (
        "src",
        "pkg",
        "module.py",
    )


def test_relative_path_enforces_component_limit() -> None:
    limits = WorkspaceLimits(max_path_components=2)
    with pytest.raises(WorkspaceLimitExceededError):
        normalize_relative_path("a/b/c", limits=limits)


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


@requires_workspace_io
def test_read_returns_bounded_bytes_digest_and_count(tmp_path: Path) -> None:
    payload = b"hello workspace\n"
    (tmp_path / "note.txt").write_bytes(payload)
    result = _root(tmp_path).read("note.txt")
    assert result.data == payload
    assert result.sha256 == _sha(payload)
    assert result.byte_count == len(payload)
    assert result.relative_path == "note.txt"


@requires_workspace_io
def test_read_rejects_oversized_file(tmp_path: Path) -> None:
    (tmp_path / "big.bin").write_bytes(b"x" * 100)
    root = _root(tmp_path, max_read_bytes=16)
    with pytest.raises(WorkspaceLimitExceededError):
        root.read("big.bin")


@requires_workspace_io
def test_read_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceNotFoundError):
        _root(tmp_path).read("missing.txt")


@requires_workspace_io
def test_read_rejects_directory_target(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    with pytest.raises(WorkspaceNotRegularFileError):
        _root(tmp_path).read("sub")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are a POSIX file type")
@requires_workspace_io
def test_read_rejects_fifo_target(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    with pytest.raises(WorkspaceNotRegularFileError):
        _root(tmp_path).read("pipe")


@requires_workspace_io
def test_read_rejects_target_symlink(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, tmp_path / "link.txt")
        with pytest.raises(WorkspaceSymlinkRejectedError):
            _root(tmp_path).read("link.txt")
    finally:
        outside.unlink()


@requires_workspace_io
def test_read_rejects_intermediate_symlink(tmp_path: Path) -> None:
    outside_dir = tmp_path.parent / f"{tmp_path.name}-outside-dir"
    outside_dir.mkdir()
    (outside_dir / "file.txt").write_bytes(b"secret")
    try:
        os.symlink(outside_dir, tmp_path / "sub")
        with pytest.raises(WorkspaceSymlinkRejectedError):
            _root(tmp_path).read("sub/file.txt")
    finally:
        (outside_dir / "file.txt").unlink()
        outside_dir.rmdir()


@requires_workspace_io
def test_read_error_messages_are_bounded_and_do_not_leak_root_path(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with pytest.raises(WorkspaceNotFoundError) as error_info:
        root.read("missing.txt")
    message = str(error_info.value)
    assert root.canonical_path not in message
    assert "missing.txt" in message
    assert len(message) <= 300


# ---------------------------------------------------------------------------
# Root identity
# ---------------------------------------------------------------------------


@requires_workspace_io
def test_replaced_root_is_detected(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (tmp_path / "file.txt").write_bytes(b"v1")
    moved = tmp_path.parent / f"{tmp_path.name}-moved"
    tmp_path.rename(moved)
    tmp_path.mkdir()
    (tmp_path / "file.txt").write_bytes(b"attacker")
    with pytest.raises(WorkspaceRootChangedError):
        root.read("file.txt")
    with pytest.raises(WorkspaceRootChangedError):
        root.write("file.txt", b"x", mode=WorkspaceWriteMode.CREATE)


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


@requires_workspace_io
def test_write_create_creates_and_reports_facts(tmp_path: Path) -> None:
    root = _root(tmp_path)
    result = root.write("new.txt", b"payload", mode=WorkspaceWriteMode.CREATE)
    assert result.created is True
    assert result.mode is WorkspaceWriteMode.CREATE
    assert result.before_sha256 is None and result.before_bytes is None
    assert result.after_sha256 == _sha(b"payload")
    assert result.after_bytes == 7
    assert result.atomic_commit is True
    assert result.fsync_file is True
    assert result.staging_cleaned is True
    assert (tmp_path / "new.txt").read_bytes() == b"payload"
    assert _staging_files(tmp_path) == []


@requires_workspace_io
def test_write_create_refuses_existing_without_modifying(tmp_path: Path) -> None:
    (tmp_path / "exists.txt").write_bytes(b"original")
    with pytest.raises(WorkspaceConflictError):
        _root(tmp_path).write("exists.txt", b"replacement", mode=WorkspaceWriteMode.CREATE)
    assert (tmp_path / "exists.txt").read_bytes() == b"original"
    assert _staging_files(tmp_path) == []


@requires_workspace_io
def test_write_replace_requires_and_enforces_expected_digest(tmp_path: Path) -> None:
    (tmp_path / "doc.txt").write_bytes(b"before")
    root = _root(tmp_path)
    with pytest.raises(WorkspaceInvalidRequestError):
        root.write("doc.txt", b"after", mode=WorkspaceWriteMode.REPLACE)
    with pytest.raises(WorkspaceDigestMismatchError):
        root.write(
            "doc.txt",
            b"after",
            mode=WorkspaceWriteMode.REPLACE,
            expected_sha256=_sha(b"wrong"),
        )
    assert (tmp_path / "doc.txt").read_bytes() == b"before"
    assert _staging_files(tmp_path) == []


@requires_workspace_io
def test_write_replace_commits_and_reports_before_after(tmp_path: Path) -> None:
    original = b"before"
    replacement = b"after"
    (tmp_path / "doc.txt").write_bytes(original)
    result = _root(tmp_path).write(
        "doc.txt",
        replacement,
        mode=WorkspaceWriteMode.REPLACE,
        expected_sha256=_sha(original),
    )
    assert result.created is False
    assert result.before_sha256 == _sha(original)
    assert result.before_bytes == len(original)
    assert result.after_sha256 == _sha(replacement)
    assert result.after_bytes == len(replacement)
    assert result.staging_cleaned is True
    assert (tmp_path / "doc.txt").read_bytes() == replacement
    assert _staging_files(tmp_path) == []


@requires_workspace_io
def test_write_rejects_oversized_payload(tmp_path: Path) -> None:
    root = _root(tmp_path, max_write_bytes=4)
    with pytest.raises(WorkspaceLimitExceededError):
        root.write("big.bin", b"12345", mode=WorkspaceWriteMode.CREATE)
    assert not (tmp_path / "big.bin").exists()


@requires_workspace_io
def test_write_rejects_digest_format(tmp_path: Path) -> None:
    (tmp_path / "doc.txt").write_bytes(b"x")
    with pytest.raises(WorkspaceInvalidRequestError):
        _root(tmp_path).write(
            "doc.txt",
            b"y",
            mode=WorkspaceWriteMode.REPLACE,
            expected_sha256="NOT-A-DIGEST",
        )


@requires_workspace_io
def test_write_create_rejects_expected_digest(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceInvalidRequestError):
        _root(tmp_path).write(
            "new.txt",
            b"x",
            mode=WorkspaceWriteMode.CREATE,
            expected_sha256=_sha(b"x"),
        )


@requires_workspace_io
def test_write_rejects_target_symlink(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside2.txt"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, tmp_path / "link.txt")
        with pytest.raises(WorkspaceSymlinkRejectedError):
            _root(tmp_path).write("link.txt", b"x", mode=WorkspaceWriteMode.CREATE)
        assert outside.read_bytes() == b"secret"
    finally:
        outside.unlink()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are a POSIX file type")
@requires_workspace_io
def test_write_rejects_fifo_target(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(WorkspaceNotRegularFileError):
        _root(tmp_path).write("pipe", b"x", mode=WorkspaceWriteMode.CREATE)


@requires_workspace_io
def test_write_staging_cleaned_after_commit_time_tamper(tmp_path: Path) -> None:
    (tmp_path / "doc.txt").write_bytes(b"before")

    class TamperingRoot(WorkspaceRoot):
        def _revalidate_before_commit(
            self,
            parent_fd: int,
            name: str,
            relative_path: str,
            *,
            mode: WorkspaceWriteMode,
            expected: str | None,
            target_identity: tuple[int, int] | None,
            cap: int,
        ) -> None:
            fd = hostfs.open(name, os.O_WRONLY | hostfs.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                os.write(fd, b"tampered")
            finally:
                os.close(fd)
            return super()._revalidate_before_commit(
                parent_fd,
                name,
                relative_path,
                mode=mode,
                expected=expected,
                target_identity=target_identity,
                cap=cap,
            )

    root = TamperingRoot.open(tmp_path, owner_id=OWNER, limits=_limits())
    with pytest.raises(WorkspaceDigestMismatchError):
        root.write(
            "doc.txt",
            b"after",
            mode=WorkspaceWriteMode.REPLACE,
            expected_sha256=_sha(b"before"),
        )
    assert _staging_files(tmp_path) == []
    # The original file identity is preserved; only its content changed.
    assert (tmp_path / "doc.txt").read_bytes() == b"tampered"


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


@requires_workspace_io
def test_same_file_competing_writes_serialize(tmp_path: Path) -> None:
    original = b"seed"
    (tmp_path / "doc.txt").write_bytes(original)
    root_a = _root(tmp_path)
    root_b = _root(tmp_path)
    expected = _sha(original)
    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def attempt(root: WorkspaceRoot, payload: bytes) -> None:
        barrier.wait()
        try:
            root.write(
                "doc.txt",
                payload,
                mode=WorkspaceWriteMode.REPLACE,
                expected_sha256=expected,
            )
        except WorkspaceDigestMismatchError:
            outcomes.append("conflict")
        else:
            outcomes.append("ok")

    threads = [
        threading.Thread(target=attempt, args=(root_a, b"alpha")),
        threading.Thread(target=attempt, args=(root_b, b"beta")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["conflict", "ok"]
    assert (tmp_path / "doc.txt").read_bytes() in (b"alpha", b"beta")
    assert _staging_files(tmp_path) == []


@requires_workspace_io
def test_lease_wait_is_bounded(tmp_path: Path) -> None:
    (tmp_path / "doc.txt").write_bytes(b"seed")
    expected = _sha(b"seed")
    holding = threading.Event()
    release = threading.Event()

    class SlowRoot(WorkspaceRoot):
        def _write_all(self, fd: int, payload: bytes, relative_path: str) -> None:
            super()._write_all(fd, payload, relative_path)
            holding.set()
            release.wait(timeout=5.0)

    slow = SlowRoot.open(tmp_path, owner_id=OWNER, limits=_limits(lease_wait_seconds=5.0))
    impatient = _root(tmp_path, lease_wait_seconds=0.05)

    worker = threading.Thread(
        target=slow.write,
        args=("doc.txt", b"slow"),
        kwargs={"mode": WorkspaceWriteMode.REPLACE, "expected_sha256": expected},
    )
    worker.start()
    try:
        assert holding.wait(timeout=5.0)
        with pytest.raises(WorkspaceLeaseTimeoutError):
            impatient.write(
                "doc.txt",
                b"fast",
                mode=WorkspaceWriteMode.REPLACE,
                expected_sha256=expected,
            )
    finally:
        release.set()
        worker.join(timeout=5.0)


# ---------------------------------------------------------------------------
# Batch reads
# ---------------------------------------------------------------------------


@requires_workspace_io
def test_read_files_bounds_file_count(tmp_path: Path) -> None:
    for index in range(3):
        (tmp_path / f"f{index}.txt").write_bytes(b"x")
    root = _root(tmp_path, max_batch_files=2)
    with pytest.raises(WorkspaceLimitExceededError):
        root.read_files(("f0.txt", "f1.txt", "f2.txt"))


@requires_workspace_io
def test_read_files_bounds_total_bytes(tmp_path: Path) -> None:
    for index in range(2):
        (tmp_path / f"f{index}.txt").write_bytes(b"xxxxx")
    root = _root(tmp_path)
    with pytest.raises(WorkspaceLimitExceededError):
        root.read_files(("f0.txt", "f1.txt"), max_total_bytes=6)


@requires_workspace_io
def test_read_files_returns_bounded_results(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"abc")
    (tmp_path / "b.txt").write_bytes(b"de")
    results = _root(tmp_path).read_files(("a.txt", "b.txt"))
    assert [result.byte_count for result in results] == [3, 2]


# ---------------------------------------------------------------------------
# Fail-closed capability probe
# ---------------------------------------------------------------------------


def test_missing_primitives_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    unavailable = WorkspaceCapabilities(
        dirfd_relative_io=False,
        no_follow=False,
        directory_flag=False,
        nonblocking_open=False,
        atomic_replace=False,
        atomic_link=False,
        fsync_file=False,
        fsync_directory=False,
    )
    monkeypatch.setattr(workspace, "_detect_capabilities", lambda: unavailable)
    with pytest.raises(WorkspaceUnsupportedError):
        WorkspaceRoot.open(tmp_path, owner_id=OWNER)


@requires_workspace_io
def test_missing_atomic_create_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    live = workspace.workspace_capabilities()
    degraded = WorkspaceCapabilities(
        dirfd_relative_io=True,
        no_follow=True,
        directory_flag=True,
        nonblocking_open=live.nonblocking_open,
        atomic_replace=live.atomic_replace,
        atomic_link=False,
        fsync_file=live.fsync_file,
        fsync_directory=live.fsync_directory,
    )
    monkeypatch.setattr(workspace, "_detect_capabilities", lambda: degraded)
    root = WorkspaceRoot.open(tmp_path, owner_id=OWNER)
    with pytest.raises(WorkspaceUnsupportedError):
        root.write("x.txt", b"x", mode=WorkspaceWriteMode.CREATE)
    assert not (tmp_path / "x.txt").exists()


def test_capabilities_report_safe_relative_io_on_this_host(tmp_path: Path) -> None:
    caps = workspace.workspace_capabilities()
    # POSIX hosts with dir_fd opens must report the verified primitives.
    if os.open in os.supports_dir_fd:
        assert caps.safe_relative_io is True
        assert caps.safe_read is True
    if not caps.safe_read:
        with pytest.raises(WorkspaceUnsupportedError):
            WorkspaceRoot.open(tmp_path, owner_id=OWNER)


@requires_workspace_io
def test_staging_collision_preserves_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = UUID(int=1)
    staging = tmp_path / f".yantra-ws-{fixed.hex}.tmp"
    staging.write_bytes(b"existing")
    monkeypatch.setattr(workspace, "uuid4", lambda: fixed)
    with pytest.raises(workspace.WorkspaceIOError):
        _root(tmp_path).write("doc.txt", b"new", mode=WorkspaceWriteMode.CREATE)
    assert staging.read_bytes() == b"existing"
    assert not (tmp_path / "doc.txt").exists()


@requires_workspace_io
def test_parent_replacement_before_commit_does_not_write_to_detached_tree(tmp_path: Path) -> None:
    parent = tmp_path / "nested"
    parent.mkdir()
    detached = tmp_path / "detached"

    class MovingRoot(WorkspaceRoot):
        def _write_all(self, fd: int, payload: bytes, relative_path: str) -> None:
            super()._write_all(fd, payload, relative_path)
            try:
                parent.rename(detached)
            except PermissionError:
                # Windows refuses to move a directory that has open handles below it,
                # so the substitution cannot happen at all.
                assert sys.platform == "win32"
                return
            parent.mkdir()

    root = MovingRoot.open(tmp_path, owner_id=OWNER, limits=_limits())
    if sys.platform == "win32":
        root.write("nested/doc.txt", b"new", mode=WorkspaceWriteMode.CREATE)
        assert (parent / "doc.txt").read_bytes() == b"new"
        assert not detached.exists()
        return
    with pytest.raises(workspace.WorkspaceConflictError):
        root.write("nested/doc.txt", b"new", mode=WorkspaceWriteMode.CREATE)
    assert list(parent.iterdir()) == []
    assert list(detached.iterdir()) == []
