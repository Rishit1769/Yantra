"""Content-addressed artifact byte staging and atomic publication (dream_build.md §12.1, §12.8).

Scope
-----
This module implements the private filesystem half of the approved artifact
transaction protocol:

* bytes are written to a uniquely named staging file inside a private
  directory that is a child of the trusted artifact root, so staging and
  publication share one volume;
* the written size and SHA-256 digest are validated against the declared
  values, the file is flushed with ``fsync``, and only then is it published by
  one atomic hard link into a content-addressed path
  (``artifacts/<prefix>/<digest>``);
* an existing entry at the content address is never overwritten. Before it is
  treated as a duplicate, its bytes are read back and hashed, and its type,
  size, device and permissions are checked. Different bytes at the same
  address are a conflict, not a replace;
* a concurrent publication of identical bytes is proven the same way, so the
  losing writer returns a duplicate receipt instead of corrupting the winner;
* every failure removes the staging file this call created and leaves no
  published entry.

The result is an internal ``ArtifactByteReceipt`` (digest, size, portable
content reference and durability facts).

:class:`ArtifactByteReader` is the matching read-only half. It never writes,
creates, flushes or deletes anything, and it is not an enumeration API: a
caller must already hold the exact validated digest and recorded size and must
state a bounded read limit. Bytes are re-verified in full (entry type, device,
permissions, size and SHA-256) before they are returned. Metadata, lineage,
leases, orphan sweeping and physical cleanup remain separate units, and a read
through this module is never by itself authorization to disclose anything.

Blocking
--------
``ArtifactByteStager.stage`` performs blocking filesystem calls. Call it from a
worker thread; :func:`stage_artifact_bytes_async` offloads it to the default
bounded executor for event-loop callers.

Trust boundary
--------------
* The artifact root is an operator-chosen absolute path. Its ``(st_dev,
  st_ino)`` identity is recorded once and revalidated before every operation,
  so a replaced or remounted root is detected rather than followed.
* The staging and publication directories are the only children this module
  creates or opens, both relative to the verified root descriptor with
  ``O_DIRECTORY | O_NOFOLLOW``. A host that cannot provide dir-relative,
  no-follow opens and descriptor ``fsync`` fails closed.
* Staging and publication directories must be on the root's device and must
  not be group- or world-writable; the root must also be private on POSIX.
  Files are created ``0600`` with ``O_CREAT | O_EXCL | O_NOFOLLOW``.
* A digest is accepted only as exactly 64 lowercase hexadecimal characters.
  The content-address partition is derived from that validated value, so no
  caller-supplied path, prefix or relative path is ever opened.
* Publication uses a hard link, which is create-only: it fails if the target
  already exists and never replaces different bytes. Symlinks and non-regular
  files at any inspected path are refused, not followed.
* Error messages are bounded and contain no absolute host path, payload or
  credential.

What this module deliberately does not claim
--------------------------------------------
* No metadata transaction, lineage record, lease, tombstone, retention or
  orphan sweep is implemented here. Publication happens before the metadata
  commit by design; a crash between them leaves an orphan that a later sweep
  must collect after its grace period.
* It does not encrypt bytes; the specification relies on OS ACLs and volume
  encryption for the threat models where that is required.
* Windows and other hosts without verified directory-relative no-follow
  primitives and descriptor ``fsync`` are rejected, not emulated. macOS is the
  verified platform; Linux is expected to work but is not claimed here.
"""

from __future__ import annotations

import asyncio
import errno as errno_module
import hashlib
import os
import re
import stat as stat_module
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, NoReturn, Protocol, cast
from uuid import uuid4

from yantra.core.errors import YantraError

MIB: Final = 1024 * 1024

DEFAULT_MAX_ARTIFACT_BYTES: Final = 64 * MIB
MAX_ARTIFACT_BYTES: Final = 1024 * MIB
DEFAULT_WRITE_CHUNK_BYTES: Final = 1 * MIB
MAX_WRITE_CHUNK_BYTES: Final = 8 * MIB
READ_CHUNK_BYTES: Final = 1 * MIB

STAGING_DIRNAME: Final = ".staging"
BLOB_DIRNAME: Final = "artifacts"
STAGING_PREFIX: Final = ".stage-"
STAGING_SUFFIX: Final = ".partial"
STAGING_ATTEMPTS: Final = 4
# Each bounded sweep pass consumes at most ``limit * _SWEEP_SCAN_WINDOW_FACTOR``
# directory entries from a retained iterator, so a pass never materialises a
# whole directory and later passes continue where the previous one stopped.
_SWEEP_SCAN_WINDOW_FACTOR: Final = 8

DIRECTORY_MODE: Final = 0o700
FILE_MODE: Final = 0o600
_HEX_DIGITS: Final = frozenset("0123456789abcdef")
_DIGEST_LENGTH: Final = 64
_PRIVATE_WRITE_BITS: Final = 0o022
_PRIVATE_ENTRY_BITS: Final = 0o077
_STAGE_NAME: Final = re.compile(r"\.stage-[0-9a-f]{32}\.partial")
_DIGEST_ENTRY: Final = re.compile(r"[0-9a-f]{64}")
_PARTITION_ENTRY: Final = re.compile(r"[0-9a-f]{2}")


# ---------------------------------------------------------------------------
# Errors: typed, bounded and never carrying a host path or payload.
# ---------------------------------------------------------------------------


class ArtifactByteError(YantraError):
    """Base class for artifact byte staging and publication failures."""

    code = "artifact_byte_error"


class ArtifactByteInvalidRequestError(ArtifactByteError):
    """The caller supplied an invalid digest, size or policy."""

    code = "artifact_byte_invalid_request"


class ArtifactBytePathRejectedError(ArtifactByteError):
    """A root, directory or content-address path violates the trust policy."""

    code = "artifact_byte_path_rejected"


class ArtifactByteUnsupportedError(ArtifactByteError):
    """The host lacks primitives required for trustworthy staging."""

    code = "artifact_byte_unsupported"


class ArtifactByteChangedError(ArtifactByteError):
    """A verified directory or entry identity changed during the operation."""

    code = "artifact_byte_changed"


class ArtifactByteSizeMismatchError(ArtifactByteError):
    """The written bytes do not have the declared artifact size."""

    code = "artifact_byte_size_mismatch"


class ArtifactByteDigestMismatchError(ArtifactByteError):
    """The staged bytes do not hash to the declared artifact digest."""

    code = "artifact_byte_digest_mismatch"


class ArtifactByteConflictError(ArtifactByteError):
    """Different bytes already occupy the same content address."""

    code = "artifact_byte_conflict"


class ArtifactByteUnavailableError(ArtifactByteError):
    """The content-addressed bytes are absent, truncated or no longer match.

    This is the read-side "unavailable, not success" outcome: a missing entry,
    a size that disagrees with the recorded metadata, or content that does not
    hash to its address all raise it. A caller must never serve such a result.
    """

    code = "artifact_byte_unavailable"


class ArtifactByteInsufficientSpaceError(ArtifactByteError):
    """The volume cannot accommodate the staged artifact."""

    code = "artifact_byte_insufficient_space"


class ArtifactByteIOError(ArtifactByteError):
    """A filesystem operation failed for a reason other than capacity."""

    code = "artifact_byte_io"


class ArtifactByteStateError(ArtifactByteError):
    """The stager was used after it was closed."""

    code = "artifact_byte_state"


# ---------------------------------------------------------------------------
# Internal injection seams.
#
# Module-level indirections let tests script write, link and fsync failures and
# publication races without touching the host. They are private and carry no
# compatibility promise; production callers use the public API.
# ---------------------------------------------------------------------------

_lstat = os.lstat
_stat = os.stat
_fstat = os.fstat
_open = os.open
_write = os.write
_read = os.read
_fsync = os.fsync
_link = os.link
_mkdir = os.mkdir
_unlink = os.unlink
_scandir = os.scandir


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DirectoryIdentity:
    """Recorded identity of a directory this module trusts."""

    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class ArtifactByteCapabilities:
    """Host primitives this module verified before accepting work."""

    dir_relative: bool
    no_follow: bool
    hard_link: bool
    descriptor_fsync: bool

    @property
    def complete(self) -> bool:
        return self.dir_relative and self.no_follow and self.hard_link and self.descriptor_fsync


@dataclass(frozen=True, slots=True)
class ArtifactBytePolicy:
    """Bounded staging sizes.

    ``max_artifact_bytes`` caps one artifact so a single call cannot stage an
    unbounded payload. ``write_chunk_bytes`` bounds each write, memory view and
    read-back chunk.
    """

    max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES
    write_chunk_bytes: int = DEFAULT_WRITE_CHUNK_BYTES

    def __post_init__(self) -> None:
        if not 0 < self.max_artifact_bytes <= MAX_ARTIFACT_BYTES:
            raise ArtifactByteInvalidRequestError(
                f"max_artifact_bytes must be between 1 and {MAX_ARTIFACT_BYTES}"
            )
        if not 0 < self.write_chunk_bytes <= MAX_WRITE_CHUNK_BYTES:
            raise ArtifactByteInvalidRequestError(
                f"write_chunk_bytes must be between 1 and {MAX_WRITE_CHUNK_BYTES}"
            )
        if self.write_chunk_bytes > self.max_artifact_bytes:
            raise ArtifactByteInvalidRequestError(
                "write_chunk_bytes cannot exceed max_artifact_bytes"
            )


@dataclass(frozen=True, slots=True)
class ArtifactByteReceipt:
    """Internal proof that artifact bytes are staged and addressable.

    ``content_ref`` is a portable ``/``-separated reference derived only from
    the validated digest. ``deduplicated`` is true when proven bytes already
    existed at the content address; in that case no new bytes were written, but
    the existing file and its directory entry were flushed before this receipt
    was returned.
    """

    digest: str
    size_bytes: int
    content_ref: str
    deduplicated: bool
    file_fsynced: bool
    directory_fsynced: bool


def artifact_byte_capabilities() -> ArtifactByteCapabilities:
    """Report the host primitives this module requires.

    Directory-relative, no-follow and hard-link support are probed through
    ``os.supports_dir_fd``. ``os.fsync`` is a descriptor-only function, so it is
    never listed in ``supports_fd``; availability is probed directly and an
    actual flush failure still raises instead of being ignored.
    """
    return ArtifactByteCapabilities(
        dir_relative=(
            os.open in os.supports_dir_fd
            and os.stat in os.supports_dir_fd
            and os.unlink in os.supports_dir_fd
            and os.mkdir in os.supports_dir_fd
        ),
        no_follow=hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"),
        hard_link=os.link in os.supports_dir_fd,
        descriptor_fsync=hasattr(os, "fsync"),
    )


# ---------------------------------------------------------------------------
# Stager.
# ---------------------------------------------------------------------------


class ArtifactByteStager:
    """Stages bytes privately and publishes them at an immutable content address.

    One instance owns one trusted root. Operations are serialised by an
    internal lock, so a shared instance is safe across threads but does not
    perform concurrent writes. ``close`` is terminal and idempotent.
    """

    def __init__(
        self,
        root: Path,
        *,
        identity: DirectoryIdentity,
        policy: ArtifactBytePolicy,
        staging_identity: DirectoryIdentity,
        blob_identity: DirectoryIdentity,
    ) -> None:
        self._root = root
        self._identity = identity
        self._policy = policy
        self._staging_identity = staging_identity
        self._blob_identity = blob_identity
        self._closed = False
        self._lock = threading.Lock()

    # -- construction -------------------------------------------------------

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        *,
        policy: ArtifactBytePolicy | None = None,
    ) -> ArtifactByteStager:
        """Validate the trusted root and create its private directories.

        Raises an ``ArtifactByteError`` subclass on any unproven condition. A
        directory created here remains; no artifact bytes are written.
        """
        capabilities = artifact_byte_capabilities()
        if not capabilities.complete:
            raise ArtifactByteUnsupportedError(
                "the host lacks directory-relative no-follow operations, "
                "create-only hard linking or descriptor fsync"
            )
        effective_policy = policy or ArtifactBytePolicy()
        path = Path(root)
        if not path.is_absolute():
            raise ArtifactBytePathRejectedError("the artifact root must be an absolute path")
        identity = _inspect_root(path)
        root_fd = _open_verified_directory(
            path,
            dir_fd=None,
            expected=identity,
            context="opening the artifact root",
        )
        try:
            staging_identity, staging_created = _ensure_private_directory(
                root_fd, STAGING_DIRNAME, identity.device
            )
            blob_identity, blob_created = _ensure_private_directory(
                root_fd, BLOB_DIRNAME, identity.device
            )
            if staging_created or blob_created:
                try:
                    _fsync(root_fd)
                except OSError:
                    # Layout durability is not a publication receipt; the
                    # later publication fsyncs the entry it actually relies on.
                    pass
        finally:
            os.close(root_fd)
        return cls(
            path,
            identity=identity,
            policy=effective_policy,
            staging_identity=staging_identity,
            blob_identity=blob_identity,
        )

    # -- public properties --------------------------------------------------

    @property
    def policy(self) -> ArtifactBytePolicy:
        return self._policy

    @property
    def identity(self) -> DirectoryIdentity:
        return self._identity

    @property
    def directory(self) -> str:
        """Operator-facing root path; never embedded in error messages."""
        return str(self._root)

    def close(self) -> None:
        """Close the stager. Idempotent; later operations are refused."""
        with self._lock:
            self._closed = True

    def __enter__(self) -> ArtifactByteStager:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- staging ------------------------------------------------------------

    def stage(
        self,
        payload: bytes | bytearray | memoryview,
        *,
        expected_digest: str,
        expected_size: int,
    ) -> ArtifactByteReceipt:
        """Stage ``payload`` and publish it at ``expected_digest``.

        The declared digest must be 64 lowercase hexadecimal characters and the
        declared size must be within the policy bound. Bytes are written in
        bounded chunks, hashed while writing, validated, flushed, and published
        with one create-only hard link. Blocking; see the module docstring.
        """
        digest = _require_digest(expected_digest)
        size = _require_size(expected_size, self._policy)
        data = _as_payload(payload)
        if len(data) != size:
            raise ArtifactByteSizeMismatchError(
                "the payload length does not match the declared artifact size"
            )

        with self._lock:
            self._require_open()
            root_fd = self._open_root()
            staging_fd = -1
            blob_fd = -1
            partition_fd: int | None = None
            staging_name: str | None = None
            staging_removed = False
            try:
                staging_fd = _open_verified_directory(
                    STAGING_DIRNAME,
                    dir_fd=root_fd,
                    expected=self._staging_identity,
                    context="opening the artifact staging directory",
                )
                blob_fd = _open_verified_directory(
                    BLOB_DIRNAME,
                    dir_fd=root_fd,
                    expected=self._blob_identity,
                    context="opening the artifact store directory",
                )

                partition_fd, _ = self._open_partition(blob_fd, digest[:2], create=False)
                if partition_fd is not None and self._prove_blob(
                    partition_fd, digest, size, required=False
                ):
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise ArtifactByteDigestMismatchError(
                            "the payload does not match the declared digest"
                        )
                    self._flush_publication(root_fd, blob_fd, partition_fd)
                    return ArtifactByteReceipt(
                        digest=digest,
                        size_bytes=size,
                        content_ref=_content_ref(digest),
                        deduplicated=True,
                        file_fsynced=True,
                        directory_fsynced=True,
                    )

                staging_name, staging_file = self._create_staging(staging_fd)
                try:
                    computed, written = self._write_bytes(staging_file, data)
                    observed = _fstat(staging_file)
                    if written != size or int(observed.st_size) != size:
                        raise ArtifactByteSizeMismatchError(
                            "the staged artifact does not contain the declared size"
                        )
                    if computed != digest:
                        raise ArtifactByteDigestMismatchError(
                            "the staged artifact does not match the declared digest"
                        )
                    if (
                        not stat_module.S_ISREG(observed.st_mode)
                        or int(observed.st_dev) != self._identity.device
                    ):
                        raise ArtifactByteChangedError(
                            "the staged artifact has an unexpected identity"
                        )
                    self._fsync_file(staging_file)
                finally:
                    os.close(staging_file)

                if partition_fd is None:
                    partition_fd = self._create_partition(blob_fd, digest[:2])
                created = self._publish(staging_fd, staging_name, partition_fd, digest, size)
                self._remove_staging(staging_fd, staging_name)
                staging_removed = True
                self._flush_publication(root_fd, blob_fd, partition_fd)
                self._fsync_directory_quietly(staging_fd)
                return ArtifactByteReceipt(
                    digest=digest,
                    size_bytes=size,
                    content_ref=_content_ref(digest),
                    deduplicated=not created,
                    file_fsynced=True,
                    directory_fsynced=True,
                )
            finally:
                if staging_name is not None and not staging_removed:
                    _discard_staging(staging_fd, staging_name)
                if partition_fd is not None:
                    os.close(partition_fd)
                if blob_fd >= 0:
                    os.close(blob_fd)
                if staging_fd >= 0:
                    os.close(staging_fd)
                os.close(root_fd)

    # -- internals ----------------------------------------------------------

    def _require_open(self) -> None:
        if self._closed:
            raise ArtifactByteStateError("the artifact byte stager is closed")

    def _open_root(self) -> int:
        return _open_root_verified(self._root, self._identity)

    def _create_staging(self, staging_fd: int) -> tuple[str, int]:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        for _ in range(STAGING_ATTEMPTS):
            name = f"{STAGING_PREFIX}{uuid4().hex}{STAGING_SUFFIX}"
            try:
                fd = _open(name, flags, FILE_MODE, dir_fd=staging_fd)
            except FileExistsError:
                continue
            except OSError as exc:
                _raise_os_error(exc, "creating the staged artifact")
            try:
                observed = _fstat(fd)
                if (
                    not stat_module.S_ISREG(observed.st_mode)
                    or int(observed.st_dev) != self._identity.device
                ):
                    raise ArtifactByteChangedError(
                        "the staged artifact was created with an unexpected identity"
                    )
            except BaseException:
                os.close(fd)
                _discard_staging(staging_fd, name)
                raise
            return name, fd
        raise ArtifactByteIOError("a unique staging name could not be allocated")

    def _write_bytes(self, fd: int, data: memoryview) -> tuple[str, int]:
        hasher = hashlib.sha256()
        chunk_bytes = self._policy.write_chunk_bytes
        remaining = data
        written_total = 0
        while remaining:
            chunk = remaining[:chunk_bytes]
            _write_all(fd, chunk)
            hasher.update(chunk)
            written_total += len(chunk)
            remaining = remaining[len(chunk) :]
        return hasher.hexdigest(), written_total

    def _open_partition(
        self, blob_fd: int, prefix: str, *, create: bool
    ) -> tuple[int | None, bool]:
        created = False
        try:
            observed = _stat(prefix, dir_fd=blob_fd, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                return None, False
            try:
                _mkdir(prefix, DIRECTORY_MODE, dir_fd=blob_fd)
                created = True
            except FileExistsError:
                pass
            except OSError as exc:
                _raise_os_error(exc, "creating the content-address partition")
            try:
                observed = _stat(prefix, dir_fd=blob_fd, follow_symlinks=False)
            except OSError as exc:
                _raise_os_error(exc, "inspecting the content-address partition")
        except OSError as exc:
            _raise_os_error(exc, "inspecting the content-address partition")
        _validate_partition_entry(observed, self._identity.device)
        identity = DirectoryIdentity(int(observed.st_dev), int(observed.st_ino))
        fd = _open_verified_directory(
            prefix,
            dir_fd=blob_fd,
            expected=identity,
            context="opening the content-address partition",
        )
        return fd, created

    def _create_partition(self, blob_fd: int, prefix: str) -> int:
        fd, _ = self._open_partition(blob_fd, prefix, create=True)
        if fd is None:
            raise ArtifactByteIOError("the content-address partition could not be created")
        return fd

    def _prove_blob(
        self,
        partition_fd: int,
        digest: str,
        expected_size: int,
        *,
        required: bool,
    ) -> bool:
        """Prove that existing bytes at the content address are the declared artifact.

        Returns ``False`` only when the entry is absent and ``required`` is
        false. Otherwise the entry must be a regular, non-symlink file on the
        trusted device with the declared size whose content hashes to the
        declared digest; it is then flushed before ``True`` is returned.
        """
        try:
            observed = _stat(digest, dir_fd=partition_fd, follow_symlinks=False)
        except FileNotFoundError:
            if required:
                raise ArtifactByteChangedError(
                    "the published artifact entry disappeared during publication"
                ) from None
            return False
        except OSError as exc:
            _raise_os_error(exc, "inspecting the content-addressed path")
        if stat_module.S_ISLNK(observed.st_mode):
            raise ArtifactBytePathRejectedError("the content-addressed path is a symlink")
        if not stat_module.S_ISREG(observed.st_mode):
            raise ArtifactBytePathRejectedError("the content-addressed path is not a regular file")
        if int(observed.st_dev) != self._identity.device:
            raise ArtifactByteChangedError("the content-addressed path is on a different volume")
        if observed.st_mode & 0o077:
            raise ArtifactBytePathRejectedError(
                "existing artifact bytes are accessible to group or world"
            )
        if int(observed.st_size) != expected_size:
            raise ArtifactByteConflictError("existing artifact bytes have a different size")
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = _open(digest, flags, dir_fd=partition_fd)
        except OSError as exc:
            _raise_os_error(exc, "opening existing artifact bytes")
        try:
            opened = _fstat(fd)
            if not stat_module.S_ISREG(opened.st_mode) or (
                int(opened.st_dev),
                int(opened.st_ino),
            ) != (int(observed.st_dev), int(observed.st_ino)):
                raise ArtifactByteChangedError(
                    "existing artifact bytes changed while being inspected"
                )
            computed = _hash_fd(fd, expected_size)
            after = _fstat(fd)
            try:
                _fsync(fd)
            except OSError:
                raise ArtifactByteIOError(
                    "existing artifact bytes could not be flushed to stable storage"
                ) from None
        finally:
            os.close(fd)
        if int(after.st_size) != expected_size:
            raise ArtifactByteConflictError("existing artifact bytes changed while being verified")
        if computed != digest:
            raise ArtifactByteConflictError(
                "existing artifact bytes do not match their content address"
            )
        return True

    def _publish(
        self,
        staging_fd: int,
        staging_name: str,
        partition_fd: int,
        digest: str,
        size: int,
    ) -> bool:
        """Create the content-addressed entry atomically; never overwrite.

        Returns ``True`` when this call created the entry and ``False`` when a
        concurrent writer published identical bytes first.
        """
        try:
            _link(staging_name, digest, src_dir_fd=staging_fd, dst_dir_fd=partition_fd)
        except FileExistsError:
            self._prove_blob(partition_fd, digest, size, required=True)
            return False
        except OSError as exc:
            _raise_os_error(exc, "publishing the artifact bytes")
        return True

    def _remove_staging(self, staging_fd: int, staging_name: str) -> None:
        try:
            _unlink(staging_name, dir_fd=staging_fd)
        except FileNotFoundError:
            return
        except OSError:
            raise ArtifactByteIOError(
                "the published artifact could not be unlinked from staging"
            ) from None

    def _flush_publication(self, root_fd: int, blob_fd: int, partition_fd: int) -> None:
        self._fsync_directory(partition_fd, "flushing the artifact entry")
        self._fsync_directory(blob_fd, "flushing the artifact partition")
        self._fsync_directory(root_fd, "flushing the artifact store layout")

    def _fsync_file(self, fd: int) -> None:
        try:
            _fsync(fd)
        except OSError:
            raise ArtifactByteIOError(
                "the staged artifact could not be flushed to stable storage"
            ) from None

    def _fsync_directory(self, fd: int, context: str) -> None:
        try:
            _fsync(fd)
        except OSError:
            raise ArtifactByteIOError(f"{context} failed") from None

    def _fsync_directory_quietly(self, fd: int) -> None:
        try:
            _fsync(fd)
        except OSError:
            pass


class ArtifactByteReader:
    """Reads published artifact bytes at one exact content address.

    The reader is the read-only counterpart of :class:`ArtifactByteStager`. It
    records one trusted root and its ``artifacts`` child, revalidates both before
    every call, and never creates a directory, writes a byte, flushes or unlinks
    anything. It exposes no list, scan or prefix API: the caller must already
    hold the exact digest and recorded size, and every call states its own
    bounded read limit.

    One instance is safe to share across threads; calls are serialised by an
    internal lock. ``close`` is terminal and idempotent.
    """

    def __init__(
        self,
        root: Path,
        *,
        identity: DirectoryIdentity,
        blob_identity: DirectoryIdentity,
    ) -> None:
        self._root = root
        self._identity = identity
        self._blob_identity = blob_identity
        self._closed = False
        self._lock = threading.Lock()

    # -- construction -------------------------------------------------------

    @classmethod
    def open(cls, root: str | os.PathLike[str]) -> ArtifactByteReader:
        """Validate an existing trusted store without creating anything.

        Unlike :meth:`ArtifactByteStager.open`, a missing store layout is an
        availability failure rather than something this call would create.
        """
        capabilities = artifact_byte_capabilities()
        if not (capabilities.dir_relative and capabilities.no_follow):
            raise ArtifactByteUnsupportedError(
                "the host lacks directory-relative no-follow operations"
            )
        path = Path(root)
        if not path.is_absolute():
            raise ArtifactBytePathRejectedError("the artifact root must be an absolute path")
        identity = _inspect_root(path)
        root_fd = _open_verified_directory(
            path,
            dir_fd=None,
            expected=identity,
            context="opening the artifact root",
        )
        try:
            blob_identity = _existing_directory_identity(root_fd, BLOB_DIRNAME, identity.device)
        finally:
            os.close(root_fd)
        return cls(path, identity=identity, blob_identity=blob_identity)

    # -- public properties --------------------------------------------------

    @property
    def identity(self) -> DirectoryIdentity:
        return self._identity

    @property
    def directory(self) -> str:
        """Operator-facing root path; never embedded in error messages."""
        return str(self._root)

    def close(self) -> None:
        """Close the reader. Idempotent; later operations are refused."""
        with self._lock:
            self._closed = True

    def __enter__(self) -> ArtifactByteReader:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- reading ------------------------------------------------------------

    def read_verified(
        self,
        digest: str,
        *,
        expected_size: int,
        max_bytes: int,
    ) -> bytes:
        """Return the bytes at ``digest`` only after full re-verification.

        The caller declares the digest, the size it recorded and the largest
        result it will accept. Absence, a size disagreement and a digest
        disagreement raise :class:`ArtifactByteUnavailableError`; a symlink,
        non-regular entry, cross-device entry or group/world access raises the
        matching path rejection; a changed root or inode raises
        :class:`ArtifactByteChangedError`. No partial or unverified bytes are
        ever returned. The read is bounded by ``max_bytes`` and by the declared
        size. Blocking; call from a worker thread.
        """
        content_digest = _require_digest(digest)
        size = _require_content_size(expected_size)
        limit = _require_read_limit(max_bytes)
        if size > limit:
            raise ArtifactByteInvalidRequestError(
                "the recorded artifact size exceeds the read limit"
            )

        with self._lock:
            if self._closed:
                raise ArtifactByteStateError("the artifact byte reader is closed")
            root_fd = _open_root_verified(self._root, self._identity)
            blob_fd = -1
            partition_fd = -1
            try:
                blob_fd = _open_verified_directory(
                    BLOB_DIRNAME,
                    dir_fd=root_fd,
                    expected=self._blob_identity,
                    context="opening the artifact store directory",
                )
                partition = _open_existing_partition(
                    blob_fd, content_digest[:2], self._identity.device
                )
                if partition is None:
                    raise ArtifactByteUnavailableError("the artifact bytes are not available")
                partition_fd = partition
                return _read_blob_verified(
                    partition_fd,
                    content_digest,
                    size,
                    limit,
                    self._identity.device,
                )
            finally:
                if partition_fd >= 0:
                    os.close(partition_fd)
                if blob_fd >= 0:
                    os.close(blob_fd)
                os.close(root_fd)


# ---------------------------------------------------------------------------
# Sweeper: read/remove-only companion for bounded physical cleanup.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StagedFileEntry:
    """One validated staging file an unfinished publication left behind."""

    name: str
    size_bytes: int
    modified_at: datetime
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class ContentFileEntry:
    """One validated content-addressed blob file, identified by exact digest."""

    digest: str
    size_bytes: int
    modified_at: datetime
    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class StagedListing:
    """Bounded staging-directory observation; ``deferred`` names were skipped."""

    entries: tuple[StagedFileEntry, ...]
    deferred: int


@dataclass(frozen=True, slots=True)
class ContentListing:
    """Bounded content-store observation; ``deferred`` entries were skipped."""

    entries: tuple[ContentFileEntry, ...]
    deferred: int


class ArtifactByteSweeper:
    """Bounded enumeration and unlink companion for one protected artifact root.

    This is a trusted-host cleanup primitive, not an authority decision. It
    never enumerates recursively by path, never follows a symlink, never
    removes an unknown name, side file, non-regular entry or directory, and
    never creates, writes or replaces bytes. Every removal revalidates the
    recorded root, store and partition identities plus the exact node identity
    (device, inode, type, privacy, link count) immediately before the unlink.

    It exposes only exact staging names (``.stage-<hex>.partial``) and exact
    content-address names (64 lowercase hex characters inside a two-character
    partition). Anything else is counted as deferred and left untouched.

    Listing keeps one descriptor-relative iterator per directory and consumes at
    most one bounded scan window per call, so repeated small passes eventually
    examine every name behind recent, malformed or already-removed candidates
    without materialising a directory or rescanning from an offset that grows
    without bound. The iterators and the opaque tombstone keyset cursor are
    host-local to this instance; ``close`` releases them, and they are also
    released on wrap and on any failure.
    """

    def __init__(
        self,
        root: Path,
        *,
        identity: DirectoryIdentity,
        blob_identity: DirectoryIdentity,
        staging_identity: DirectoryIdentity,
    ) -> None:
        self._root = root
        self._identity = identity
        self._blob_identity = blob_identity
        self._staging_identity = staging_identity
        self._closed = False
        self._lock = threading.Lock()
        # Retained, descriptor-relative iterators. Each carries its own open
        # directory descriptors, so a later pass resumes where the previous one
        # stopped instead of rescanning from the first name. They are closed on
        # wrap, close and any failure.
        self._staged_scan: _StagedScan | None = None
        self._content_scan: _ContentScan | None = None
        # Opaque host-local keyset cursor over tombstone candidates. Only the
        # cleanup module reads or advances it; it is never included in a report.
        self._tombstone_cursor: tuple[str, str] | None = None

    @classmethod
    def open(cls, root: str | os.PathLike[str]) -> ArtifactByteSweeper:
        """Validate an existing protected store without creating anything."""
        capabilities = artifact_byte_capabilities()
        if not (capabilities.dir_relative and capabilities.no_follow):
            raise ArtifactByteUnsupportedError(
                "the host lacks directory-relative no-follow operations"
            )
        path = Path(root)
        if not path.is_absolute():
            raise ArtifactBytePathRejectedError("the artifact root must be an absolute path")
        identity = _inspect_root(path)
        root_fd = _open_root_verified(path, identity)
        try:
            blob_identity = _existing_directory_identity(root_fd, BLOB_DIRNAME, identity.device)
            staging_identity = _existing_directory_identity(
                root_fd, STAGING_DIRNAME, identity.device
            )
        finally:
            os.close(root_fd)
        return cls(
            path,
            identity=identity,
            blob_identity=blob_identity,
            staging_identity=staging_identity,
        )

    @property
    def directory(self) -> str:
        """Operator-facing root path; never embedded in an error message."""
        return str(self._root)

    @property
    def identity(self) -> DirectoryIdentity:
        return self._identity

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        """Close the sweeper and any retained scan iterators. Idempotent."""
        with self._lock:
            self._closed = True
            self._reset_staged_scan()
            self._reset_content_scan()

    def __enter__(self) -> ArtifactByteSweeper:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- opaque tombstone keyset progress ----------------------------------

    @property
    def tombstone_cursor(self) -> tuple[str, str] | None:
        """Return the host-local keyset cursor over tombstone candidates."""
        with self._lock:
            return self._tombstone_cursor

    def set_tombstone_cursor(self, cursor: tuple[str, str] | None) -> None:
        """Record the next tombstone candidate position; ``None`` wraps."""
        with self._lock:
            self._tombstone_cursor = cursor

    def _require_open(self) -> None:
        if self._closed:
            raise ArtifactByteStateError("the artifact byte sweeper is closed")

    # -- listing ------------------------------------------------------------

    def list_staged(self, *, limit: int) -> StagedListing:
        """Consume at most one scan window of staging entries, resuming later.

        A retained iterator resumes where the previous pass stopped, so entries
        behind recent, malformed or already-removed names are still reached by
        repeated bounded passes. Nothing is materialised beyond the window.
        """
        bound = _require_sweep_limit(limit)
        window = bound * _SWEEP_SCAN_WINDOW_FACTOR
        with self._lock:
            self._require_open()
            scan = self._staged_scan
            if scan is None:
                scan = self._open_staged_scan()
                self._staged_scan = scan
            try:
                _verify_root_identity(self._root, self._identity)
                entries, deferred, wrapped = _consume_staged(
                    scan, self._identity.device, window, bound
                )
            except BaseException:
                self._reset_staged_scan()
                raise
            if wrapped:
                self._reset_staged_scan()
            return StagedListing(entries=tuple(entries), deferred=deferred)

    def list_content(self, *, limit: int) -> ContentListing:
        """Consume at most one scan window of content entries, resuming later."""
        bound = _require_sweep_limit(limit)
        window = bound * _SWEEP_SCAN_WINDOW_FACTOR
        with self._lock:
            self._require_open()
            scan = self._content_scan
            if scan is None:
                scan = self._open_content_scan()
                self._content_scan = scan
            try:
                _verify_root_identity(self._root, self._identity)
                entries, deferred, wrapped = _consume_content(
                    scan, self._identity.device, window, bound
                )
            except BaseException:
                self._reset_content_scan()
                raise
            if wrapped:
                self._reset_content_scan()
            return ContentListing(entries=tuple(entries), deferred=deferred)

    def _open_staged_scan(self) -> _StagedScan:
        root_fd = _open_root_verified(self._root, self._identity)
        try:
            staging_fd = _open_verified_directory(
                STAGING_DIRNAME,
                dir_fd=root_fd,
                expected=self._staging_identity,
                context="opening the staging directory for cleanup",
            )
        finally:
            os.close(root_fd)
        try:
            iterator = cast("_ScanIterator", _scandir(staging_fd))
        except BaseException:
            os.close(staging_fd)
            raise
        return _StagedScan(staging_fd, iterator)

    def _open_content_scan(self) -> _ContentScan:
        root_fd = _open_root_verified(self._root, self._identity)
        try:
            blob_fd = _open_verified_directory(
                BLOB_DIRNAME,
                dir_fd=root_fd,
                expected=self._blob_identity,
                context="opening the artifact store directory for cleanup",
            )
        finally:
            os.close(root_fd)
        try:
            iterator = cast("_ScanIterator", _scandir(blob_fd))
        except BaseException:
            os.close(blob_fd)
            raise
        return _ContentScan(blob_fd, iterator)

    def _reset_staged_scan(self) -> None:
        scan = self._staged_scan
        self._staged_scan = None
        if scan is not None:
            scan.close()

    def _reset_content_scan(self) -> None:
        scan = self._content_scan
        self._content_scan = None
        if scan is not None:
            scan.close()

    def remove_staged(self, entry: StagedFileEntry) -> bool:
        """Remove exactly one revalidated staging file; false when already gone.

        The recorder identity is rechecked before the unlink and the staging
        directory is flushed afterwards, so a crash leaves either the file or a
        durable absence, never a partially applied rename.
        """
        self._require_open()
        root_fd = _open_root_verified(self._root, self._identity)
        try:
            staging_fd = _open_verified_directory(
                STAGING_DIRNAME,
                dir_fd=root_fd,
                expected=self._staging_identity,
                context="opening the staging directory for cleanup",
            )
            try:
                removed = _remove_verified_entry(
                    staging_fd,
                    entry.name,
                    device=entry.device,
                    inode=entry.inode,
                    context="removing a staged orphan",
                )
                _flush_directory(staging_fd, "flushing the staging directory after cleanup")
                return removed
            finally:
                os.close(staging_fd)
        finally:
            os.close(root_fd)

    def remove_content(self, entry: ContentFileEntry) -> bool:
        """Remove exactly one revalidated blob; false when already gone.

        Only the exact digest name inside its two-character partition can be
        removed. Partition, store and root directories are flushed before the
        call returns; a missing entry is reported, not recreated.
        """
        return self._remove_digest(entry.digest, expected=(entry.device, entry.inode))

    def remove_content_digest(self, digest: str) -> bool:
        """Remove one blob by exact digest after revalidating its node.

        Used when cleanup selected a digest from committed metadata rather
        than from a prior directory listing. The entry is still revalidated
        (type, privacy, device, link count) immediately before the unlink; no
        caller-supplied path or name is accepted.
        """
        return self._remove_digest(digest, expected=None)

    def _remove_digest(self, digest: str, *, expected: tuple[int, int] | None) -> bool:
        self._require_open()
        canonical = _require_digest(digest)
        root_fd = _open_root_verified(self._root, self._identity)
        try:
            blob_fd = _open_verified_directory(
                BLOB_DIRNAME,
                dir_fd=root_fd,
                expected=self._blob_identity,
                context="opening the artifact store directory for cleanup",
            )
            try:
                partition_fd = _open_existing_partition(
                    blob_fd, canonical[:2], self._identity.device
                )
                if partition_fd is None:
                    return False
                try:
                    removed = _remove_verified_entry(
                        partition_fd,
                        canonical,
                        device=self._identity.device,
                        inode=None if expected is None else expected[1],
                        context="removing an artifact blob",
                    )
                    if removed:
                        _flush_directory(
                            partition_fd, "flushing the content-address partition after cleanup"
                        )
                        _flush_directory(
                            blob_fd, "flushing the artifact store directory after cleanup"
                        )
                        _flush_directory(root_fd, "flushing the artifact root after cleanup")
                    return removed
                finally:
                    os.close(partition_fd)
            finally:
                os.close(blob_fd)
        finally:
            os.close(root_fd)


async def stage_artifact_bytes_async(
    stager: ArtifactByteStager,
    payload: bytes | bytearray | memoryview,
    *,
    expected_digest: str,
    expected_size: int,
) -> ArtifactByteReceipt:
    """Run the blocking staging call on the default bounded thread pool."""
    return await asyncio.to_thread(
        stager.stage,
        payload,
        expected_digest=expected_digest,
        expected_size=expected_size,
    )


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _inspect_root(path: Path) -> DirectoryIdentity:
    try:
        observed = _lstat(os.fspath(path))
    except FileNotFoundError:
        raise ArtifactBytePathRejectedError("the artifact root does not exist") from None
    except OSError:
        raise ArtifactBytePathRejectedError("the artifact root cannot be inspected") from None
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError("the artifact root must not be a symlink")
    if not stat_module.S_ISDIR(observed.st_mode):
        raise ArtifactBytePathRejectedError("the artifact root must be a directory")
    if os.name == "posix" and observed.st_mode & _PRIVATE_WRITE_BITS:
        raise ArtifactBytePathRejectedError("the artifact root must not be group or world writable")
    return DirectoryIdentity(int(observed.st_dev), int(observed.st_ino))


def _verify_root_identity(root: Path, identity: DirectoryIdentity) -> None:
    """Revalidate a recorded root path identity without opening anything.

    Used between retained scan passes so a replaced, relinked or removed root is
    detected rather than followed; a missing root is a fail-closed change.
    """
    try:
        observed = _lstat(os.fspath(root))
    except FileNotFoundError:
        raise ArtifactByteChangedError("the artifact root disappeared") from None
    except OSError:
        raise ArtifactBytePathRejectedError("the artifact root cannot be inspected") from None
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError("the artifact root was replaced by a symlink")
    if not stat_module.S_ISDIR(observed.st_mode):
        raise ArtifactByteChangedError("the artifact root is no longer a directory")
    if os.name == "posix" and observed.st_mode & _PRIVATE_WRITE_BITS:
        raise ArtifactBytePathRejectedError("the artifact root became group or world writable")
    if (int(observed.st_dev), int(observed.st_ino)) != (identity.device, identity.inode):
        raise ArtifactByteChangedError("the artifact root identity changed")


def _open_root_verified(root: Path, identity: DirectoryIdentity) -> int:
    """Revalidate a recorded root identity and open it without following links."""
    _verify_root_identity(root, identity)
    return _open_verified_directory(
        root,
        dir_fd=None,
        expected=identity,
        context="opening the artifact root",
    )


def _validate_named_directory(observed: os.stat_result, name: str, device: int) -> None:
    """Require one existing child of the root to be a private directory."""
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError(f"the {name} directory must not be a symlink")
    if not stat_module.S_ISDIR(observed.st_mode):
        raise ArtifactBytePathRejectedError(f"the {name} entry must be a directory")
    if int(observed.st_dev) != device:
        raise ArtifactByteChangedError(f"the {name} directory is on a different volume")
    if observed.st_mode & _PRIVATE_WRITE_BITS:
        raise ArtifactBytePathRejectedError(
            f"the {name} directory must not be group or world writable"
        )


def _existing_directory_identity(root_fd: int, name: str, device: int) -> DirectoryIdentity:
    """Validate an existing private store directory without creating it."""
    try:
        observed = _stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise ArtifactByteUnavailableError(f"the {name} directory is not available") from None
    except OSError as exc:
        _raise_read_os_error(exc, f"inspecting the {name} directory")
    _validate_named_directory(observed, name, device)
    return DirectoryIdentity(int(observed.st_dev), int(observed.st_ino))


def _validate_partition_entry(observed: os.stat_result, device: int) -> None:
    """Require one content-address partition to be a private directory."""
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError("the content-address partition path is a symlink")
    if not stat_module.S_ISDIR(observed.st_mode):
        raise ArtifactBytePathRejectedError("the content-address partition path is not a directory")
    if int(observed.st_dev) != device:
        raise ArtifactByteChangedError("the content-address partition is on a different volume")
    if observed.st_mode & _PRIVATE_WRITE_BITS:
        raise ArtifactBytePathRejectedError(
            "the content-address partition is group or world writable"
        )


def _open_existing_partition(blob_fd: int, prefix: str, device: int) -> int | None:
    """Open an existing partition, or return ``None`` when it is absent."""
    try:
        observed = _stat(prefix, dir_fd=blob_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError as exc:
        _raise_read_os_error(exc, "inspecting the content-address partition")
    _validate_partition_entry(observed, device)
    identity = DirectoryIdentity(int(observed.st_dev), int(observed.st_ino))
    return _open_verified_directory(
        prefix,
        dir_fd=blob_fd,
        expected=identity,
        context="opening the content-address partition",
    )


def _read_blob_verified(
    partition_fd: int,
    digest: str,
    expected_size: int,
    max_bytes: int,
    device: int,
) -> bytes:
    """Read, bound and fully hash one content-addressed entry before returning it.

    The entry is opened relative to the verified partition with ``O_NOFOLLOW``,
    its identity is compared before and after the read, and the result is
    returned only when the byte count equals the recorded size and the SHA-256
    equals the address. Nothing is written, flushed or removed.
    """
    try:
        observed = _stat(digest, dir_fd=partition_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise ArtifactByteUnavailableError("the artifact bytes are not available") from None
    except OSError as exc:
        _raise_read_os_error(exc, "inspecting the content-addressed path")
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError("the content-addressed path is a symlink")
    if not stat_module.S_ISREG(observed.st_mode):
        raise ArtifactBytePathRejectedError("the content-addressed path is not a regular file")
    if int(observed.st_dev) != device:
        raise ArtifactByteChangedError("the content-addressed path is on a different volume")
    if observed.st_mode & 0o077:
        raise ArtifactBytePathRejectedError("artifact bytes are accessible to group or world")
    if int(observed.st_size) != expected_size:
        raise ArtifactByteUnavailableError("the artifact bytes do not match the recorded size")

    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = _open(digest, flags, dir_fd=partition_fd)
    except FileNotFoundError:
        raise ArtifactByteUnavailableError("the artifact bytes are not available") from None
    except OSError as exc:
        _raise_read_os_error(exc, "opening artifact bytes")

    hasher = hashlib.sha256()
    chunks: list[bytes] = []
    total = 0
    try:
        opened = _fstat(fd)
        if not stat_module.S_ISREG(opened.st_mode) or (
            int(opened.st_dev),
            int(opened.st_ino),
        ) != (int(observed.st_dev), int(observed.st_ino)):
            raise ArtifactByteChangedError("artifact bytes changed while being opened")
        while True:
            try:
                chunk = _read(fd, READ_CHUNK_BYTES)
            except OSError as exc:
                _raise_read_os_error(exc, "reading artifact bytes")
            if not chunk:
                break
            total += len(chunk)
            if total > expected_size or total > max_bytes:
                raise ArtifactByteUnavailableError("the artifact bytes exceed the recorded size")
            hasher.update(chunk)
            chunks.append(chunk)
        after = _fstat(fd)
    finally:
        os.close(fd)
    if total != expected_size or int(after.st_size) != expected_size:
        raise ArtifactByteUnavailableError("the artifact bytes do not match the recorded size")
    if hasher.hexdigest() != digest:
        raise ArtifactByteUnavailableError("the artifact bytes do not match their content address")
    return b"".join(chunks)


def _raise_read_os_error(exc: OSError, context: str) -> NoReturn:
    """Map a read-side OS failure; a vanished path is unavailable, not changed."""
    if exc.errno == errno_module.ENOENT:
        raise ArtifactByteUnavailableError(
            f"{context} failed: the artifact bytes are not available"
        ) from None
    _raise_os_error(exc, context)


def _ensure_private_directory(
    root_fd: int, name: str, device: int
) -> tuple[DirectoryIdentity, bool]:
    created = False
    try:
        observed = _stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        try:
            _mkdir(name, DIRECTORY_MODE, dir_fd=root_fd)
            created = True
        except FileExistsError:
            pass
        except OSError as exc:
            _raise_os_error(exc, f"creating the {name} directory")
        try:
            observed = _stat(name, dir_fd=root_fd, follow_symlinks=False)
        except OSError as exc:
            _raise_os_error(exc, f"inspecting the {name} directory")
    except OSError as exc:
        _raise_os_error(exc, f"inspecting the {name} directory")
    _validate_named_directory(observed, name, device)
    identity = DirectoryIdentity(int(observed.st_dev), int(observed.st_ino))
    fd = _open_verified_directory(
        name, dir_fd=root_fd, expected=identity, context=f"opening the {name} directory"
    )
    os.close(fd)
    return identity, created


def _open_verified_directory(
    path: str | os.PathLike[str],
    *,
    dir_fd: int | None,
    expected: DirectoryIdentity,
    context: str,
) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = _open(os.fspath(path), flags, dir_fd=dir_fd)
    except OSError as exc:
        _raise_os_error(exc, context)
    try:
        observed = _fstat(fd)
        if not stat_module.S_ISDIR(observed.st_mode):
            raise ArtifactByteChangedError(f"{context} failed: the path is not a directory")
        if observed.st_mode & _PRIVATE_WRITE_BITS:
            raise ArtifactBytePathRejectedError(
                f"{context} failed: the directory is group or world writable"
            )
        if (int(observed.st_dev), int(observed.st_ino)) != (
            expected.device,
            expected.inode,
        ):
            raise ArtifactByteChangedError(f"{context} failed: the directory identity changed")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_all(fd: int, view: memoryview) -> None:
    remaining = view
    while remaining:
        try:
            written = _write(fd, remaining)
        except OSError as exc:
            _raise_os_error(exc, "writing the staged artifact")
        if written <= 0:
            raise ArtifactByteIOError("a short write occurred while staging the artifact")
        remaining = remaining[written:]


def _hash_fd(fd: int, limit: int) -> str:
    hasher = hashlib.sha256()
    total = 0
    while True:
        try:
            chunk = _read(fd, READ_CHUNK_BYTES)
        except OSError as exc:
            _raise_os_error(exc, "reading existing artifact bytes")
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ArtifactByteConflictError("existing artifact bytes exceed the declared size")
        hasher.update(chunk)
    return hasher.hexdigest()


def _discard_staging(staging_fd: int, staging_name: str) -> None:
    if staging_fd < 0:
        return
    try:
        _unlink(staging_name, dir_fd=staging_fd)
    except OSError:
        pass


def _as_payload(payload: bytes | bytearray | memoryview) -> memoryview:
    if isinstance(payload, memoryview):
        view = payload
    else:
        try:
            view = memoryview(payload)
        except TypeError:
            raise ArtifactByteInvalidRequestError(
                "the payload must be a contiguous byte buffer"
            ) from None
    if not view.contiguous:
        raise ArtifactByteInvalidRequestError("the payload must be a contiguous byte buffer")
    if view.ndim != 1 or view.itemsize != 1:
        try:
            view = view.cast("B")
        except (TypeError, ValueError):
            raise ArtifactByteInvalidRequestError(
                "the payload must be a contiguous byte buffer"
            ) from None
    return view


def _require_digest(digest: str) -> str:
    if len(digest) != _DIGEST_LENGTH:
        raise ArtifactByteInvalidRequestError(
            "the artifact digest must be 64 lowercase hexadecimal characters"
        )
    if any(character not in _HEX_DIGITS for character in digest):
        raise ArtifactByteInvalidRequestError(
            "the artifact digest must be 64 lowercase hexadecimal characters"
        )
    return digest


def _require_size(size: int, policy: ArtifactBytePolicy) -> int:
    if isinstance(size, bool):
        raise ArtifactByteInvalidRequestError("expected_size must be an integer")
    if not 0 <= size <= policy.max_artifact_bytes:
        raise ArtifactByteInvalidRequestError(
            f"expected_size must be between 0 and {policy.max_artifact_bytes}"
        )
    return size


def _require_content_size(size: int) -> int:
    """Bound a recorded artifact size for a read, independent of any policy."""
    if isinstance(size, bool) or not 0 <= size <= MAX_ARTIFACT_BYTES:
        raise ArtifactByteInvalidRequestError(
            f"expected_size must be between 0 and {MAX_ARTIFACT_BYTES}"
        )
    return size


def _require_read_limit(limit: int) -> int:
    """Require a positive, explicitly bounded read limit."""
    if isinstance(limit, bool) or not 0 < limit <= MAX_ARTIFACT_BYTES:
        raise ArtifactByteInvalidRequestError(
            f"max_bytes must be between 1 and {MAX_ARTIFACT_BYTES}"
        )
    return limit


def _require_sweep_limit(limit: int) -> int:
    if isinstance(limit, bool) or limit < 1 or limit > 4096:
        raise ArtifactByteInvalidRequestError("sweep limit must be between 1 and 4096")
    return limit


def _sweep_mtime(observed: os.stat_result) -> datetime:
    return datetime.fromtimestamp(observed.st_mtime_ns / 1_000_000_000, tz=UTC)


def _validate_sweep_file(observed: os.stat_result, device: int, context: str) -> None:
    """Require one exact private single-link regular file on the store device."""
    if stat_module.S_ISLNK(observed.st_mode):
        raise ArtifactBytePathRejectedError(f"{context} refused a symlink")
    if not stat_module.S_ISREG(observed.st_mode):
        raise ArtifactByteChangedError(f"{context} found a non-regular file")
    if int(observed.st_dev) != device:
        raise ArtifactByteChangedError(f"{context} found a cross-device entry")
    if observed.st_mode & _PRIVATE_ENTRY_BITS:
        raise ArtifactBytePathRejectedError(f"{context} found a non-private file")
    if int(observed.st_nlink) != 1:
        raise ArtifactByteChangedError(f"{context} found a shared or linked file")


class _ScanIterator(Protocol):
    """Structural view of a retained ``os.scandir`` iterator.

    Only what the bounded sweep needs: pull the next name and release the
    underlying directory stream when wrapping, closing or failing.
    """

    def __next__(self) -> os.DirEntry[str]: ...

    def __iter__(self) -> _ScanIterator: ...

    def close(self) -> None: ...


class _StagedScan:
    """Retained, descriptor-relative iterator over the staging directory.

    The directory descriptor is owned by this object so a pass can resume from
    the exact name the previous pass stopped at without re-listing. ``close`` is
    idempotent and closes the iterator and the descriptor exactly once.
    """

    __slots__ = ("fd", "iterator", "_closed")

    def __init__(self, fd: int, iterator: _ScanIterator) -> None:
        self.fd = fd
        self.iterator = iterator
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.iterator.close()
        try:
            os.close(self.fd)
        except OSError:
            pass


class _ContentScan:
    """Retained iterator over partitions and their blob entries.

    Holds the store descriptor, the retained partition-list iterator and, when
    mid-partition, the open partition descriptor plus its retained entry
    iterator. The state is advanced one bounded window at a time and is torn
    down on wrap, close and failure, closing every open descriptor exactly once.
    """

    __slots__ = (
        "blob_fd",
        "partition_iterator",
        "partition_fd",
        "entry_iterator",
        "prefix",
        "_closed",
    )

    def __init__(self, blob_fd: int, partition_iterator: _ScanIterator) -> None:
        self.blob_fd = blob_fd
        self.partition_iterator = partition_iterator
        self.partition_fd = -1
        self.entry_iterator: _ScanIterator | None = None
        self.prefix: str | None = None
        self._closed = False

    def current_partition(self) -> tuple[int, str] | None:
        if self.entry_iterator is None or self.prefix is None:
            return None
        return self.partition_fd, self.prefix

    def open_partition(self, prefix: str, partition_fd: int, iterator: _ScanIterator) -> None:
        self.close_partition()
        self.partition_fd = partition_fd
        self.prefix = prefix
        self.entry_iterator = iterator

    def close_partition(self) -> None:
        if self.entry_iterator is not None:
            self.entry_iterator.close()
            self.entry_iterator = None
        if self.partition_fd >= 0:
            try:
                os.close(self.partition_fd)
            except OSError:
                pass
            self.partition_fd = -1
        self.prefix = None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.close_partition()
        self.partition_iterator.close()
        try:
            os.close(self.blob_fd)
        except OSError:
            pass


def _consume_staged(
    scan: _StagedScan, device: int, window: int, limit: int
) -> tuple[list[StagedFileEntry], int, bool]:
    """Consume at most ``window`` staging names, resuming the retained iterator.

    Returns the validated entries found (at most ``limit``), the deferred count
    seen in this window and whether the iterator wrapped (exhausted) so the
    caller can reset it for a later, repeatable pass.
    """
    entries: list[StagedFileEntry] = []
    deferred = 0
    consumed = 0
    wrapped = False
    while consumed < window and len(entries) < limit:
        try:
            entry = next(scan.iterator)
        except StopIteration:
            wrapped = True
            break
        consumed += 1
        name = entry.name
        if _STAGE_NAME.fullmatch(name) is None:
            deferred += 1
            continue
        try:
            observed = _stat(name, dir_fd=scan.fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            _raise_os_error(exc, "inspecting a staged orphan")
        try:
            _validate_sweep_file(observed, device, "staged orphan cleanup")
        except ArtifactByteError:
            deferred += 1
            continue
        entries.append(
            StagedFileEntry(
                name=name,
                size_bytes=int(observed.st_size),
                modified_at=_sweep_mtime(observed),
                device=int(observed.st_dev),
                inode=int(observed.st_ino),
            )
        )
    return entries, deferred, wrapped


def _consume_content(
    scan: _ContentScan, device: int, window: int, limit: int
) -> tuple[list[ContentFileEntry], int, bool]:
    """Consume at most ``window`` content names across exact partitions.

    A partition-list entry counts toward the window as does each blob entry, so
    the total directory work of one pass is bounded regardless of nesting depth.
    """
    entries: list[ContentFileEntry] = []
    deferred = 0
    consumed = 0
    wrapped = False
    while consumed < window and len(entries) < limit:
        current = scan.current_partition()
        if current is not None:
            partition_fd, prefix = current
            assert scan.entry_iterator is not None
            try:
                entry = next(scan.entry_iterator)
            except StopIteration:
                scan.close_partition()
                continue
            consumed += 1
            name = entry.name
            if _DIGEST_ENTRY.fullmatch(name) is None or name[:2] != prefix:
                deferred += 1
                continue
            try:
                observed = _stat(name, dir_fd=partition_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _raise_os_error(exc, "inspecting a content-address entry")
            try:
                _validate_sweep_file(observed, device, "artifact blob cleanup")
            except ArtifactByteError:
                deferred += 1
                continue
            entries.append(
                ContentFileEntry(
                    digest=name,
                    size_bytes=int(observed.st_size),
                    modified_at=_sweep_mtime(observed),
                    device=int(observed.st_dev),
                    inode=int(observed.st_ino),
                )
            )
            continue
        try:
            partition = next(scan.partition_iterator)
        except StopIteration:
            wrapped = True
            break
        consumed += 1
        prefix_name = partition.name
        if _PARTITION_ENTRY.fullmatch(prefix_name) is None:
            deferred += 1
            continue
        partition_fd = _open_existing_partition(scan.blob_fd, prefix_name, device)
        if partition_fd is None:
            continue
        try:
            iterator = cast("_ScanIterator", _scandir(partition_fd))
        except BaseException:
            os.close(partition_fd)
            raise
        scan.open_partition(prefix_name, partition_fd, iterator)
    return entries, deferred, wrapped


def _flush_directory(fd: int, context: str) -> None:
    try:
        _fsync(fd)
    except OSError:
        raise ArtifactByteIOError(f"{context} failed") from None


def _remove_verified_entry(
    dir_fd: int,
    name: str,
    *,
    device: int,
    inode: int | None,
    context: str,
) -> bool:
    """Unlink one exact, revalidated node; false when it is already absent."""
    try:
        observed = _stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _raise_os_error(exc, context)
    _validate_sweep_file(observed, device, context)
    if inode is not None and int(observed.st_ino) != inode:
        raise ArtifactByteChangedError(f"{context} refused a replaced entry")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        opened_fd = _open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _raise_os_error(exc, context)
    try:
        opened = _fstat(opened_fd)
        _validate_sweep_file(opened, device, context)
        if inode is not None and int(opened.st_ino) != inode:
            raise ArtifactByteChangedError(f"{context} refused a replaced entry")
    finally:
        os.close(opened_fd)
    try:
        _unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _raise_os_error(exc, context)
    return True


def _content_ref(digest: str) -> str:
    return f"{BLOB_DIRNAME}/{digest[:2]}/{digest}"


def _raise_os_error(exc: OSError, context: str) -> NoReturn:
    code = exc.errno
    if code in (errno_module.ENOSPC, getattr(errno_module, "EDQUOT", errno_module.ENOSPC)):
        raise ArtifactByteInsufficientSpaceError(
            f"{context} failed: no space left on the volume"
        ) from None
    if code == errno_module.ENOENT:
        raise ArtifactByteChangedError(f"{context} failed: the path disappeared") from None
    if code == errno_module.EXDEV:
        raise ArtifactBytePathRejectedError(f"{context} failed: cross-device operation") from None
    if code == errno_module.ELOOP:
        raise ArtifactBytePathRejectedError(f"{context} failed: symlink not followed") from None
    raise ArtifactByteIOError(f"{context} failed") from None


__all__ = [
    "ArtifactByteCapabilities",
    "ArtifactByteChangedError",
    "ArtifactByteConflictError",
    "ArtifactByteDigestMismatchError",
    "ArtifactByteError",
    "ArtifactByteIOError",
    "ArtifactByteInsufficientSpaceError",
    "ArtifactByteInvalidRequestError",
    "ArtifactBytePathRejectedError",
    "ArtifactBytePolicy",
    "ArtifactByteReader",
    "ArtifactByteReceipt",
    "ArtifactByteSizeMismatchError",
    "ArtifactByteStager",
    "ArtifactByteStateError",
    "ArtifactByteSweeper",
    "ArtifactByteUnsupportedError",
    "ArtifactByteUnavailableError",
    "ContentFileEntry",
    "ContentListing",
    "DirectoryIdentity",
    "StagedFileEntry",
    "StagedListing",
    "artifact_byte_capabilities",
    "stage_artifact_bytes_async",
]
