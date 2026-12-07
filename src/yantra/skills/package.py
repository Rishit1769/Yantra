"""Bounded, immutable skill package input (dream_build.md §10.1-10.3).

Scope
-----
This module binds a validated manifest to an exact, bounded, read-only file set:

* the file set is either an explicit ``{relative path: bytes}`` mapping or a
  local directory. A directory is consumed through pinned descriptors: the root
  and every subdirectory are opened relative to an already-verified descriptor
  with ``O_DIRECTORY | O_NOFOLLOW``, entries are streamed so the entry cap
  bounds actual consumption, and each file is opened ``O_NOFOLLOW |
  O_NONBLOCK`` relative to its verified parent and re-checked by ``fstat`` for
  type, device and inode before any byte is read. A symbolic link, junction,
  device, FIFO, socket, substitute or any other non-regular file fails the
  whole package. A host without these primitives is refused rather than
  silently falling back to path-based traversal;
* every path goes through :func:`yantra.skills.manifest.require_safe_skill_path`,
  every duplicate is rejected case-insensitively, and every file must be the
  declared instruction document or a declared resource. Undeclared files,
  declared executable content and executable payloads detected by content
  (ELF, PE, Mach-O, Java class, shebang) are refused even before size checks;
* each declared resource must be present with exactly the declared SHA-256 and,
  when declared, the declared size. A missing, extra, altered or renamed byte
  set is an integrity failure, never a partial load;
* per-file, per-instruction, aggregate byte, file-count and resource-count
  bounds are explicit and ceiling-checked, so a manifest cannot request an
  unbounded read;
* the package digest is a canonical JSON SHA-256 over the manifest digest and
  the sorted ``(path, media_type, sha256, size)`` of the instruction document
  and every resource. Identical input bytes and an identical manifest produce
  the identical digest regardless of mapping insertion order or filesystem
  metadata.

Trust boundary
--------------
Instruction text and resource content are lower-trust context. They are
returned as inert bytes; nothing here parses, evaluates, imports or executes
them, and nothing here grants a tool, scope or permission. Declarations in the
manifest stay requirements for the registry to evaluate. Approval and
revocation are registry state and cannot be asserted by a package.

What this module deliberately does not claim
--------------------------------------------
* Archives are never opened or extracted. A ZIP/TAR file is an ordinary file
  and is rejected as an undeclared resource or unsupported media type; there is
  no expansion rule to bound because expansion is out of scope.
* Windows and non-POSIX hosts are not verified here. The path and file checks
  are written to fail closed, but no Windows parity evidence is claimed.
* Blocking. Directory reads are synchronous; call from a worker thread.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from pydantic import JsonValue

from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
)
from yantra.skills.manifest import (
    SkillError,
    SkillManifest,
    SkillManifestInvalidError,
    SkillRuntimeIncompatibleError,
    is_executable_suffix,
    looks_like_executable_payload,
    parse_runtime_version,
    require_manifest_integrity,
    require_safe_skill_path,
)

# ---------------------------------------------------------------------------
# Public constants.
# ---------------------------------------------------------------------------

#: Domain separator for the immutable package digest.
PACKAGE_DIGEST_SCHEMA: Final = "skill.package/1"

#: Fixed media type of the instruction document.
INSTRUCTION_MEDIA_TYPE: Final = "text/markdown"

#: Default bounds for one package load.
DEFAULT_MAX_FILES: Final = 64
DEFAULT_MAX_FILE_BYTES: Final = 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES: Final = 8 * 1024 * 1024
DEFAULT_MAX_INSTRUCTIONS_BYTES: Final = 512 * 1024
DEFAULT_MAX_RESOURCES: Final = 32
DEFAULT_MAX_MANIFEST_BYTES: Final = 64 * 1024

#: Ceilings accepted for the corresponding limit fields.
MAX_FILES_CEILING: Final = 512
MAX_FILE_BYTES_CEILING: Final = 16 * 1024 * 1024
MAX_TOTAL_BYTES_CEILING: Final = 64 * 1024 * 1024
MAX_INSTRUCTIONS_BYTES_CEILING: Final = 4 * 1024 * 1024
MAX_RESOURCES_CEILING: Final = 128
MAX_MANIFEST_BYTES_CEILING: Final = 1024 * 1024

#: Directory walk bounds.
MAX_DIRECTORY_DEPTH: Final = 8
_MAX_SCANNED_ENTRIES_PER_FILE: Final = 8
_READ_CHUNK_BYTES: Final = 64 * 1024

_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY: Final = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK: Final = getattr(os, "O_NONBLOCK", 0)
_O_CLOEXEC: Final = getattr(os, "O_CLOEXEC", 0)
_O_BINARY: Final = getattr(os, "O_BINARY", 0)

_DIRECTORY_OPEN_FLAGS: Final = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC | _O_BINARY
_FILE_OPEN_FLAGS: Final = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC | _O_BINARY

#: Private injection seams, mirroring the artifact byte primitives. Tests
#: script races through these; production callers never touch them.
_stat = os.stat
_fstat = os.fstat
_open = os.open
_scandir = os.scandir


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class SkillPackageError(SkillError):
    """Base class for skill package failures."""

    code = "skill_package_error"


class SkillPackageInvalidError(SkillPackageError):
    """The package is unsafe, malformed or requests a declaration it may not."""

    code = "skill_package_invalid"


class SkillPackageLimitExceededError(SkillPackageError):
    """The package would exceed an explicit bound."""

    code = "skill_package_limit_exceeded"


class SkillPackageIntegrityError(SkillPackageError):
    """Declared digest/size or the expected package digest does not match."""

    code = "skill_package_integrity"


class SkillPackageUnsupportedHostError(SkillPackageError):
    """The host cannot provide the primitives the directory loader requires.

    The loader refuses rather than falling back to unprotected path-based
    traversal, so a package cannot be read through a substitutable path.
    """

    code = "skill_package_unsupported_host"


# ---------------------------------------------------------------------------
# Value types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SkillPackageLimits:
    """Explicit bounds for one package load or verification.

    ``max_file_bytes`` and ``max_instructions_bytes`` bound a single file,
    ``max_total_bytes`` bounds the sum of every package file, and
    ``max_files``/``max_resources`` bound counts. ``max_manifest_bytes`` is
    forwarded to manifest parsing.
    """

    max_files: int = DEFAULT_MAX_FILES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    max_instructions_bytes: int = DEFAULT_MAX_INSTRUCTIONS_BYTES
    max_resources: int = DEFAULT_MAX_RESOURCES
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES

    def __post_init__(self) -> None:
        _require_bound("max_files", self.max_files, MAX_FILES_CEILING)
        _require_bound("max_file_bytes", self.max_file_bytes, MAX_FILE_BYTES_CEILING)
        _require_bound("max_total_bytes", self.max_total_bytes, MAX_TOTAL_BYTES_CEILING)
        _require_bound(
            "max_instructions_bytes",
            self.max_instructions_bytes,
            MAX_INSTRUCTIONS_BYTES_CEILING,
        )
        _require_bound("max_resources", self.max_resources, MAX_RESOURCES_CEILING)
        _require_bound("max_manifest_bytes", self.max_manifest_bytes, MAX_MANIFEST_BYTES_CEILING)
        if self.max_instructions_bytes > self.max_file_bytes:
            raise SkillPackageInvalidError("max_instructions_bytes cannot exceed max_file_bytes")
        if self.max_file_bytes > self.max_total_bytes:
            raise SkillPackageInvalidError("max_file_bytes cannot exceed max_total_bytes")


@dataclass(frozen=True, slots=True)
class SkillFile:
    """One verified file of an immutable skill package.

    ``content`` is inert bytes: lower-trust instruction/resource context, never
    an executable payload. It carries no filesystem locator.
    """

    path: str
    media_type: str
    sha256: str
    size_bytes: int
    content: bytes


@dataclass(frozen=True, slots=True)
class SkillPackage:
    """A validated manifest bound to its exact instruction and resource bytes."""

    manifest: SkillManifest
    instructions: SkillFile
    resources: tuple[SkillFile, ...]
    total_bytes: int
    package_digest: str


@dataclass(frozen=True, slots=True)
class SkillDirectoryCapabilities:
    """Host primitives the directory loader requires before it reads anything.

    ``dir_relative`` means ``os.open`` and ``os.stat`` accept ``dir_fd``,
    ``no_follow`` means ``O_NOFOLLOW`` and ``O_DIRECTORY`` exist, and
    ``descriptor_scan`` means ``os.scandir`` accepts an open directory
    descriptor. When any is missing the directory loader refuses the package;
    it never falls back to path-based traversal that a substitution could
    redirect.
    """

    dir_relative: bool
    no_follow: bool
    descriptor_scan: bool

    @property
    def complete(self) -> bool:
        return self.dir_relative and self.no_follow and self.descriptor_scan


def skill_directory_capabilities() -> SkillDirectoryCapabilities:
    """Report the primitives the directory loader requires on this host."""
    return SkillDirectoryCapabilities(
        dir_relative=(os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd),
        no_follow=hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY"),
        descriptor_scan=os.scandir in os.supports_fd,
    )


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def load_skill_package(
    manifest: SkillManifest,
    source: Mapping[str, bytes] | str | os.PathLike[str],
    *,
    runtime_version: str,
    limits: SkillPackageLimits | None = None,
) -> SkillPackage:
    """Validate a manifest against an exact, bounded, read-only file set.

    ``source`` is a relative-path-to-bytes mapping or a local package directory.
    Any safety, type, compatibility, bound or integrity failure raises a typed
    ``SkillPackageError``/``SkillManifestError`` and no partial package is
    returned. Blocking.
    """
    effective = _require_limits(limits)
    checked_manifest = _require_manifest(manifest)
    runtime = _require_runtime_version(runtime_version)
    if not checked_manifest.compatibility.contains(runtime):
        raise SkillRuntimeIncompatibleError("the skill package is not compatible with this runtime")
    if len(checked_manifest.resources) > effective.max_resources:
        raise SkillPackageLimitExceededError(
            "the skill package declares more resources than the bound allows"
        )

    files = _normalize_files(source, effective)
    _require_file_bounds(files, effective)
    _require_no_executable_payloads(files)

    instructions_bytes = files.get(checked_manifest.instructions)
    if instructions_bytes is None:
        raise SkillPackageIntegrityError("the declared skill instructions are absent")
    if len(instructions_bytes) > effective.max_instructions_bytes:
        raise SkillPackageLimitExceededError(
            "the skill instructions exceed the instruction byte bound"
        )
    _require_instruction_text(instructions_bytes)

    resources: list[SkillFile] = []
    for resource in checked_manifest.resources:
        data = files.get(resource.path)
        if data is None:
            raise SkillPackageIntegrityError("a declared skill resource is absent")
        actual = _sha256(data)
        if not hmac.compare_digest(actual, resource.sha256):
            raise SkillPackageIntegrityError("a declared skill resource does not match its digest")
        if resource.size_bytes is not None and resource.size_bytes != len(data):
            raise SkillPackageIntegrityError("a declared skill resource does not match its size")
        resources.append(
            SkillFile(
                path=resource.path,
                media_type=resource.media_type,
                sha256=actual,
                size_bytes=len(data),
                content=data,
            )
        )

    declared = {checked_manifest.instructions}
    declared.update(resource.path for resource in checked_manifest.resources)
    for path in files:
        if path not in declared:
            raise SkillPackageInvalidError("the skill package contains an undeclared file")

    instructions_file = SkillFile(
        path=checked_manifest.instructions,
        media_type=INSTRUCTION_MEDIA_TYPE,
        sha256=_sha256(instructions_bytes),
        size_bytes=len(instructions_bytes),
        content=instructions_bytes,
    )
    ordered = tuple(sorted(resources, key=lambda item: item.path))
    package = SkillPackage(
        manifest=checked_manifest,
        instructions=instructions_file,
        resources=ordered,
        total_bytes=sum(len(data) for data in files.values()),
        package_digest="",
    )
    return SkillPackage(
        manifest=package.manifest,
        instructions=package.instructions,
        resources=package.resources,
        total_bytes=package.total_bytes,
        package_digest=_package_digest(package),
    )


def verify_skill_package(
    manifest: SkillManifest,
    source: Mapping[str, bytes] | str | os.PathLike[str],
    *,
    runtime_version: str,
    expected_digest: object,
    limits: SkillPackageLimits | None = None,
) -> SkillPackage:
    """Reload a package and require its digest to equal ``expected_digest``.

    The manifest must still match its own digest, every file is re-read and
    re-hashed, and a changed byte, path, media type, size, manifest field or
    digest raises ``SkillPackageIntegrityError`` and returns nothing. Blocking.
    """
    if not isinstance(expected_digest, str) or not _is_sha256(expected_digest):
        raise SkillPackageInvalidError("expected_digest must be a lowercase hex SHA-256")
    package = load_skill_package(
        manifest,
        source,
        runtime_version=runtime_version,
        limits=limits,
    )
    if not hmac.compare_digest(package.package_digest, expected_digest):
        raise SkillPackageIntegrityError("the skill package does not match the expected digest")
    return package


def read_skill_package_directory(
    root: str | os.PathLike[str],
    *,
    limits: SkillPackageLimits | None = None,
) -> Mapping[str, bytes]:
    """Read a local package directory into a bounded relative-path mapping.

    Traversal is pinned to directory descriptors: each component is opened
    relative to an already-verified descriptor with ``O_DIRECTORY |
    O_NOFOLLOW`` and its device/inode is rechecked, files are opened with
    ``O_NOFOLLOW`` and ``O_NONBLOCK`` and rechecked by ``fstat`` before any
    read, and entries are streamed so the cap bounds actual consumption.
    Symbolic links, junctions, devices, FIFOs and sockets are refused; only
    regular files under a real directory are read. Executable content is
    refused here as well, so the reader cannot be used as a bypass. A host
    without the pinned-traversal primitives is refused with
    ``SkillPackageUnsupportedHostError``. The returned mapping is a fresh
    private copy. Blocking.
    """
    files = _normalize_files(root, _require_limits(limits))
    _require_no_executable_payloads(files)
    return files


def package_digest(package: object) -> str:
    """Return the canonical digest over a package's manifest and exact files."""
    if not isinstance(package, SkillPackage):
        raise SkillPackageInvalidError("package must be a SkillPackage")
    return _package_digest(package)


# ---------------------------------------------------------------------------
# Digest.
# ---------------------------------------------------------------------------


def _package_document(package: SkillPackage) -> dict[str, JsonValue]:
    return {
        "skill_id": package.manifest.skill_id,
        "version": package.manifest.version,
        "manifest_digest": package.manifest.digest,
        "instructions": {
            "path": package.instructions.path,
            "sha256": package.instructions.sha256,
            "size_bytes": package.instructions.size_bytes,
        },
        "resources": [
            {
                "path": resource.path,
                "media_type": resource.media_type,
                "sha256": resource.sha256,
                "size_bytes": resource.size_bytes,
            }
            for resource in package.resources
        ],
        "total_bytes": package.total_bytes,
    }


def _package_digest(package: SkillPackage) -> str:
    try:
        return canonical_json_digest(
            _package_document(package),
            schema_version=PACKAGE_DIGEST_SCHEMA,
            max_bytes=MAX_MANIFEST_BYTES_CEILING,
        )
    except CanonicalJSONError:
        raise SkillPackageLimitExceededError(
            "the skill package exceeds its canonical size bound"
        ) from None


# ---------------------------------------------------------------------------
# File set normalization.
# ---------------------------------------------------------------------------


def _normalize_files(
    source: Mapping[str, bytes] | str | os.PathLike[str],
    limits: SkillPackageLimits,
) -> dict[str, bytes]:
    if isinstance(source, Mapping):
        return _normalize_mapping(cast("Mapping[object, object]", source), limits)
    return _read_directory(source, limits)


def _normalize_mapping(
    source: Mapping[object, object], limits: SkillPackageLimits
) -> dict[str, bytes]:
    if not source:
        raise SkillPackageInvalidError("the skill package contains no files")
    if len(source) > limits.max_files:
        raise SkillPackageLimitExceededError(
            "the skill package contains more files than the bound allows"
        )
    files: dict[str, bytes] = {}
    folded: set[str] = set()
    total = 0
    for raw_path, raw_data in source.items():
        path = require_safe_skill_path(raw_path)
        if not isinstance(raw_data, bytes):
            raise SkillPackageInvalidError("a skill package file must be bytes")
        if len(raw_data) > limits.max_file_bytes:
            raise SkillPackageLimitExceededError(
                "a skill package file exceeds the per-file byte bound"
            )
        key = path.casefold()
        if path in files or key in folded:
            raise SkillPackageInvalidError("the skill package contains a duplicate file path")
        folded.add(key)
        files[path] = raw_data
        total += len(raw_data)
        if total > limits.max_total_bytes:
            raise SkillPackageLimitExceededError(
                "the skill package exceeds the aggregate byte bound"
            )
    return files


def _read_directory(root: str | os.PathLike[str], limits: SkillPackageLimits) -> dict[str, bytes]:
    """Walk one directory through pinned descriptors, bounded and no-follow.

    Entries are consumed one at a time from ``scandir``; the entry cap is
    checked before the entry is advanced, so an oversized directory is refused
    without materialising its listing. Every component is opened relative to an
    already-verified directory descriptor with ``O_DIRECTORY | O_NOFOLLOW``, and
    every file is re-checked by ``fstat`` identity after a non-blocking,
    no-follow open. The host must provide those primitives; otherwise the
    directory loader refuses the package (see
    :func:`skill_directory_capabilities`).
    """
    if not skill_directory_capabilities().complete:
        raise SkillPackageUnsupportedHostError(
            "this host cannot provide pinned descriptor-relative directory traversal"
        )
    try:
        path = Path(os.fspath(root))
    except TypeError:
        raise SkillPackageInvalidError("the skill package root is not a filesystem path") from None
    root_fd = _open_root(path)
    try:
        collector = _DirectoryCollector(limits)
        collector.walk(root_fd, "", 0)
    finally:
        os.close(root_fd)
    if not collector.files:
        raise SkillPackageInvalidError("the skill package contains no files")
    return collector.files


def _open_root(path: Path) -> int:
    """Open the package root as a pinned directory descriptor."""
    try:
        observed = os.lstat(path)
    except OSError:
        raise SkillPackageInvalidError("the skill package directory is not available") from None
    if stat.S_ISLNK(observed.st_mode):
        raise SkillPackageInvalidError("the skill package root must not be a symbolic link")
    if not stat.S_ISDIR(observed.st_mode):
        raise SkillPackageInvalidError("the skill package root must be a directory")
    try:
        descriptor = _open(path, _DIRECTORY_OPEN_FLAGS)
    except OSError:
        raise SkillPackageInvalidError(
            "the skill package directory could not be opened safely"
        ) from None
    try:
        opened = _fstat(descriptor)
        if not stat.S_ISDIR(opened.st_mode) or _identity(opened) != _identity(observed):
            raise SkillPackageInvalidError("the skill package directory changed while being opened")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


class _DirectoryCollector:
    """Streams a pinned directory tree into a bounded relative-path mapping."""

    def __init__(self, limits: SkillPackageLimits) -> None:
        self._limits = limits
        self.files: dict[str, bytes] = {}
        self._folded: set[str] = set()
        self._total = 0
        self._scanned = 0
        self._budget = limits.max_files * _MAX_SCANNED_ENTRIES_PER_FILE + 64

    def walk(self, directory_fd: int, prefix: str, depth: int) -> None:
        if depth > MAX_DIRECTORY_DEPTH:
            raise SkillPackageInvalidError("the skill package directory is nested too deeply")
        try:
            scan = _scandir(directory_fd)
        except OSError:
            raise SkillPackageInvalidError("the skill package directory is not readable") from None
        with scan:
            for entry in scan:
                self._scanned += 1
                if self._scanned > self._budget:
                    raise SkillPackageLimitExceededError(
                        "the skill package directory exceeds the bounded entry count"
                    )
                relative = self._relative(entry.name, prefix)
                observed = self._observe(directory_fd, entry.name)
                mode = observed.st_mode
                if stat.S_ISLNK(mode):
                    raise SkillPackageInvalidError("the skill package contains a symbolic link")
                if stat.S_ISDIR(mode):
                    self._descend(directory_fd, entry.name, relative, depth, observed)
                elif stat.S_ISREG(mode):
                    self._read_file(directory_fd, entry.name, relative, observed)
                else:
                    raise SkillPackageInvalidError("the skill package contains a non-regular file")

    def _relative(self, name: str, prefix: str) -> str:
        safe = require_safe_skill_path(name)
        return f"{prefix}/{safe}" if prefix else safe

    def _observe(self, directory_fd: int, name: str) -> os.stat_result:
        try:
            return _stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError:
            raise SkillPackageInvalidError("a skill package entry cannot be inspected") from None

    def _descend(
        self,
        directory_fd: int,
        name: str,
        relative: str,
        depth: int,
        observed: os.stat_result,
    ) -> None:
        try:
            child_fd = _open(name, _DIRECTORY_OPEN_FLAGS, dir_fd=directory_fd)
        except OSError:
            raise SkillPackageInvalidError(
                "a skill package directory changed while being opened"
            ) from None
        try:
            opened = _fstat(child_fd)
            if not stat.S_ISDIR(opened.st_mode) or _identity(opened) != _identity(observed):
                raise SkillPackageInvalidError(
                    "a skill package directory changed while being opened"
                )
            self.walk(child_fd, relative, depth + 1)
        finally:
            os.close(child_fd)

    def _read_file(
        self,
        directory_fd: int,
        name: str,
        relative: str,
        observed: os.stat_result,
    ) -> None:
        if len(self.files) >= self._limits.max_files:
            raise SkillPackageLimitExceededError(
                "the skill package contains more files than the bound allows"
            )
        key = relative.casefold()
        if relative in self.files or key in self._folded:
            raise SkillPackageInvalidError("the skill package contains a duplicate file path")
        try:
            descriptor = _open(name, _FILE_OPEN_FLAGS, dir_fd=directory_fd)
        except OSError:
            raise SkillPackageInvalidError(
                "a skill package file could not be opened safely"
            ) from None
        try:
            opened = _fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or _identity(opened) != _identity(observed):
                raise SkillPackageInvalidError("a skill package file changed while being opened")
            size = int(opened.st_size)
            if size > self._limits.max_file_bytes:
                raise SkillPackageLimitExceededError(
                    "a skill package file exceeds the per-file byte bound"
                )
            if self._total + size > self._limits.max_total_bytes:
                raise SkillPackageLimitExceededError(
                    "the skill package exceeds the aggregate byte bound"
                )
            try:
                data = _read_bounded(descriptor, self._limits.max_file_bytes)
                after = _fstat(descriptor)
            except OSError:
                raise SkillPackageInvalidError(
                    "a skill package file could not be read safely"
                ) from None
        finally:
            os.close(descriptor)
        if len(data) != size or int(after.st_size) != size:
            raise SkillPackageInvalidError("a skill package file changed while being read")
        self._folded.add(key)
        self.files[relative] = data
        self._total += len(data)


def _read_bounded(descriptor: int, max_bytes: int) -> bytes:
    """Read at most ``max_bytes`` from a pinned descriptor, one chunk at a time."""
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise SkillPackageLimitExceededError("a skill package file exceeds the per-file byte bound")
    return data


def _identity(info: os.stat_result) -> tuple[int, int]:
    return (int(info.st_dev), int(info.st_ino))


# ---------------------------------------------------------------------------
# Validation helpers.
# ---------------------------------------------------------------------------


def _require_limits(value: object) -> SkillPackageLimits:
    if value is None:
        return SkillPackageLimits()
    if not isinstance(value, SkillPackageLimits):
        raise SkillPackageInvalidError("limits must be SkillPackageLimits")
    return value


def _require_manifest(value: object) -> SkillManifest:
    return require_manifest_integrity(value)


def _require_runtime_version(value: object) -> tuple[int, int, int, int]:
    try:
        return parse_runtime_version(value)
    except SkillManifestInvalidError:
        raise SkillPackageInvalidError(
            "runtime_version must be a bounded dotted numeric version"
        ) from None


def _require_file_bounds(files: Mapping[str, bytes], limits: SkillPackageLimits) -> None:
    if not files:
        raise SkillPackageInvalidError("the skill package contains no files")
    if len(files) > limits.max_files:
        raise SkillPackageLimitExceededError(
            "the skill package contains more files than the bound allows"
        )
    total = sum(len(data) for data in files.values())
    if total > limits.max_total_bytes:
        raise SkillPackageLimitExceededError("the skill package exceeds the aggregate byte bound")


def _require_no_executable_payloads(files: Mapping[str, bytes]) -> None:
    for path, data in files.items():
        if is_executable_suffix(path):
            raise SkillPackageInvalidError("the skill package contains declared executable content")
        if looks_like_executable_payload(data):
            raise SkillPackageInvalidError("the skill package contains an executable payload")


def _require_instruction_text(data: bytes) -> None:
    if not data:
        raise SkillPackageInvalidError("the skill instructions are empty")
    if b"\x00" in data:
        raise SkillPackageInvalidError("the skill instructions contain a NUL byte")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillPackageInvalidError("the skill instructions are not valid UTF-8") from None


def _require_bound(name: str, value: object, ceiling: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= ceiling:
        raise SkillPackageLimitExceededError(
            f"{name} must be a positive integer no greater than {ceiling}"
        )


def _is_sha256(value: str) -> bool:
    if len(value) != 64:
        return False
    return all(char in "0123456789abcdef" for char in value)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_INSTRUCTIONS_BYTES",
    "DEFAULT_MAX_MANIFEST_BYTES",
    "DEFAULT_MAX_RESOURCES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "INSTRUCTION_MEDIA_TYPE",
    "MAX_DIRECTORY_DEPTH",
    "MAX_FILES_CEILING",
    "MAX_FILE_BYTES_CEILING",
    "MAX_INSTRUCTIONS_BYTES_CEILING",
    "MAX_MANIFEST_BYTES_CEILING",
    "MAX_RESOURCES_CEILING",
    "MAX_TOTAL_BYTES_CEILING",
    "PACKAGE_DIGEST_SCHEMA",
    "SkillDirectoryCapabilities",
    "SkillFile",
    "SkillPackage",
    "SkillPackageError",
    "SkillPackageIntegrityError",
    "SkillPackageInvalidError",
    "SkillPackageLimitExceededError",
    "SkillPackageLimits",
    "SkillPackageUnsupportedHostError",
    "load_skill_package",
    "package_digest",
    "read_skill_package_directory",
    "skill_directory_capabilities",
    "verify_skill_package",
]
