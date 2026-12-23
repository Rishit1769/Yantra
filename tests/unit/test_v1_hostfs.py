"""Guarantees every host filesystem backend must provide (S1-PORTABILITY)."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from yantra import hostfs
from yantra.core.errors import ProviderRateLimitError
from yantra.providers.retries import RetryPolicy
from yantra.runtime.host_capacity import parse_vm_stat
from yantra.runtime.service.discovery import MetadataPermissionError, ensure_state_dir


@contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = hostfs.open(path, os.O_RDONLY | hostfs.O_DIRECTORY | hostfs.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _create(directory: int, name: str, payload: bytes) -> None:
    fd = hostfs.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        os.write(fd, payload)
        hostfs.fsync(fd)
    finally:
        os.close(fd)


def test_relative_files_are_private_binary_and_durable(tmp_path: Path) -> None:
    with _directory(tmp_path) as directory:
        hostfs.mkdir("private", 0o700, dir_fd=directory)
        _create(directory, "data", b"a\nb\n")
        hostfs.fsync(directory)

        assert stat.S_IMODE(hostfs.stat("private", dir_fd=directory).st_mode) == 0o700
        observed = hostfs.stat("data", dir_fd=directory, follow_symlinks=False)
        assert stat.S_IMODE(observed.st_mode) == 0o600
        assert (tmp_path / "data").read_bytes() == b"a\nb\n"
        assert (observed.st_dev, observed.st_ino) == (
            hostfs.stat(tmp_path / "data").st_dev,
            hostfs.stat(tmp_path / "data").st_ino,
        )


def test_read_only_descriptors_can_be_flushed(tmp_path: Path) -> None:
    (tmp_path / "data").write_bytes(b"x")
    fd = hostfs.open(tmp_path / "data", os.O_RDONLY)
    try:
        hostfs.fsync(fd)
    finally:
        os.close(fd)


def test_exclusive_create_and_link_never_overwrite(tmp_path: Path) -> None:
    with _directory(tmp_path) as directory:
        _create(directory, "a", b"a")
        _create(directory, "b", b"b")
        with pytest.raises(FileExistsError):
            _create(directory, "a", b"z")
        with pytest.raises(FileExistsError):
            hostfs.link("a", "b", src_dir_fd=directory, dst_dir_fd=directory)
        hostfs.link("a", "c", src_dir_fd=directory, dst_dir_fd=directory)

        assert (tmp_path / "b").read_bytes() == b"b"
        assert hostfs.stat("c", dir_fd=directory).st_nlink == 2


def test_replace_and_unlink_work_while_the_file_is_open(tmp_path: Path) -> None:
    with _directory(tmp_path) as directory:
        _create(directory, "old", b"old")
        _create(directory, "new", b"new")
        reader = hostfs.open("old", os.O_RDONLY, dir_fd=directory)
        try:
            hostfs.replace("new", "old", src_dir_fd=directory, dst_dir_fd=directory)
            assert os.read(reader, 16) == b"old"
        finally:
            os.close(reader)
        assert (tmp_path / "old").read_bytes() == b"new"

        hostfs.unlink("old", dir_fd=directory)
        with pytest.raises(FileNotFoundError):
            hostfs.stat("old", dir_fd=directory)
        with hostfs.scandir(directory) as entries:
            assert [entry.name for entry in entries] == []


def test_redirecting_entries_are_never_followed(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "secret").write_bytes(b"secret")
    root = tmp_path / "root"
    root.mkdir()
    if sys.platform == "win32":
        import _winapi  # junctions need no privilege, unlike symlinks

        _winapi.CreateJunction(str(target), str(root / "link"))
    else:
        os.symlink(target, root / "link")

    with _directory(root) as directory:
        assert stat.S_ISLNK(hostfs.stat("link", dir_fd=directory, follow_symlinks=False).st_mode)
        with pytest.raises(OSError):
            hostfs.open(
                "link",
                os.O_RDONLY | hostfs.O_DIRECTORY | hostfs.O_NOFOLLOW,
                dir_fd=directory,
            )
    with pytest.raises(OSError):
        with _directory(root / "link"):
            pass


def test_access_granted_to_others_is_visible_in_mode_bits(
    tmp_path: Path, share_with_others
) -> None:
    with _directory(tmp_path) as directory:
        _create(directory, "data", b"x")
    share_with_others(tmp_path / "data")
    assert hostfs.stat(tmp_path / "data").st_mode & 0o044
    hostfs.make_private(tmp_path / "data", directory=False)
    assert not hostfs.stat(tmp_path / "data").st_mode & 0o077


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path aliasing rules")
@pytest.mark.parametrize("name", ["..", "a\\b", "a/b", "a:stream", "NUL", "trailing.", "space "])
def test_names_that_could_redirect_or_alias_are_refused(tmp_path: Path, name: str) -> None:
    with _directory(tmp_path) as directory:
        with pytest.raises(OSError):
            hostfs.stat(name, dir_fd=directory)


def test_vm_stat_without_a_page_size_never_raises() -> None:
    assert parse_vm_stat("garbage") is None


async def test_retry_wait_outlasts_a_timer_that_fires_early(monkeypatch) -> None:
    loop = asyncio.get_running_loop()
    real_sleep = asyncio.sleep
    calls: list[float] = []

    async def early_sleep(delay: float) -> None:
        calls.append(delay)
        await real_sleep(delay / 2 if len(calls) == 1 else delay)

    monkeypatch.setattr(asyncio, "sleep", early_sleep)
    error = ProviderRateLimitError("throttled", provider_id="p", retry_after_seconds=0.05)
    started = loop.time()
    assert await RetryPolicy().wait(error, 1)
    assert loop.time() - started >= 0.05
    assert len(calls) >= 2


def test_ownership_is_reported_and_enforced_by_discovery(tmp_path: Path, monkeypatch) -> None:
    state_dir = tmp_path / "state"
    ensure_state_dir(state_dir)
    assert hostfs.owned_by_current_user(state_dir)

    monkeypatch.setattr(hostfs, "owned_by_current_user", lambda path: False)
    with pytest.raises(MetadataPermissionError, match="another user"):
        ensure_state_dir(state_dir)


@pytest.mark.skipif(sys.platform != "win32", reason="changing owner needs root on POSIX")
def test_a_file_owned_by_another_account_is_not_ours(tmp_path: Path) -> None:
    path = tmp_path / "data"
    path.write_bytes(b"x")
    assert hostfs.owned_by_current_user(path)
    command = ["icacls", str(path), "/setowner", "*S-1-5-19"]
    subprocess.run(command, check=True, capture_output=True)
    assert not hostfs.owned_by_current_user(path)
