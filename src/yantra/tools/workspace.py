"""Bounded, root-relative workspace file access with checked atomic writes.

Scope
-----
This module implements the F06 primitives from the approved specification
(dream_build.md §9.3 local filesystem tools and §9.7 workspace concurrency):

* an owner-selected, canonicalized workspace root with a recorded filesystem
  identity that is revalidated on every operation;
* bounded regular-file reads (per-file and batch byte/file-count limits);
* bounded create/replace writes that stage in the same directory, revalidate
  the target (identity and expected content digest) immediately before a
  single atomic commit, and report before/after hashes and byte counts;
* a bounded in-process per-path lease that serializes conflicting writes made
  through the same owner and root identity.

What this module deliberately does not claim
--------------------------------------------
* It is not an OS sandbox and does not isolate a process from the host.
* It cannot protect against an arbitrary hostile process running as the same
  user; safe relative opens only remove the classic path-validation and
  symlink-following classes of race for callers that are trusted code.
* It cannot make an external editor honor the lease. Replacing a file behind
  the lease is detected through the expected-digest recheck at commit time,
  which is conflict detection, not a universal compare-and-swap.
* Cross-platform behavior is capability-discovered. Where the host lacks
  verified dir-relative, no-follow opens the module fails closed instead of
  simulating safety.

The public surface is data-only: callers pass relative path strings and
bytes, and receive immutable result data. No file descriptors or callbacks
cross the boundary.
"""

from __future__ import annotations

import errno as errno_module
import hashlib
import math
import os
import stat as stat_module
import threading
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Final, NoReturn
from uuid import UUID, uuid4

from yantra.core.errors import YantraError

DEFAULT_MAX_READ_BYTES: Final = 1_048_576
DEFAULT_MAX_WRITE_BYTES: Final = 1_048_576
DEFAULT_MAX_BATCH_FILES: Final = 64
DEFAULT_MAX_BATCH_TOTAL_BYTES: Final = 8_388_608
DEFAULT_LEASE_WAIT_SECONDS: Final = 5.0
DEFAULT_MAX_LEASE_ENTRIES: Final = 4096
DEFAULT_MAX_PATH_COMPONENTS: Final = 64
DEFAULT_MAX_PATH_LENGTH: Final = 4096

_STAGING_PREFIX: Final = ".yantra-ws-"
_STAGING_SUFFIX: Final = ".tmp"
_READ_CHUNK_BYTES: Final = 65_536
_DIGEST_PATTERN_LENGTH: Final = 64


# ---------------------------------------------------------------------------
# Errors: bounded, payload-free, and never containing an absolute host path.
# ---------------------------------------------------------------------------


class WorkspaceError(YantraError):
    """Base class for all scoped-workspace failures."""

    code = "workspace_error"


class WorkspaceInvalidRequestError(WorkspaceError):
    """The caller supplied a path, digest, or limit that violates the contract."""

    code = "workspace_invalid_request"


class WorkspaceUnsupportedError(WorkspaceError):
    """The host cannot provide the verified primitives this operation requires."""

    code = "workspace_unsupported"


class WorkspacePathRejectedError(WorkspaceInvalidRequestError):
    """A relative path contains a forbidden or ambiguous component."""

    code = "workspace_path_rejected"


class WorkspaceRootChangedError(WorkspaceError):
    """The canonical root's filesystem identity changed after selection."""

    code = "workspace_root_changed"


class WorkspaceSymlinkRejectedError(WorkspaceError):
    """A symlink was encountered where a real directory or regular file is required."""

    code = "workspace_symlink_rejected"


class WorkspaceNotRegularFileError(WorkspaceError):
    """The target exists but is not a regular file (device, FIFO, socket, ...)."""

    code = "workspace_not_regular_file"


class WorkspaceNotFoundError(WorkspaceError):
    """The requested relative file does not exist."""

    code = "workspace_not_found"


class WorkspaceConflictError(WorkspaceError):
    """The target changed underneath the operation or violated create-only mode."""

    code = "workspace_conflict"


class WorkspaceDigestMismatchError(WorkspaceConflictError):
    """The current content digest did not match the caller's expected digest."""

    code = "workspace_digest_mismatch"


class WorkspaceLimitExceededError(WorkspaceError):
    """A configured byte, file-count, or path limit was exceeded."""

    code = "workspace_limit_exceeded"


class WorkspaceLeaseTimeoutError(WorkspaceError):
    """The bounded per-path lease could not be acquired in time."""

    code = "workspace_lease_timeout"


class WorkspaceIOError(WorkspaceError):
    """An underlying filesystem operation failed; details are intentionally opaque."""

    code = "workspace_io_error"


# ---------------------------------------------------------------------------
# Capability discovery and limits.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkspaceCapabilities:
    """Verified host primitives backing scoped workspace operations."""

    dirfd_relative_io: bool
    no_follow: bool
    directory_flag: bool
    nonblocking_open: bool
    atomic_replace: bool
    atomic_link: bool
    fsync_file: bool
    fsync_directory: bool

    @property
    def safe_relative_io(self) -> bool:
        """Whether dir-relative, no-follow opens can be verified on this host."""
        return self.dirfd_relative_io and self.no_follow and self.directory_flag

    @property
    def safe_read(self) -> bool:
        return self.safe_relative_io

    @property
    def safe_create(self) -> bool:
        return self.safe_relative_io and self.atomic_link

    @property
    def safe_replace(self) -> bool:
        return self.safe_relative_io and self.atomic_replace


def _detect_capabilities() -> WorkspaceCapabilities:
    """Probe interpreter-level support; this is not a per-filesystem proof."""
    dirfd_relative_io = os.open in os.supports_dir_fd
    atomic_replace = os.rename in os.supports_dir_fd
    return WorkspaceCapabilities(
        dirfd_relative_io=dirfd_relative_io,
        no_follow=hasattr(os, "O_NOFOLLOW"),
        directory_flag=hasattr(os, "O_DIRECTORY"),
        nonblocking_open=hasattr(os, "O_NONBLOCK"),
        atomic_replace=atomic_replace,
        atomic_link=os.link in os.supports_dir_fd,
        fsync_file=os.fsync in os.supports_fd,
        fsync_directory=os.fsync in os.supports_fd,
    )


def workspace_capabilities() -> WorkspaceCapabilities:
    """Return the capabilities of the current host/interpreter."""
    return _detect_capabilities()


@dataclass(frozen=True)
class WorkspaceLimits:
    """Structured bounds applied to every scoped workspace operation."""

    max_read_bytes: int = DEFAULT_MAX_READ_BYTES
    max_write_bytes: int = DEFAULT_MAX_WRITE_BYTES
    max_batch_files: int = DEFAULT_MAX_BATCH_FILES
    max_batch_total_bytes: int = DEFAULT_MAX_BATCH_TOTAL_BYTES
    lease_wait_seconds: float = DEFAULT_LEASE_WAIT_SECONDS
    max_lease_entries: int = DEFAULT_MAX_LEASE_ENTRIES
    max_path_components: int = DEFAULT_MAX_PATH_COMPONENTS
    max_path_length: int = DEFAULT_MAX_PATH_LENGTH

    def __post_init__(self) -> None:
        for name in (
            "max_read_bytes",
            "max_write_bytes",
            "max_batch_files",
            "max_batch_total_bytes",
            "max_lease_entries",
            "max_path_components",
            "max_path_length",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise WorkspaceInvalidRequestError(f"{name} must be a positive integer")
        if not 0 < self.lease_wait_seconds <= threading.TIMEOUT_MAX or not math.isfinite(
            self.lease_wait_seconds
        ):
            raise WorkspaceInvalidRequestError("lease_wait_seconds exceeds the supported range")


# ---------------------------------------------------------------------------
# Results: immutable data returned to callers.
# ---------------------------------------------------------------------------


class WorkspaceWriteMode(StrEnum):
    """Explicit create-versus-replace choice for a bounded write."""

    CREATE = "create"
    REPLACE = "replace"


@dataclass(frozen=True)
class WorkspaceReadResult:
    """One bounded regular-file read."""

    relative_path: str
    data: bytes
    sha256: str
    byte_count: int


@dataclass(frozen=True)
class WorkspaceWriteResult:
    """Outcome of a checked atomic write including before/after facts."""

    relative_path: str
    mode: WorkspaceWriteMode
    created: bool
    before_sha256: str | None
    after_sha256: str
    before_bytes: int | None
    after_bytes: int
    atomic_commit: bool
    fsync_file: bool
    fsync_directory: bool
    staging_cleaned: bool


# ---------------------------------------------------------------------------
# Path normalization.
# ---------------------------------------------------------------------------


def normalize_relative_path(relative_path: str, *, limits: WorkspaceLimits) -> tuple[str, ...]:
    """Return validated path components or raise a bounded rejection.

    Conservative portability rules: absolute paths, drive letters, UNC roots,
    backslashes, colons, NULs, empty segments, and both dot components are
    rejected even on POSIX, so a path that validates here cannot be reinterpreted
    as an absolute or aliased path on another platform.
    """
    if not relative_path:
        raise WorkspacePathRejectedError("relative path is empty")
    if len(relative_path) > limits.max_path_length:
        raise WorkspaceLimitExceededError("relative path exceeds the length limit")
    if "\x00" in relative_path:
        raise WorkspacePathRejectedError("relative path contains a NUL byte")
    if relative_path.startswith(("/", "\\")):
        raise WorkspacePathRejectedError("absolute paths are not permitted")
    if "\\" in relative_path:
        raise WorkspacePathRejectedError("backslash path separators are not permitted")
    if ":" in relative_path:
        raise WorkspacePathRejectedError("drive letters and stream aliases are not permitted")

    components = relative_path.split("/")
    if len(components) > limits.max_path_components:
        raise WorkspaceLimitExceededError("relative path exceeds the component limit")
    for component in components:
        if component in ("", ".", ".."):
            raise WorkspacePathRejectedError("empty or dot path components are not permitted")
    return tuple(components)


def _validate_digest(expected_sha256: str) -> str:
    if len(expected_sha256) != _DIGEST_PATTERN_LENGTH:
        raise WorkspaceInvalidRequestError("expected digest must be a 64-character hex string")
    if any(char not in "0123456789abcdef" for char in expected_sha256):
        raise WorkspaceInvalidRequestError("expected digest must be lowercase hexadecimal")
    return expected_sha256


def _digest_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Bounded per-path lease.
# ---------------------------------------------------------------------------

_LeaseKey = tuple[UUID, int, int]


class _LeaseEntry:
    __slots__ = ("lock", "references")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.references = 0


class _LeaseRegistry:
    """Process-wide registry so independent roots for one owner coordinate."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[_LeaseKey, _LeaseEntry] = {}

    def acquire(self, key: _LeaseKey, *, wait_seconds: float, max_entries: int) -> _LeaseEntry:
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                if len(self._entries) >= max_entries:
                    raise WorkspaceLimitExceededError("workspace lease table is saturated")
                entry = _LeaseEntry()
                self._entries[key] = entry
            entry.references += 1
        if not entry.lock.acquire(timeout=wait_seconds):
            with self._guard:
                entry.references -= 1
                if entry.references == 0:
                    self._entries.pop(key, None)
            raise WorkspaceLeaseTimeoutError("timed out acquiring the workspace lease")
        return entry

    def release(self, key: _LeaseKey, entry: _LeaseEntry) -> None:
        entry.lock.release()
        with self._guard:
            entry.references -= 1
            if entry.references == 0:
                self._entries.pop(key, None)


_LEASES: Final = _LeaseRegistry()


class _WorkspaceLease(AbstractContextManager["_WorkspaceLease"]):
    """Bounded lease held for the duration of one conflicting write."""

    def __init__(
        self,
        registry: _LeaseRegistry,
        key: _LeaseKey,
        *,
        wait_seconds: float,
        max_entries: int,
    ) -> None:
        self._registry = registry
        self._key = key
        self._wait_seconds = wait_seconds
        self._max_entries = max_entries
        self._entry: _LeaseEntry | None = None

    def __enter__(self) -> _WorkspaceLease:
        self._entry = self._registry.acquire(
            self._key,
            wait_seconds=self._wait_seconds,
            max_entries=self._max_entries,
        )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        entry = self._entry
        self._entry = None
        if entry is not None:
            self._registry.release(self._key, entry)


# ---------------------------------------------------------------------------
# OS error mapping.
# ---------------------------------------------------------------------------

_ELOOP: Final = getattr(errno_module, "ELOOP", 40)
_ENOTDIR: Final = errno_module.ENOTDIR
_ENOENT: Final = errno_module.ENOENT
_EEXIST: Final = errno_module.EEXIST
_EXDEV: Final = errno_module.EXDEV


def _raise_os_error(exc: OSError, relative_path: str) -> NoReturn:
    """Translate an errno into a bounded, path-free-as-possible error."""
    code = exc.errno
    if code in (_ELOOP,):
        raise WorkspaceSymlinkRejectedError(
            f"a symlink was encountered while resolving {relative_path!r}"
        ) from None
    if code == _ENOENT:
        raise WorkspaceNotFoundError(f"{relative_path!r} does not exist") from None
    if code == _EEXIST:
        raise WorkspaceConflictError(f"{relative_path!r} already exists") from None
    if code == _ENOTDIR:
        raise WorkspaceNotRegularFileError(
            f"a path component of {relative_path!r} is not a directory"
        ) from None
    if code == _EXDEV:
        raise WorkspaceUnsupportedError("cross-device staging is not permitted") from None
    raise WorkspaceIOError(f"filesystem operation failed for {relative_path!r}") from None


# ---------------------------------------------------------------------------
# Workspace root.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RootIdentity:
    """Stable identity of the selected root: device plus inode."""

    device: int
    inode: int


class WorkspaceRoot:
    """An owner-scoped, canonical workspace root guarded by verified opens."""

    def __init__(
        self,
        canonical_path: Path,
        *,
        owner_id: UUID,
        identity: RootIdentity,
        limits: WorkspaceLimits,
        capabilities: WorkspaceCapabilities,
        lease_registry: _LeaseRegistry = _LEASES,
    ) -> None:
        self._path = canonical_path
        self._owner_id = owner_id
        self._identity = identity
        self._limits = limits
        self._capabilities = capabilities
        self._leases = lease_registry

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        *,
        owner_id: UUID,
        limits: WorkspaceLimits | None = None,
    ) -> WorkspaceRoot:
        """Select and canonicalize an operator-chosen root, recording its identity.

        Fails closed when the host cannot provide dir-relative, no-follow opens.
        """
        capabilities = _detect_capabilities()
        if not capabilities.safe_relative_io:
            raise WorkspaceUnsupportedError(
                "verified dir-relative no-follow opens are unavailable on this host"
            )
        effective_limits = limits or WorkspaceLimits()
        try:
            canonical = Path(root).resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError):
            raise WorkspaceNotFoundError("workspace root does not exist") from None
        except OSError:
            raise WorkspaceIOError("workspace root cannot be canonicalized") from None
        if not canonical.is_dir():
            raise WorkspaceInvalidRequestError("workspace root must be a directory")
        try:
            root_stat = os.stat(canonical, follow_symlinks=False)
        except OSError:
            raise WorkspaceIOError("workspace root cannot be inspected") from None
        if not stat_module.S_ISDIR(root_stat.st_mode):
            raise WorkspaceInvalidRequestError("workspace root must be a directory")
        return cls(
            canonical,
            owner_id=owner_id,
            identity=RootIdentity(device=root_stat.st_dev, inode=root_stat.st_ino),
            limits=effective_limits,
            capabilities=capabilities,
        )

    @property
    def owner_id(self) -> UUID:
        return self._owner_id

    @property
    def canonical_path(self) -> str:
        """Operator-facing canonical root path; never embedded in error messages."""
        return str(self._path)

    @property
    def identity(self) -> RootIdentity:
        return self._identity

    @property
    def limits(self) -> WorkspaceLimits:
        return self._limits

    @property
    def capabilities(self) -> WorkspaceCapabilities:
        return self._capabilities

    # -- root / directory descriptor helpers --------------------------------

    def _require(self, *, need: str) -> None:
        caps = self._capabilities
        if not caps.safe_relative_io:
            raise WorkspaceUnsupportedError(
                "verified dir-relative no-follow opens are unavailable on this host"
            )
        if need == "create" and not caps.safe_create:
            raise WorkspaceUnsupportedError("atomic create is unavailable on this host")
        if need == "replace" and not caps.safe_replace:
            raise WorkspaceUnsupportedError("atomic replacement is unavailable on this host")

    def _open_root_fd(self) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = os.open(self._path, flags)
        except OSError as exc:
            _raise_os_error(exc, "<root>")
        try:
            observed = os.fstat(fd)
        except OSError:
            os.close(fd)
            raise WorkspaceIOError("workspace root cannot be revalidated") from None
        if not stat_module.S_ISDIR(observed.st_mode):
            os.close(fd)
            raise WorkspaceRootChangedError("workspace root is no longer a directory")
        if (observed.st_dev, observed.st_ino) != (self._identity.device, self._identity.inode):
            os.close(fd)
            raise WorkspaceRootChangedError("workspace root identity changed")
        return fd

    def _open_parent_fd(self, components: tuple[str, ...], relative_path: str) -> int:
        current = self._open_root_fd()
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            dir_flags |= os.O_CLOEXEC
        try:
            for component in components[:-1]:
                try:
                    observed = os.stat(component, dir_fd=current, follow_symlinks=False)
                except OSError as exc:
                    _raise_os_error(exc, relative_path)
                if stat_module.S_ISLNK(observed.st_mode):
                    raise WorkspaceSymlinkRejectedError(
                        f"a symlink was encountered while resolving {relative_path!r}"
                    )
                if not stat_module.S_ISDIR(observed.st_mode):
                    raise WorkspaceNotRegularFileError(
                        f"a path component of {relative_path!r} is not a directory"
                    )
                try:
                    next_fd = os.open(component, dir_flags, dir_fd=current)
                except OSError as exc:
                    _raise_os_error(exc, relative_path)
                os.close(current)
                current = next_fd
            return current
        except BaseException:
            os.close(current)
            raise

    # -- read ---------------------------------------------------------------

    def read(
        self,
        relative_path: str,
        *,
        max_bytes: int | None = None,
    ) -> WorkspaceReadResult:
        """Read one regular file, bounded by bytes."""
        self._require(need="read")
        cap = self._limits.max_read_bytes if max_bytes is None else max_bytes
        if cap < 1:
            raise WorkspaceInvalidRequestError("max_bytes must be a positive integer")
        cap = min(cap, self._limits.max_read_bytes)
        components = normalize_relative_path(relative_path, limits=self._limits)
        normalized = "/".join(components)
        parent_fd = self._open_parent_fd(components, normalized)
        try:
            data = self._read_regular(parent_fd, components[-1], normalized, cap)
        finally:
            os.close(parent_fd)
        return WorkspaceReadResult(
            relative_path=normalized,
            data=data,
            sha256=_digest_bytes(data),
            byte_count=len(data),
        )

    def read_files(
        self,
        relative_paths: tuple[str, ...] | list[str],
        *,
        max_bytes_per_file: int | None = None,
        max_total_bytes: int | None = None,
    ) -> tuple[WorkspaceReadResult, ...]:
        """Read several files under a bounded file count and aggregate byte cap."""
        self._require(need="read")
        if len(relative_paths) > self._limits.max_batch_files:
            raise WorkspaceLimitExceededError("batch exceeds the file-count limit")
        paths = tuple(relative_paths)
        per_file = self._limits.max_read_bytes if max_bytes_per_file is None else max_bytes_per_file
        total_cap = (
            self._limits.max_batch_total_bytes if max_total_bytes is None else max_total_bytes
        )
        per_file = min(per_file, self._limits.max_read_bytes)
        total_cap = min(total_cap, self._limits.max_batch_total_bytes)
        if per_file < 1 or total_cap < 1:
            raise WorkspaceInvalidRequestError("batch byte limits must be positive")
        results: list[WorkspaceReadResult] = []
        consumed = 0
        for path in paths:
            remaining = total_cap - consumed
            if remaining < 1:
                raise WorkspaceLimitExceededError("batch exceeds the aggregate byte limit")
            result = self.read(path, max_bytes=min(per_file, remaining))
            consumed += result.byte_count
            results.append(result)
        return tuple(results)

    def _read_regular(self, parent_fd: int, name: str, relative_path: str, cap: int) -> bytes:
        try:
            observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError as exc:
            _raise_os_error(exc, relative_path)
        if stat_module.S_ISLNK(observed.st_mode):
            raise WorkspaceSymlinkRejectedError(
                f"a symlink was encountered while resolving {relative_path!r}"
            )
        if not stat_module.S_ISREG(observed.st_mode):
            raise WorkspaceNotRegularFileError(f"{relative_path!r} is not a regular file")
        open_flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            open_flags |= os.O_CLOEXEC
        if hasattr(os, "O_NONBLOCK"):
            open_flags |= os.O_NONBLOCK
        try:
            fd = os.open(name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            _raise_os_error(exc, relative_path)
        try:
            opened = os.fstat(fd)
            if not stat_module.S_ISREG(opened.st_mode):
                raise WorkspaceNotRegularFileError(f"{relative_path!r} is not a regular file")
            if (opened.st_dev, opened.st_ino) != (observed.st_dev, observed.st_ino):
                raise WorkspaceConflictError(f"{relative_path!r} changed while it was being opened")
            return self._read_bounded(fd, relative_path, cap)
        finally:
            os.close(fd)

    def _read_bounded(self, fd: int, relative_path: str, cap: int) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            request = min(_READ_CHUNK_BYTES, cap - total + 1)
            try:
                chunk = os.read(fd, request)
            except OSError:
                raise WorkspaceIOError(f"read failed for {relative_path!r}") from None
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise WorkspaceLimitExceededError(f"{relative_path!r} exceeds the read byte limit")
            chunks.append(chunk)
        return b"".join(chunks)

    # -- write --------------------------------------------------------------

    def write(
        self,
        relative_path: str,
        data: bytes,
        *,
        mode: WorkspaceWriteMode,
        expected_sha256: str | None = None,
        max_bytes: int | None = None,
    ) -> WorkspaceWriteResult:
        """Stage and atomically commit a bounded create or replace.

        ``CREATE`` requires the target to be absent and takes no expected digest.
        ``REPLACE`` requires an existing regular file whose current digest equals
        ``expected_sha256``; the digest and file identity are rechecked at commit.
        """
        if mode is WorkspaceWriteMode.CREATE:
            self._require(need="create")
        elif mode is WorkspaceWriteMode.REPLACE:
            self._require(need="replace")
        else:
            raise WorkspaceInvalidRequestError("write mode must select create or replace")
        payload = bytes(data)
        cap = self._limits.max_write_bytes if max_bytes is None else max_bytes
        if cap < 1:
            raise WorkspaceInvalidRequestError("max_bytes must be a positive integer")
        cap = min(cap, self._limits.max_write_bytes)
        if len(payload) > cap:
            raise WorkspaceLimitExceededError("payload exceeds the write byte limit")
        if mode is WorkspaceWriteMode.CREATE:
            if expected_sha256 is not None:
                raise WorkspaceInvalidRequestError("create mode does not accept an expected digest")
            expected = None
        else:
            if expected_sha256 is None:
                raise WorkspaceInvalidRequestError("replace mode requires an expected digest")
            expected = _validate_digest(expected_sha256)

        components = normalize_relative_path(relative_path, limits=self._limits)
        normalized = "/".join(components)
        lease = _WorkspaceLease(
            self._leases,
            (self._owner_id, self._identity.device, self._identity.inode),
            wait_seconds=self._limits.lease_wait_seconds,
            max_entries=self._limits.max_lease_entries,
        )
        with lease:
            parent_fd = self._open_parent_fd(components, normalized)
            try:
                return self._write_locked(
                    parent_fd,
                    components[-1],
                    normalized,
                    payload,
                    mode=mode,
                    expected=expected,
                    cap=cap,
                )
            finally:
                os.close(parent_fd)

    def _write_locked(
        self,
        parent_fd: int,
        name: str,
        relative_path: str,
        payload: bytes,
        *,
        mode: WorkspaceWriteMode,
        expected: str | None,
        cap: int,
    ) -> WorkspaceWriteResult:
        target_identity, before_digest, before_bytes = self._inspect_target(
            parent_fd, name, relative_path, mode=mode, expected=expected, cap=cap
        )

        staging_name = f"{_STAGING_PREFIX}{uuid4().hex}{_STAGING_SUFFIX}"
        committed = False
        staging_created = False
        staging_cleaned = False
        fsync_file = False
        fsync_directory = False
        try:
            staging_fd = self._create_staging(parent_fd, staging_name, relative_path)
            staging_created = True
            try:
                self._write_all(staging_fd, payload, relative_path)
                fsync_file = self._fsync(staging_fd, relative_path, required=True)
            finally:
                os.close(staging_fd)

            self._revalidate_before_commit(
                parent_fd,
                name,
                relative_path,
                mode=mode,
                expected=expected,
                target_identity=target_identity,
                cap=cap,
            )

            current_parent = self._open_parent_fd(tuple(relative_path.split("/")), relative_path)
            try:
                old_stat = os.fstat(parent_fd)
                new_stat = os.fstat(current_parent)
                if not os.path.samestat(old_stat, new_stat):
                    raise WorkspaceConflictError("workspace parent directory changed before commit")
            finally:
                os.close(current_parent)

            if mode is WorkspaceWriteMode.CREATE:
                self._commit_create(parent_fd, staging_name, name, relative_path)
                committed = True
                staging_cleaned = self._remove_staging(parent_fd, staging_name)
                fsync_directory = self._fsync(parent_fd, relative_path, required=False)
            else:
                self._commit_replace(parent_fd, staging_name, name, relative_path)
                committed = True
                staging_cleaned = True
                fsync_directory = self._fsync(parent_fd, relative_path, required=False)
        finally:
            if staging_created and not committed:
                self._remove_staging(parent_fd, staging_name)

        return WorkspaceWriteResult(
            relative_path=relative_path,
            mode=mode,
            created=mode is WorkspaceWriteMode.CREATE,
            before_sha256=before_digest,
            after_sha256=_digest_bytes(payload),
            before_bytes=before_bytes,
            after_bytes=len(payload),
            atomic_commit=True,
            fsync_file=fsync_file,
            fsync_directory=fsync_directory,
            staging_cleaned=staging_cleaned,
        )

    def _inspect_target(
        self,
        parent_fd: int,
        name: str,
        relative_path: str,
        *,
        mode: WorkspaceWriteMode,
        expected: str | None,
        cap: int,
    ) -> tuple[tuple[int, int] | None, str | None, int | None]:
        try:
            observed = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            if mode is WorkspaceWriteMode.CREATE:
                return None, None, None
            raise WorkspaceNotFoundError(
                f"replacement target {relative_path!r} does not exist"
            ) from None
        except OSError as exc:
            _raise_os_error(exc, relative_path)
        if stat_module.S_ISLNK(observed.st_mode):
            raise WorkspaceSymlinkRejectedError(
                f"a symlink was encountered while resolving {relative_path!r}"
            )
        if not stat_module.S_ISREG(observed.st_mode):
            raise WorkspaceNotRegularFileError(f"{relative_path!r} is not a regular file")
        if mode is WorkspaceWriteMode.CREATE:
            raise WorkspaceConflictError(f"{relative_path!r} already exists")
        if observed.st_size > cap:
            raise WorkspaceLimitExceededError(f"existing {relative_path!r} exceeds the byte limit")
        open_flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            open_flags |= os.O_CLOEXEC
        if hasattr(os, "O_NONBLOCK"):
            open_flags |= os.O_NONBLOCK
        try:
            fd = os.open(name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            _raise_os_error(exc, relative_path)
        try:
            opened = os.fstat(fd)
            if not stat_module.S_ISREG(opened.st_mode):
                raise WorkspaceNotRegularFileError(f"{relative_path!r} is not a regular file")
            if (opened.st_dev, opened.st_ino) != (observed.st_dev, observed.st_ino):
                raise WorkspaceConflictError(
                    f"{relative_path!r} changed while it was being inspected"
                )
            current = self._read_bounded(fd, relative_path, cap)
        finally:
            os.close(fd)
        digest = _digest_bytes(current)
        if expected is None or digest != expected:
            raise WorkspaceDigestMismatchError(
                f"expected content digest does not match {relative_path!r}"
            )
        return (opened.st_dev, opened.st_ino), digest, len(current)

    def _create_staging(self, parent_fd: int, staging_name: str, relative_path: str) -> int:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            return os.open(staging_name, flags, 0o600, dir_fd=parent_fd)
        except OSError:
            raise WorkspaceIOError(f"staging failed for {relative_path!r}") from None

    def _write_all(self, fd: int, payload: bytes, relative_path: str) -> None:
        view = memoryview(payload)
        while view:
            try:
                written = os.write(fd, view)
            except OSError:
                raise WorkspaceIOError(f"write failed for {relative_path!r}") from None
            if written <= 0:
                raise WorkspaceIOError(f"short write for {relative_path!r}")
            view = view[written:]

    def _fsync(self, fd: int, relative_path: str, *, required: bool) -> bool:
        """Flush a descriptor; required file flushes abort, directory flushes degrade."""
        try:
            os.fsync(fd)
        except OSError:
            if required:
                raise WorkspaceIOError(f"durability flush failed for {relative_path!r}") from None
            return False
        return True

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
        if mode is WorkspaceWriteMode.CREATE:
            try:
                os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return
            except OSError as exc:
                _raise_os_error(exc, relative_path)
            raise WorkspaceConflictError(f"{relative_path!r} appeared before commit")

        assert expected is not None  # guaranteed by caller
        open_flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            open_flags |= os.O_CLOEXEC
        if hasattr(os, "O_NONBLOCK"):
            open_flags |= os.O_NONBLOCK
        try:
            fd = os.open(name, open_flags, dir_fd=parent_fd)
        except OSError as exc:
            _raise_os_error(exc, relative_path)
        try:
            observed = os.fstat(fd)
            if not stat_module.S_ISREG(observed.st_mode):
                raise WorkspaceNotRegularFileError(f"{relative_path!r} is not a regular file")
            if (
                target_identity is not None
                and (
                    observed.st_dev,
                    observed.st_ino,
                )
                != target_identity
            ):
                raise WorkspaceConflictError(f"{relative_path!r} was replaced before commit")
            current = self._read_bounded(fd, relative_path, cap)
        finally:
            os.close(fd)
        if _digest_bytes(current) != expected:
            raise WorkspaceDigestMismatchError(
                f"expected content digest does not match {relative_path!r}"
            )

    def _commit_create(
        self, parent_fd: int, staging_name: str, name: str, relative_path: str
    ) -> None:
        try:
            os.link(staging_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == _EEXIST:
                raise WorkspaceConflictError(f"{relative_path!r} already exists") from None
            raise WorkspaceIOError(f"atomic create failed for {relative_path!r}") from None

    def _commit_replace(
        self, parent_fd: int, staging_name: str, name: str, relative_path: str
    ) -> None:
        try:
            os.replace(staging_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError:
            raise WorkspaceIOError(f"atomic replace failed for {relative_path!r}") from None

    def _remove_staging(self, parent_fd: int, staging_name: str) -> bool:
        try:
            os.unlink(staging_name, dir_fd=parent_fd)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True


__all__ = [
    "DEFAULT_LEASE_WAIT_SECONDS",
    "DEFAULT_MAX_BATCH_FILES",
    "DEFAULT_MAX_BATCH_TOTAL_BYTES",
    "DEFAULT_MAX_PATH_COMPONENTS",
    "DEFAULT_MAX_PATH_LENGTH",
    "DEFAULT_MAX_READ_BYTES",
    "DEFAULT_MAX_WRITE_BYTES",
    "RootIdentity",
    "WorkspaceCapabilities",
    "WorkspaceConflictError",
    "WorkspaceDigestMismatchError",
    "WorkspaceError",
    "WorkspaceIOError",
    "WorkspaceInvalidRequestError",
    "WorkspaceLeaseTimeoutError",
    "WorkspaceLimitExceededError",
    "WorkspaceLimits",
    "WorkspaceNotFoundError",
    "WorkspaceNotRegularFileError",
    "WorkspacePathRejectedError",
    "WorkspaceReadResult",
    "WorkspaceRoot",
    "WorkspaceRootChangedError",
    "WorkspaceSymlinkRejectedError",
    "WorkspaceUnsupportedError",
    "WorkspaceWriteMode",
    "WorkspaceWriteResult",
    "normalize_relative_path",
    "workspace_capabilities",
]
