"""POSIX backend: the :mod:`os` functions themselves."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable

O_BINARY: int = getattr(os, "O_BINARY", 0)
O_CLOEXEC: int = getattr(os, "O_CLOEXEC", 0)
O_DIRECTORY: int = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)

fstat = os.fstat
fsync = os.fsync
link = os.link
lstat = os.lstat
mkdir = os.mkdir
open = os.open
rename = os.rename
replace = os.replace
scandir = os.scandir
stat = os.stat
unlink = os.unlink

_BLOCK_SIZE_BYTES = 512


def supports_dir_fd(*functions: Callable[..., object]) -> bool:
    """Whether every function accepts ``dir_fd`` on this interpreter."""
    return all(function in os.supports_dir_fd for function in functions)


def supports_descriptor_scan() -> bool:
    """Whether :func:`scandir` accepts an open directory descriptor."""
    return os.scandir in os.supports_fd


def allocated_bytes(descriptor: int, observed: os.stat_result) -> int:
    """Return filesystem-reported allocated bytes; 0 means unproven."""
    blocks = getattr(observed, "st_blocks", 0)
    if not isinstance(blocks, int) or blocks <= 0:
        return 0
    return blocks * _BLOCK_SIZE_BYTES


def owned_by_current_user(path: str | os.PathLike[str]) -> bool:
    """Whether the entry itself (not a link target) belongs to this user."""
    if sys.platform == "win32":
        return False  # pragma: no cover - the Windows backend is used there
    return os.lstat(path).st_uid == os.getuid()


def make_private(path: str | os.PathLike[str], *, directory: bool) -> None:
    """Restrict an existing file or directory to its owner."""
    os.chmod(path, 0o700 if directory else 0o600)
