"""Owner-scoped local runtime service boundary.

A single local runtime instance is protected by an OS file lock, discovered
through protected endpoint metadata, and reached over an authenticated local
IPC transport with a versioned handshake and per-method authorization. The
approach follows ``dream_build.md`` §23.2 and §23.6.
"""

from yantra.runtime.service.client import RuntimeServiceClient
from yantra.runtime.service.discovery import (
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    DiscoveryError,
    InMemorySecretStore,
    InstanceMetadata,
    KeyringSecretStore,
    MetadataPermissionError,
    MetadataValidationError,
    SecretStore,
    current_process_marker,
    default_state_dir,
    metadata_path,
    read_metadata,
    remove_metadata,
    write_metadata,
)
from yantra.runtime.service.ipc import (
    PROTOCOL_MAJOR,
    PROTOCOL_MINOR,
    AuthenticationError,
    IpcProtocolError,
    ProtocolVersionError,
    RequestValidationError,
    RuntimeServiceError,
    ServiceAuthorizationError,
    ServiceConnectionError,
    ServiceUnavailableError,
    UnknownMethodError,
)
from yantra.runtime.service.lock import (
    InstanceAlreadyRunningError,
    InstanceLock,
    InstanceLockError,
)
from yantra.runtime.service.server import RuntimeService

__all__ = [
    "PROTOCOL_MAJOR",
    "PROTOCOL_MINOR",
    "PROTOCOL_VERSION",
    "SCHEMA_VERSION",
    "AuthenticationError",
    "DiscoveryError",
    "InMemorySecretStore",
    "InstanceAlreadyRunningError",
    "InstanceLock",
    "InstanceLockError",
    "InstanceMetadata",
    "IpcProtocolError",
    "KeyringSecretStore",
    "MetadataPermissionError",
    "MetadataValidationError",
    "ProtocolVersionError",
    "RequestValidationError",
    "RuntimeService",
    "RuntimeServiceClient",
    "RuntimeServiceError",
    "SecretStore",
    "ServiceAuthorizationError",
    "ServiceConnectionError",
    "ServiceUnavailableError",
    "UnknownMethodError",
    "current_process_marker",
    "default_state_dir",
    "metadata_path",
    "read_metadata",
    "remove_metadata",
    "write_metadata",
]
