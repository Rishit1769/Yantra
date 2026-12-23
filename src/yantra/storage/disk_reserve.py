"""Emergency disk reserve lifecycle for the local durable store (P05, §12.8).

Scope
-----
This module implements the emergency-reserve mechanics described in the
approved specification (dream_build.md §12.8): a preallocated, actually
allocated reserve file on the same volume as the trusted database directory,
admission accounting that charges predicted growth plus a safety margin and the
reserve before consequential writes are accepted, one controlled release under
critical low space, and guarded recreation before writes resume.

The lifecycle is a small explicit state machine per reserve:

    READY --release_once()--> RELEASED --recreate()--> READY
      |                          |
      +-------- close() ---------+--> CLOSED

While ``RELEASED`` no consequential write is admitted: the caller must call
``recreate()`` and obtain fresh allocation evidence first. ``close()`` is
terminal and idempotent.

Trust boundary
--------------
* The reserve directory is an operator-chosen, absolute path. Its filesystem
  identity (device plus inode) is recorded once and revalidated before every
  operation, so a replaced or remounted path is detected instead of followed.
* Only the single configured reserve file name is ever created or removed, and
  removal is verified against the recorded inode of the file this instance
  created. No arbitrary path is deleted.
* Symlinks are rejected for the directory and for the reserve path itself.
* Allocation must be proven: the file is written in bounded chunks, fsynced,
  and its allocated block count must cover the requested size. A sparse file,
  a missing block-count attribute, a failed write or a failed fsync raises
  ``DiskReserveUnprovenAllocationError`` and releases the partial file.
* Free-space figures come from ``statvfs`` on the same directory. When that
  evidence is unavailable, admission fails closed rather than assuming space.

What this module deliberately does not claim
--------------------------------------------
* It does not make SQLite or the writer transactional; wiring the decision
  into the transaction writer is a later unit.
* It cannot stop unrelated processes from filling the volume, encrypt the
  reserve file, or provide backup/restore.
* Windows has no verified dir-relative, no-follow or block-accounting support
  in this repository, so no Windows parity is claimed; unsupported primitives
  fail closed instead of being simulated.
"""

from __future__ import annotations

import errno as errno_module
import os
import shutil
import stat as stat_module
import threading
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, NoReturn

from yantra import hostfs
from yantra.core.errors import YantraError

MIB: Final = 1024 * 1024

DEFAULT_RESERVE_BYTES: Final = 64 * MIB
DEFAULT_SAFETY_MARGIN_BYTES: Final = 128 * MIB
DEFAULT_WRITE_CHUNK_BYTES: Final = 1 * MIB
DEFAULT_MAX_DEMAND_BYTES: Final = 256 * MIB

MAX_RESERVE_BYTES: Final = 1024 * MIB
MAX_SAFETY_MARGIN_BYTES: Final = 4096 * MIB
MAX_WRITE_CHUNK_BYTES: Final = 8 * MIB
MAX_DEMAND_BYTES: Final = 1024 * MIB

DEFAULT_RESERVE_FILENAME: Final = ".yantra-emergency-reserve"
_MAX_FILENAME_LENGTH: Final = 128
_BLOCK_SIZE_BYTES: Final = 512


# ---------------------------------------------------------------------------
# Errors: typed, bounded and never carrying a host path or payload.
# ---------------------------------------------------------------------------


class DiskReserveError(YantraError):
    """Base class for emergency-reserve failures."""

    code = "disk_reserve_error"


class DiskReserveInvalidRequestError(DiskReserveError):
    """The caller supplied a path, demand or policy that violates the contract."""

    code = "disk_reserve_invalid_request"


class DiskReservePathRejectedError(DiskReserveInvalidRequestError):
    """The directory is relative, missing, a symlink, or on the wrong volume."""

    code = "disk_reserve_path_rejected"


class DiskReserveChangedError(DiskReserveError):
    """The trusted directory or reserve file identity changed after selection."""

    code = "disk_reserve_changed"


class DiskReserveUnprovenAllocationError(DiskReserveError):
    """The reserve file exists but real allocation cannot be proven."""

    code = "disk_reserve_unproven_allocation"


class DiskReserveInsufficientSpaceError(DiskReserveError):
    """The volume cannot accommodate the requested reserve bytes."""

    code = "disk_reserve_insufficient_space"


class DiskReserveUnsupportedError(DiskReserveError):
    """The host lacks the primitives required for a trustworthy reserve."""

    code = "disk_reserve_unsupported"


class DiskReserveStateError(DiskReserveError):
    """The lifecycle was driven out of order (double release, close, ...)."""

    code = "disk_reserve_state"


class DiskReserveIOError(DiskReserveError):
    """A filesystem operation failed for a reason other than capacity."""

    code = "disk_reserve_io"


# ---------------------------------------------------------------------------
# Internal injection seams.
#
# They are module-level indirections so tests can substitute scripted
# allocation/stat/fsync behaviour without modifying the host. They are private
# and carry no compatibility promise; production callers use the public API.
# ---------------------------------------------------------------------------

_lstat = hostfs.lstat
_stat = hostfs.stat
_fstat = hostfs.fstat
_fsync = hostfs.fsync
_write = os.write
_open = hostfs.open
_statvfs = getattr(os, "statvfs", None)
_allocated_bytes = hostfs.allocated_bytes


def _free_bytes(directory: str) -> int | None:
    """Return free bytes available to this user, or ``None`` when unprovable."""
    if _statvfs is not None:
        result = _statvfs(directory)
        return int(result.f_bavail) * int(result.f_frsize)
    if os.name == "nt":
        return shutil.disk_usage(directory).free  # GetDiskFreeSpaceExW; honours quotas
    return None


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DiskReservePolicy:
    """Bounded reserve sizes and the single trusted file name.

    ``reserve_bytes`` is the preallocated emergency reserve. ``safety_margin``
    is the headroom kept free for the filesystem, WAL, journals and unrelated
    host activity. ``max_demand_bytes`` bounds a single admission request so a
    caller cannot ask the reserve to cover an unbounded write.
    """

    reserve_bytes: int = DEFAULT_RESERVE_BYTES
    safety_margin_bytes: int = DEFAULT_SAFETY_MARGIN_BYTES
    write_chunk_bytes: int = DEFAULT_WRITE_CHUNK_BYTES
    max_demand_bytes: int = DEFAULT_MAX_DEMAND_BYTES
    file_name: str = DEFAULT_RESERVE_FILENAME

    def __post_init__(self) -> None:
        if not 0 < self.reserve_bytes <= MAX_RESERVE_BYTES:
            raise DiskReserveInvalidRequestError(
                f"reserve_bytes must be between 1 and {MAX_RESERVE_BYTES}"
            )
        if not 0 <= self.safety_margin_bytes <= MAX_SAFETY_MARGIN_BYTES:
            raise DiskReserveInvalidRequestError(
                f"safety_margin_bytes must be between 0 and {MAX_SAFETY_MARGIN_BYTES}"
            )
        if not 0 < self.write_chunk_bytes <= MAX_WRITE_CHUNK_BYTES:
            raise DiskReserveInvalidRequestError(
                f"write_chunk_bytes must be between 1 and {MAX_WRITE_CHUNK_BYTES}"
            )
        if self.write_chunk_bytes > self.reserve_bytes:
            raise DiskReserveInvalidRequestError("write_chunk_bytes cannot exceed reserve_bytes")
        if not 0 < self.max_demand_bytes <= MAX_DEMAND_BYTES:
            raise DiskReserveInvalidRequestError(
                f"max_demand_bytes must be between 1 and {MAX_DEMAND_BYTES}"
            )
        name = self.file_name
        if (
            not name
            or len(name) > _MAX_FILENAME_LENGTH
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            raise DiskReserveInvalidRequestError("file_name must be one plain filename")


@dataclass(frozen=True, slots=True)
class DirectoryIdentity:
    """Recorded identity of the trusted reserve directory."""

    device: int
    inode: int


@dataclass(frozen=True, slots=True)
class SpaceSample:
    """A single free-space observation for one directory."""

    available_bytes: int
    device: int


@dataclass(frozen=True, slots=True)
class ReserveEvidence:
    """Proof that the reserve file occupies real bytes on the trusted volume."""

    requested_bytes: int
    allocated_bytes: int
    size_bytes: int
    device: int
    inode: int
    directory_device: int
    file_fsynced: bool
    directory_fsynced: bool


@dataclass(frozen=True, slots=True)
class ReleaseResult:
    """Outcome of the single controlled reserve release."""

    released_bytes: int
    file_removed: bool
    externally_missing: bool
    directory_fsynced: bool
    state: ReserveState


class ReserveState(StrEnum):
    """Lifecycle of one reserve instance."""

    READY = "ready"
    RELEASED = "released"
    CLOSED = "closed"


class DiskPressure(StrEnum):
    """Coarse free-space classification used by host diagnostics."""

    NORMAL = "normal"
    LOW = "low"
    CRITICAL = "critical"
    UNKNOWN = "unknown"


class AdmissionReason(StrEnum):
    """Why a consequential write was admitted or denied."""

    ADMITTED = "admitted"
    INSUFFICIENT_HEADROOM = "insufficient_headroom"
    RESERVE_RELEASED = "reserve_released"
    RESERVE_CLOSED = "reserve_closed"
    RESERVE_UNPROVEN = "reserve_unproven"
    PROBE_UNAVAILABLE = "probe_unavailable"
    VOLUME_CHANGED = "volume_changed"


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """Result of charging a predicted write against free space and the reserve."""

    admitted: bool
    reason: AdmissionReason
    demand_bytes: int
    required_bytes: int
    free_bytes: int | None
    free_after_demand_bytes: int | None
    state: ReserveState
    pressure: DiskPressure


SpaceProbe = Callable[[str], SpaceSample]


def default_space_probe(directory: str) -> SpaceSample:
    """Read free space and device identity from the host filesystem.

    Raises ``DiskReserveUnsupportedError`` when the host cannot provide the
    figures; callers must treat that as unavailable evidence, not as free
    space.
    """
    try:
        observed = _stat(directory)
        free = _free_bytes(directory)
    except OSError:
        raise DiskReserveUnsupportedError(
            "free-space probing failed for the reserve directory"
        ) from None
    if free is None:
        raise DiskReserveUnsupportedError("free-space probing is unavailable on this host")
    available = max(0, free)
    return SpaceSample(available_bytes=available, device=int(observed.st_dev))


# ---------------------------------------------------------------------------
# Reserve lifecycle.
# ---------------------------------------------------------------------------


class DiskReserve:
    """A preallocated emergency reserve file with guarded release/recreation.

    Instances are created through :meth:`open`, which validates the trusted
    directory policy and immediately allocates the reserve. All lifecycle
    transitions and admission decisions are serialised by an internal lock
    because the durable writer thread and host diagnostics may call
    concurrently.
    """

    def __init__(
        self,
        directory: Path,
        *,
        identity: DirectoryIdentity,
        policy: DiskReservePolicy,
        probe: SpaceProbe,
        evidence: ReserveEvidence,
    ) -> None:
        self._directory = directory
        self._identity = identity
        self._policy = policy
        self._probe = probe
        self._evidence = evidence
        self._state = ReserveState.READY
        self._release_count = 0
        self._lock = threading.Lock()

    # -- construction -------------------------------------------------------

    @classmethod
    def open(
        cls,
        directory: str | os.PathLike[str],
        *,
        policy: DiskReservePolicy | None = None,
        expected_volume_of: str | os.PathLike[str] | None = None,
        probe: SpaceProbe | None = None,
    ) -> DiskReserve:
        """Validate the trusted directory, then allocate the reserve.

        ``expected_volume_of`` is the trusted database workspace directory.
        When supplied, the reserve directory must live on the same device so
        releasing the reserve actually helps that store.

        Raises a ``DiskReserveError`` subclass on any unproven condition; a
        partially created reserve file is removed before the error escapes.
        """
        effective_policy = policy or DiskReservePolicy()
        if not hostfs.supports_dir_fd(hostfs.open, hostfs.unlink):
            raise DiskReserveUnsupportedError(
                "verified directory-relative file operations are unavailable on this host"
            )
        path = Path(directory)
        if not path.is_absolute():
            raise DiskReservePathRejectedError("the reserve directory must be an absolute path")
        try:
            observed = _lstat(str(path))
        except FileNotFoundError:
            raise DiskReservePathRejectedError("the reserve directory does not exist") from None
        except OSError:
            raise DiskReservePathRejectedError(
                "the reserve directory cannot be inspected"
            ) from None
        if stat_module.S_ISLNK(observed.st_mode):
            raise DiskReservePathRejectedError("the reserve directory must not be a symlink")
        if not stat_module.S_ISDIR(observed.st_mode):
            raise DiskReservePathRejectedError("the reserve directory must be a directory")

        identity = DirectoryIdentity(device=int(observed.st_dev), inode=int(observed.st_ino))

        if expected_volume_of is not None:
            volume_path = Path(expected_volume_of)
            if not volume_path.is_absolute():
                raise DiskReservePathRejectedError(
                    "the trusted store directory must be an absolute path"
                )
            try:
                volume_stat = _stat(str(volume_path))
            except FileNotFoundError:
                raise DiskReservePathRejectedError(
                    "the trusted store directory does not exist"
                ) from None
            except OSError:
                raise DiskReservePathRejectedError(
                    "the trusted store directory cannot be inspected"
                ) from None
            if not stat_module.S_ISDIR(volume_stat.st_mode):
                raise DiskReservePathRejectedError(
                    "the trusted store directory must be a directory"
                )
            if int(volume_stat.st_dev) != identity.device:
                raise DiskReservePathRejectedError(
                    "the reserve directory is on a different volume from the trusted store"
                )

        instance = cls(
            path,
            identity=identity,
            policy=effective_policy,
            probe=probe or default_space_probe,
            evidence=ReserveEvidence(
                requested_bytes=effective_policy.reserve_bytes,
                allocated_bytes=0,
                size_bytes=0,
                device=identity.device,
                inode=0,
                directory_device=identity.device,
                file_fsynced=False,
                directory_fsynced=False,
            ),
        )
        evidence = instance._install_reserve()
        instance._evidence = evidence
        return instance

    # -- public properties --------------------------------------------------

    @property
    def state(self) -> ReserveState:
        return self._state

    @property
    def policy(self) -> DiskReservePolicy:
        return self._policy

    @property
    def identity(self) -> DirectoryIdentity:
        return self._identity

    @property
    def evidence(self) -> ReserveEvidence:
        """Allocation proof for the current reserve; None-equivalent after release."""
        return self._evidence

    @property
    def release_count(self) -> int:
        return self._release_count

    @property
    def directory(self) -> str:
        """Operator-facing canonical directory; never embedded in error messages."""
        return str(self._directory)

    # -- admission ----------------------------------------------------------

    def admit(self, demand_bytes: int) -> AdmissionDecision:
        """Charge predicted dataset/WAL growth plus margin and reserve.

        The required headroom is ``demand + safety_margin + reserve_bytes``,
        mirroring the specification sentence "free space minus reserved demand
        is below safety margin (... plus reserve)". A denied decision is not an
        error: it is the truthful answer that the write must not proceed.
        """
        with self._lock:
            if not 0 <= demand_bytes <= self._policy.max_demand_bytes:
                raise DiskReserveInvalidRequestError(
                    f"demand_bytes must be between 0 and {self._policy.max_demand_bytes}"
                )
            if self._state is ReserveState.CLOSED:
                return self._decision(
                    admitted=False,
                    reason=AdmissionReason.RESERVE_CLOSED,
                    demand=demand_bytes,
                    free=None,
                    pressure=DiskPressure.UNKNOWN,
                )
            if self._state is ReserveState.RELEASED:
                return self._decision(
                    admitted=False,
                    reason=AdmissionReason.RESERVE_RELEASED,
                    demand=demand_bytes,
                    free=None,
                    pressure=DiskPressure.UNKNOWN,
                )
            if not self._reserve_still_allocated():
                return self._decision(
                    admitted=False,
                    reason=AdmissionReason.RESERVE_UNPROVEN,
                    demand=demand_bytes,
                    free=None,
                    pressure=DiskPressure.UNKNOWN,
                )
            try:
                sample = self._probe(str(self._directory))
            except (DiskReserveUnsupportedError, OSError):
                return self._decision(
                    admitted=False,
                    reason=AdmissionReason.PROBE_UNAVAILABLE,
                    demand=demand_bytes,
                    free=None,
                    pressure=DiskPressure.UNKNOWN,
                )
            if int(sample.device) != self._identity.device:
                return self._decision(
                    admitted=False,
                    reason=AdmissionReason.VOLUME_CHANGED,
                    demand=demand_bytes,
                    free=max(0, sample.available_bytes),
                    pressure=DiskPressure.UNKNOWN,
                )
            free = max(0, sample.available_bytes)
            required = demand_bytes + self._policy.safety_margin_bytes + self._policy.reserve_bytes
            admitted = free >= required
            return self._decision(
                admitted=admitted,
                reason=(
                    AdmissionReason.ADMITTED if admitted else AdmissionReason.INSUFFICIENT_HEADROOM
                ),
                demand=demand_bytes,
                free=free,
                pressure=self._classify(free),
            )

    def pressure(self) -> DiskPressure:
        """Classify current free space without admitting or changing anything."""
        try:
            sample = self._probe(str(self._directory))
        except (DiskReserveUnsupportedError, OSError):
            return DiskPressure.UNKNOWN
        if int(sample.device) != self._identity.device:
            return DiskPressure.UNKNOWN
        return self._classify(max(0, sample.available_bytes))

    def measure(self) -> SpaceSample | None:
        """Return a device-verified free-space sample, or ``None`` when unknown.

        Unlike :meth:`admit` this charges no demand and does not change the
        lifecycle state, so a writer can decide whether a bounded critical
        commit fits in currently available space and, after a release, whether
        the freed bytes were enough. ``None`` means the evidence is
        unavailable, the directory moved to another device or the reserve was
        closed; callers must treat it as failure, never as free space.
        """
        with self._lock:
            if self._state is ReserveState.CLOSED:
                return None
            try:
                sample = self._probe(str(self._directory))
            except (DiskReserveUnsupportedError, OSError):
                return None
            if int(sample.device) != self._identity.device:
                return None
            return SpaceSample(
                available_bytes=max(0, int(sample.available_bytes)),
                device=int(sample.device),
            )

    def _classify(self, free: int) -> DiskPressure:
        policy = self._policy
        if free < policy.safety_margin_bytes:
            return DiskPressure.CRITICAL
        if free < policy.safety_margin_bytes + policy.reserve_bytes:
            return DiskPressure.LOW
        return DiskPressure.NORMAL

    def _decision(
        self,
        *,
        admitted: bool,
        reason: AdmissionReason,
        demand: int,
        free: int | None,
        pressure: DiskPressure,
    ) -> AdmissionDecision:
        required = demand + self._policy.safety_margin_bytes + self._policy.reserve_bytes
        return AdmissionDecision(
            admitted=admitted,
            reason=reason,
            demand_bytes=demand,
            required_bytes=required,
            free_bytes=free,
            free_after_demand_bytes=None if free is None else free - demand,
            state=self._state,
            pressure=pressure,
        )

    # -- release / recreation ----------------------------------------------

    def release_once(self) -> ReleaseResult:
        """Release the reserve exactly once, then refuse new writes.

        The reserve file is removed only when its identity still matches the
        file this instance created. A missing file is reported truthfully as
        externally missing and still moves the instance to ``RELEASED``,
        because no reserve remains. A replaced file raises
        ``DiskReserveChangedError`` and is left untouched.
        """
        with self._lock:
            if self._state is ReserveState.CLOSED:
                raise DiskReserveStateError("a closed reserve cannot be released")
            if self._state is ReserveState.RELEASED:
                raise DiskReserveStateError("the emergency reserve was already released once")
            directory_fd = self._open_directory()
            try:
                removed = self._unlink_owned(directory_fd, self._evidence.inode)
                directory_fsynced = False
                if removed:
                    try:
                        self._fsync_directory(directory_fd)
                    except DiskReserveUnprovenAllocationError:
                        # The file was unlinked even if the directory flush failed.
                        pass
                    else:
                        directory_fsynced = True
            finally:
                os.close(directory_fd)
            self._release_count += 1
            self._state = ReserveState.RELEASED
            self._evidence = ReserveEvidence(
                requested_bytes=self._policy.reserve_bytes,
                allocated_bytes=0,
                size_bytes=0,
                device=self._identity.device,
                inode=0,
                directory_device=self._identity.device,
                file_fsynced=False,
                directory_fsynced=False,
            )
            return ReleaseResult(
                released_bytes=self._policy.reserve_bytes if removed else 0,
                file_removed=removed,
                externally_missing=not removed,
                directory_fsynced=directory_fsynced,
                state=self._state,
            )

    def recreate(self) -> ReserveEvidence:
        """Reallocate the reserve after a release, before writes resume.

        A failed attempt leaves the instance in ``RELEASED`` so no
        consequential write is admitted until real allocation is proven.
        """
        with self._lock:
            if self._state is ReserveState.CLOSED:
                raise DiskReserveStateError("a closed reserve cannot be recreated")
            if self._state is ReserveState.READY:
                raise DiskReserveStateError("the emergency reserve is already allocated")
            evidence = self._install_reserve()
            self._evidence = evidence
            self._state = ReserveState.READY
            return evidence

    def close(self) -> None:
        """Remove the owned reserve file and enter the terminal ``CLOSED`` state.

        Idempotent. A file whose identity no longer matches is never deleted;
        that raises ``DiskReserveChangedError`` and leaves the bytes in place
        for the operator to inspect.
        """
        with self._lock:
            if self._state is ReserveState.CLOSED:
                return
            if self._state is ReserveState.READY:
                directory_fd = self._open_directory()
                try:
                    removed = self._unlink_owned(directory_fd, self._evidence.inode)
                    if removed:
                        self._fsync_directory(directory_fd)
                finally:
                    os.close(directory_fd)
            self._state = ReserveState.CLOSED

    # -- allocation internals ----------------------------------------------

    def _install_reserve(self) -> ReserveEvidence:
        policy = self._policy
        directory_fd = self._open_directory()
        created_inode: int | None = None
        try:
            self._require_absent(directory_fd)
            sample = self._require_probe(str(self._directory))
            if int(sample.device) != self._identity.device:
                raise DiskReserveChangedError(
                    "free-space probing reported a different volume than the reserve directory"
                )
            if sample.available_bytes < policy.reserve_bytes:
                raise DiskReserveInsufficientSpaceError(
                    "free space is below the emergency reserve size"
                )

            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | hostfs.O_NOFOLLOW
            flags |= hostfs.O_CLOEXEC
            try:
                fd = _open(policy.file_name, flags, 0o600, dir_fd=directory_fd)
            except FileExistsError:
                raise DiskReservePathRejectedError(
                    "a foreign entry already occupies the reserve path"
                ) from None
            except OSError as exc:
                _raise_filesystem_error(exc, context="creating the emergency reserve")
            try:
                created = _fstat(fd)
                if not stat_module.S_ISREG(created.st_mode):
                    raise DiskReservePathRejectedError(
                        "the emergency reserve path is not a regular file"
                    )
                created_inode = int(created.st_ino)
                created_device = int(created.st_dev)
                if created_device != self._identity.device:
                    raise DiskReserveChangedError(
                        "the emergency reserve was created on a different volume"
                    )
                try:
                    _write_bounded(fd, policy.reserve_bytes, policy.write_chunk_bytes)
                except DiskReserveError:
                    raise
                except OSError as exc:
                    _raise_filesystem_error(exc, context="allocating the emergency reserve")
                try:
                    _fsync(fd)
                except OSError:
                    raise DiskReserveUnprovenAllocationError(
                        "the emergency reserve file could not be flushed to stable storage"
                    ) from None
                observed = _fstat(fd)
                allocated = _allocated_bytes(fd, observed)
            finally:
                os.close(fd)

            if int(observed.st_size) != policy.reserve_bytes:
                raise DiskReserveUnprovenAllocationError(
                    "the emergency reserve does not contain the requested number of bytes"
                )
            if allocated < policy.reserve_bytes:
                raise DiskReserveUnprovenAllocationError(
                    "allocated block evidence does not cover the requested reserve size"
                )
            self._fsync_directory(directory_fd)
            return ReserveEvidence(
                requested_bytes=policy.reserve_bytes,
                allocated_bytes=allocated,
                size_bytes=int(observed.st_size),
                device=created_device,
                inode=created_inode,
                directory_device=self._identity.device,
                file_fsynced=True,
                directory_fsynced=True,
            )
        except BaseException:
            if created_inode is not None:
                self._unlink_owned(directory_fd, created_inode, tolerate_errors=True)
            raise
        finally:
            os.close(directory_fd)

    def _require_absent(self, directory_fd: int) -> None:
        try:
            observed = hostfs.stat(
                self._policy.file_name, dir_fd=directory_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            return
        except OSError as exc:
            _raise_filesystem_error(exc, context="inspecting the reserve path")
        if stat_module.S_ISLNK(observed.st_mode):
            raise DiskReservePathRejectedError("the reserve path is a symlink")
        raise DiskReservePathRejectedError("a foreign entry already occupies the reserve path")

    def _require_probe(self, directory: str) -> SpaceSample:
        try:
            return self._probe(directory)
        except DiskReserveUnsupportedError:
            raise
        except OSError:
            raise DiskReserveUnsupportedError(
                "free-space evidence is unavailable for the reserve directory"
            ) from None

    def _open_directory(self) -> int:
        flags = os.O_RDONLY | hostfs.O_DIRECTORY | hostfs.O_NOFOLLOW
        flags |= hostfs.O_CLOEXEC
        try:
            fd = hostfs.open(str(self._directory), flags)
        except OSError as exc:
            _raise_filesystem_error(exc, context="opening the reserve directory")
        try:
            observed = _fstat(fd)
        except OSError:
            os.close(fd)
            raise DiskReserveIOError("the reserve directory cannot be revalidated") from None
        if not stat_module.S_ISDIR(observed.st_mode):
            os.close(fd)
            raise DiskReserveChangedError("the reserve directory is no longer a directory")
        if (int(observed.st_dev), int(observed.st_ino)) != (
            self._identity.device,
            self._identity.inode,
        ):
            os.close(fd)
            raise DiskReserveChangedError("the reserve directory identity changed")
        return fd

    def _revalidate_directory(self) -> None:
        os.close(self._open_directory())

    def _reserve_still_allocated(self) -> bool:
        directory_fd = self._open_directory()
        try:
            observed = hostfs.stat(
                self._policy.file_name, dir_fd=directory_fd, follow_symlinks=False
            )
            if not stat_module.S_ISREG(observed.st_mode):
                return False
            fd = hostfs.open(
                self._policy.file_name,
                os.O_RDONLY | hostfs.O_NOFOLLOW | hostfs.O_CLOEXEC,
                dir_fd=directory_fd,
            )
            try:
                allocated = _allocated_bytes(fd, hostfs.fstat(fd))
            finally:
                os.close(fd)
        except OSError:
            return False
        finally:
            os.close(directory_fd)
        return (
            stat_module.S_ISREG(observed.st_mode)
            and observed.st_ino == self._evidence.inode
            and observed.st_dev == self._identity.device
            and observed.st_size == self._policy.reserve_bytes
            and allocated >= self._policy.reserve_bytes
        )

    def _unlink_owned(
        self, directory_fd: int, expected_inode: int, *, tolerate_errors: bool = False
    ) -> bool:
        name = self._policy.file_name
        try:
            observed = hostfs.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if tolerate_errors:
                return False
            _raise_filesystem_error(exc, context="inspecting the reserve file")
        changed = (
            not stat_module.S_ISREG(observed.st_mode)
            or int(observed.st_ino) != expected_inode
            or int(observed.st_dev) != self._identity.device
        )
        if changed:
            if tolerate_errors:
                return False
            raise DiskReserveChangedError(
                "the reserve file no longer matches the file this instance created"
            )
        try:
            hostfs.unlink(name, dir_fd=directory_fd)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if tolerate_errors:
                return False
            _raise_filesystem_error(exc, context="removing the reserve file")
        return True

    def _fsync_directory(self, directory_fd: int) -> None:
        try:
            _fsync(directory_fd)
        except OSError:
            raise DiskReserveUnprovenAllocationError(
                "the reserve directory entry could not be flushed to stable storage"
            ) from None


def _write_bounded(fd: int, total_bytes: int, chunk_bytes: int) -> None:
    """Write exactly ``total_bytes`` of zeros in bounded chunks."""
    chunk = b"\x00" * chunk_bytes
    remaining = total_bytes
    while remaining > 0:
        size = chunk_bytes if remaining >= chunk_bytes else remaining
        written = _write(fd, chunk[:size])
        if written <= 0:
            raise OSError(errno_module.EIO, "short write while allocating the reserve")
        remaining -= written


def _raise_filesystem_error(exc: OSError, *, context: str) -> NoReturn:
    """Translate an errno into a bounded, path-free error."""
    code = exc.errno
    if code in (errno_module.ENOSPC, getattr(errno_module, "EDQUOT", errno_module.ENOSPC)):
        raise DiskReserveInsufficientSpaceError(
            f"{context} failed: no space left on the volume"
        ) from None
    if code == errno_module.ENOENT:
        raise DiskReserveChangedError(f"{context} failed: the path disappeared") from None
    if code == errno_module.EXDEV:
        raise DiskReservePathRejectedError(f"{context} failed: cross-device operation") from None
    raise DiskReserveIOError(f"{context} failed") from None
