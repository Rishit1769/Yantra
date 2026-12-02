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
content reference and durability facts). There is deliberately no read, list,
or enumeration API here: a caller can only address bytes through an exact,
validated digest it already holds, so orphan bytes published before a metadata
commit cannot be discovered through this module. Metadata commit, lineage,
leases and orphan sweeping are separate units.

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
import stat as stat_module
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn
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

DIRECTORY_MODE: Final = 0o700
FILE_MODE: Final = 0o600
_HEX_DIGITS: Final = frozenset("0123456789abcdef")
_DIGEST_LENGTH: Final = 64
_PRIVATE_WRITE_BITS: Final = 0o022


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
        try:
            observed = _lstat(os.fspath(self._root))
        except OSError as exc:
            _raise_os_error(exc, "revalidating the artifact root")
        if stat_module.S_ISLNK(observed.st_mode):
            raise ArtifactBytePathRejectedError("the artifact root was replaced by a symlink")
        if not stat_module.S_ISDIR(observed.st_mode):
            raise ArtifactByteChangedError("the artifact root is no longer a directory")
        if os.name == "posix" and observed.st_mode & _PRIVATE_WRITE_BITS:
            raise ArtifactBytePathRejectedError("the artifact root became group or world writable")
        if (int(observed.st_dev), int(observed.st_ino)) != (
            self._identity.device,
            self._identity.inode,
        ):
            raise ArtifactByteChangedError("the artifact root identity changed")
        return _open_verified_directory(
            self._root,
            dir_fd=None,
            expected=self._identity,
            context="opening the artifact root",
        )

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
        if stat_module.S_ISLNK(observed.st_mode):
            raise ArtifactBytePathRejectedError("the content-address partition path is a symlink")
        if not stat_module.S_ISDIR(observed.st_mode):
            raise ArtifactBytePathRejectedError(
                "the content-address partition path is not a directory"
            )
        if int(observed.st_dev) != self._identity.device:
            raise ArtifactByteChangedError("the content-address partition is on a different volume")
        if observed.st_mode & _PRIVATE_WRITE_BITS:
            raise ArtifactBytePathRejectedError(
                "the content-address partition is group or world writable"
            )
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
    "ArtifactByteReceipt",
    "ArtifactByteSizeMismatchError",
    "ArtifactByteStager",
    "ArtifactByteStateError",
    "ArtifactByteUnsupportedError",
    "DirectoryIdentity",
    "artifact_byte_capabilities",
    "stage_artifact_bytes_async",
]
