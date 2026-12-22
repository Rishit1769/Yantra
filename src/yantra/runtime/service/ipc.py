"""Length-prefixed JSON framing, protocol errors and peer checks for local IPC.

Every frame is a 4-byte big-endian length followed by a UTF-8 JSON object, with
a hard 1 MiB maximum. The handshake carries a protocol version
(``major.minor``); a different major is refused before any request is served.
Loopback transports additionally require an HMAC-SHA256 challenge response
using the protected per-instance session secret.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import socket
import struct
import sys
from collections.abc import Callable, Mapping
from typing import cast

from yantra.core.errors import YantraError

PROTOCOL_MAJOR = 1
PROTOCOL_MINOR = 0
PROTOCOL_VERSION = f"{PROTOCOL_MAJOR}.{PROTOCOL_MINOR}"
MAX_FRAME_BYTES = 1024 * 1024

_PROTOCOL_PATTERN = re.compile(r"^(\d{1,4})\.(\d{1,4})$")
_CLIENT_KIND_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


class RuntimeServiceError(YantraError):
    """Base sanitized failure for the local runtime service protocol."""

    code = "runtime_service_error"


class ProtocolVersionError(RuntimeServiceError):
    """The client and service do not share a supported protocol major/schema."""

    code = "protocol_major_mismatch"


class AuthenticationError(RuntimeServiceError):
    """The local peer or loopback client could not be authenticated."""

    code = "authentication_failed"


class ServiceAuthorizationError(RuntimeServiceError):
    """The service principal is not authorized for the runtime or session."""

    code = "authorization_failed"


class UnknownMethodError(RuntimeServiceError):
    """The request named a method this service does not implement."""

    code = "unknown_method"


class ServiceUnavailableError(RuntimeServiceError):
    """The service is shutting down and refuses new admission."""

    code = "service_unavailable"


class RequestValidationError(RuntimeServiceError):
    """A request frame or its parameters failed validation."""

    code = "invalid_request"


class ServiceConnectionError(RuntimeServiceError):
    """The IPC connection closed or could not be opened."""

    code = "connection_closed"


class IpcProtocolError(RuntimeServiceError):
    """The framing or message shape violated the IPC protocol."""

    code = "ipc_protocol_error"


_ERROR_TYPES: dict[str, type[RuntimeServiceError]] = {
    ProtocolVersionError.code: ProtocolVersionError,
    AuthenticationError.code: AuthenticationError,
    ServiceAuthorizationError.code: ServiceAuthorizationError,
    UnknownMethodError.code: UnknownMethodError,
    ServiceUnavailableError.code: ServiceUnavailableError,
    RequestValidationError.code: RequestValidationError,
    ServiceConnectionError.code: ServiceConnectionError,
    IpcProtocolError.code: IpcProtocolError,
}


def error_type_for_code(code: object) -> type[RuntimeServiceError]:
    """Return the typed error class for a wire error code."""
    if isinstance(code, str):
        return _ERROR_TYPES.get(code, RuntimeServiceError)
    return RuntimeServiceError


def validate_client_kind(value: object) -> str:
    """Validate the bounded client kind label in a handshake."""
    if not isinstance(value, str) or not _CLIENT_KIND_PATTERN.fullmatch(value):
        raise RequestValidationError("hello client_kind is invalid")
    return value


def parse_protocol_version(value: object) -> tuple[int, int]:
    """Parse ``major.minor`` into integer components."""
    if not isinstance(value, str):
        raise RequestValidationError("protocol version must be a string")
    match = _PROTOCOL_PATTERN.fullmatch(value)
    if match is None:
        raise RequestValidationError("protocol version must be major.minor")
    return int(match.group(1)), int(match.group(2))


async def write_frame(writer: asyncio.StreamWriter, payload: Mapping[str, object]) -> None:
    """Write one length-prefixed JSON object frame."""
    data = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(data) > MAX_FRAME_BYTES:
        raise IpcProtocolError("frame exceeds the maximum size")
    writer.write(struct.pack(">I", len(data)) + data)
    await writer.drain()


async def read_frame(reader: asyncio.StreamReader) -> dict[str, object]:
    """Read one length-prefixed JSON object frame."""
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError as exc:
        raise ServiceConnectionError("connection closed before frame header") from exc
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise IpcProtocolError("frame length is out of range")
    try:
        body = await reader.readexactly(length)
    except asyncio.IncompleteReadError as exc:
        raise ServiceConnectionError("connection closed mid-frame") from exc
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IpcProtocolError("frame body is not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise IpcProtocolError("frame body must be a JSON object")
    result: dict[str, object] = {}
    for key, value in cast(dict[object, object], decoded).items():
        if not isinstance(key, str):
            raise IpcProtocolError("frame keys must be strings")
        result[key] = value
    return result


def authentication_mac(secret: str, challenge: str) -> str:
    """Return the hex HMAC-SHA256 challenge response for a session secret."""
    return hmac.new(secret.encode("utf-8"), challenge.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_authentication_mac(secret: str, challenge: str, mac: object) -> bool:
    """Compare a supplied challenge response in constant time."""
    if not isinstance(mac, str):
        return False
    expected = authentication_mac(secret, challenge)
    return hmac.compare_digest(expected, mac)


def peer_uid(sock: object) -> int | None:
    """Best-effort OS peer user id for a connected Unix domain socket.

    Linux uses ``SO_PEERCRED``; macOS uses ``LOCAL_PEERCRED``. Returns ``None``
    when the platform or transport does not expose peer credentials, so callers
    can fall back to owner-only directory and socket permissions.
    """
    getsockopt = getattr(sock, "getsockopt", None)
    if getsockopt is None or not callable(getsockopt):
        return None
    call = cast(Callable[[int, int, int], bytes], getsockopt)
    if sys.platform == "linux":
        peercred = getattr(socket, "SO_PEERCRED", None)
        if peercred is None:
            return None
        try:
            payload = call(socket.SOL_SOCKET, peercred, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", payload)
        except (OSError, struct.error):
            return None
        return int(uid)
    if sys.platform == "darwin":
        local_peercred = getattr(socket, "LOCAL_PEERCRED", None)
        if local_peercred is None:
            return None
        try:
            payload = call(0, local_peercred, struct.calcsize("2i"))
            _version, uid = struct.unpack("2i", payload)
        except (OSError, struct.error):
            return None
        return int(uid)
    return None
