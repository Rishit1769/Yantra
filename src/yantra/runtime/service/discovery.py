"""Protected discovery metadata and secret storage for the runtime service.

Metadata is written atomically with owner-only permissions into a private
per-owner state directory. It identifies the endpoint, instance, protocol
version and process identity but never carries credentials. On POSIX reads
refuse metadata or directories owned by another user or readable by group or
other users. Loopback session secrets are held only in a :class:`SecretStore`.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

from pydantic import SecretStr

from yantra.core.errors import CredentialError, YantraError
from yantra.security.credentials import CredentialManager

PROTOCOL_VERSION = "1.0"
SCHEMA_VERSION = 1
EndpointKind = Literal["unix", "loopback"]

_METADATA_FILENAME = "instance.json"
_MAX_METADATA_BYTES = 64 * 1024
_PROCESS_MARKER = f"{os.getpid()}:{time.monotonic_ns()}"


class DiscoveryError(YantraError):
    """Base failure reading or writing discovery metadata."""

    code = "discovery_error"


class MetadataPermissionError(DiscoveryError):
    """Discovery metadata or its state directory is not owner-restricted."""

    code = "metadata_permission_denied"


class MetadataValidationError(DiscoveryError):
    """Discovery metadata is malformed or unsupported."""

    code = "metadata_invalid"


def current_process_marker() -> str:
    """Return a per-process identity marker stable for this process lifetime."""
    return _PROCESS_MARKER


def default_state_dir() -> Path:
    """Return the per-owner default state directory for local runtime metadata."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "Yantra" / "runtime"
        return Path.home() / "AppData" / "Local" / "Yantra" / "runtime"
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home:
        return Path(state_home) / "yantra" / "runtime"
    return Path.home() / ".local" / "state" / "yantra" / "runtime"


def metadata_path(state_dir: Path) -> Path:
    """Return the metadata file path in ``state_dir``."""
    return state_dir / _METADATA_FILENAME


@dataclass(frozen=True, slots=True)
class InstanceMetadata:
    """Versioned endpoint metadata published for clients; never holds secrets."""

    instance_id: str
    protocol_version: str
    schema_version: int
    endpoint_kind: EndpointKind
    endpoint: str
    pid: int
    process_start_marker: str
    created_at: str

    def to_json(self) -> str:
        """Serialize deterministically to JSON."""
        payload = {
            "instance_id": self.instance_id,
            "protocol_version": self.protocol_version,
            "schema_version": self.schema_version,
            "endpoint_kind": self.endpoint_kind,
            "endpoint": self.endpoint,
            "pid": self.pid,
            "process_start_marker": self.process_start_marker,
            "created_at": self.created_at,
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> InstanceMetadata:
        """Parse and validate one metadata document."""
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise MetadataValidationError("discovery metadata is not valid JSON") from exc
        if not isinstance(decoded, dict):
            raise MetadataValidationError("discovery metadata must be a JSON object")
        fields = cast(dict[str, object], decoded)

        def text(name: str, *, max_length: int) -> str:
            value = fields.get(name)
            if not isinstance(value, str) or not 0 < len(value) <= max_length:
                raise MetadataValidationError(f"metadata field {name!r} is invalid")
            if any(char in value for char in "\r\n\0"):
                raise MetadataValidationError(f"metadata field {name!r} contains control data")
            return value

        instance_id = text("instance_id", max_length=128)
        protocol_version = text("protocol_version", max_length=16)
        parts = protocol_version.split(".")
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            raise MetadataValidationError("metadata protocol_version must be major.minor")
        schema_version = fields.get("schema_version")
        if type(schema_version) is not int or schema_version < 1:
            raise MetadataValidationError("metadata schema_version is invalid")
        endpoint_kind = fields.get("endpoint_kind")
        if endpoint_kind not in ("unix", "loopback"):
            raise MetadataValidationError("metadata endpoint_kind is invalid")
        endpoint = text("endpoint", max_length=512)
        pid = fields.get("pid")
        if type(pid) is not int or not 1 <= pid <= 2**31 - 1:
            raise MetadataValidationError("metadata pid is invalid")
        process_start_marker = text("process_start_marker", max_length=128)
        created_at = text("created_at", max_length=64)
        kind: EndpointKind = "unix" if endpoint_kind == "unix" else "loopback"
        return cls(
            instance_id=instance_id,
            protocol_version=protocol_version,
            schema_version=schema_version,
            endpoint_kind=kind,
            endpoint=endpoint,
            pid=pid,
            process_start_marker=process_start_marker,
            created_at=created_at,
        )


def _check_owner_only(path: Path, *, directory: bool) -> None:
    if sys.platform == "win32":
        return
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise DiscoveryError(f"cannot inspect protected path: {exc.strerror}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise MetadataPermissionError("protected path must not be a symbolic link")
    if directory and not stat.S_ISDIR(info.st_mode):
        raise DiscoveryError("state directory path is not a directory")
    if not directory and not stat.S_ISREG(info.st_mode):
        raise MetadataValidationError("metadata path is not a regular file")
    if info.st_uid != os.getuid():
        raise MetadataPermissionError("protected path is owned by another user")
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise MetadataPermissionError("protected path must be owner-only")


def ensure_state_dir(state_dir: Path) -> None:
    """Create the per-owner state directory with mode ``0o700`` and verify it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(state_dir, 0o700)
    _check_owner_only(state_dir, directory=True)


def write_metadata(state_dir: Path, metadata: InstanceMetadata) -> Path:
    """Atomically write discovery metadata with mode ``0o600``."""
    ensure_state_dir(state_dir)
    path = metadata_path(state_dir)
    data = (metadata.to_json() + "\n").encode("utf-8")
    if len(data) > _MAX_METADATA_BYTES:
        raise MetadataValidationError("discovery metadata exceeds maximum size")
    fd, temp_name = tempfile.mkstemp(prefix=".instance-", suffix=".tmp", dir=state_dir)
    try:
        if sys.platform != "win32":
            os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        if fd != -1:
            os.close(fd)
        Path(temp_name).unlink(missing_ok=True)
        raise
    if sys.platform != "win32":
        os.chmod(path, 0o600)
        _check_owner_only(path, directory=False)
    return path


def read_metadata(state_dir: Path) -> InstanceMetadata:
    """Read and verify protected discovery metadata."""
    _check_owner_only(state_dir, directory=True)
    path = metadata_path(state_dir)
    _check_owner_only(path, directory=False)
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_METADATA_BYTES + 1)
    except OSError as exc:
        raise DiscoveryError(f"cannot read discovery metadata: {exc.strerror}") from exc
    if len(raw) > _MAX_METADATA_BYTES:
        raise MetadataValidationError("discovery metadata exceeds maximum size")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MetadataValidationError("discovery metadata is not UTF-8") from exc
    return InstanceMetadata.from_json(text)


def remove_metadata(state_dir: Path) -> None:
    """Remove discovery metadata; a missing file is not an error."""
    metadata_path(state_dir).unlink(missing_ok=True)


class SecretStore(Protocol):
    """Protected storage boundary for the loopback session secret."""

    def get_secret(self, instance_id: str) -> str | None: ...

    def set_secret(self, instance_id: str, secret: str) -> None: ...

    def delete_secret(self, instance_id: str) -> None: ...


class KeyringSecretStore:
    """Default :class:`SecretStore` backed by the OS keyring credential manager."""

    def __init__(self, manager: CredentialManager | None = None) -> None:
        self._manager = manager or CredentialManager()

    @staticmethod
    def _reference(instance_id: str) -> str:
        if not instance_id or any(not (char.isalnum() or char in "-_") for char in instance_id):
            raise DiscoveryError("invalid instance identifier for secret storage")
        return f"keyring://yantra-runtime/{instance_id}"

    def get_secret(self, instance_id: str) -> str | None:
        try:
            return self._manager.resolve(self._reference(instance_id)).get_secret_value()
        except CredentialError:
            return None

    def set_secret(self, instance_id: str, secret: str) -> None:
        try:
            self._manager.store(self._reference(instance_id), SecretStr(secret))
        except CredentialError as exc:
            raise DiscoveryError("cannot store loopback session secret") from exc

    def delete_secret(self, instance_id: str) -> None:
        try:
            self._manager.delete(self._reference(instance_id))
        except CredentialError:
            pass


class InMemorySecretStore:
    """In-process :class:`SecretStore` useful for explicit test injection only."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    def get_secret(self, instance_id: str) -> str | None:
        return self._secrets.get(instance_id)

    def set_secret(self, instance_id: str, secret: str) -> None:
        self._secrets[instance_id] = secret

    def delete_secret(self, instance_id: str) -> None:
        self._secrets.pop(instance_id, None)
