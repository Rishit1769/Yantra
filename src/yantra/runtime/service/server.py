"""Owner-scoped local runtime service with authenticated IPC.

The service exposes the verified :class:`~yantra.sdk.runtime.YantraRuntime`
facade to CLI/TUI/desktop clients over either an owner-only Unix domain socket
(POSIX) or authenticated loopback IPC with HMAC challenge response (Windows or
forced test mode). It requires the caller to already hold the
:class:`~yantra.runtime.service.lock.InstanceLock`; startup publishes
protected discovery metadata and shutdown removes it, closes the runtime and
releases the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import os
import secrets
import stat
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Literal, cast
from uuid import UUID, uuid4

from pydantic import ValidationError

from yantra.core.errors import RecordNotFoundError
from yantra.core.identity import Principal
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.discovery import (
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    InstanceMetadata,
    KeyringSecretStore,
    SecretStore,
    default_state_dir,
    ensure_state_dir,
    remove_metadata,
    write_metadata,
)
from yantra.runtime.service.ipc import (
    MAX_FRAME_BYTES,
    PROTOCOL_MAJOR,
    AuthenticationError,
    IpcProtocolError,
    ProtocolVersionError,
    RequestValidationError,
    RuntimeServiceError,
    ServiceAuthorizationError,
    ServiceConnectionError,
    ServiceUnavailableError,
    UnknownMethodError,
    parse_protocol_version,
    peer_uid,
    read_frame,
    validate_client_kind,
    verify_authentication_mac,
    write_frame,
)
from yantra.runtime.service.lock import InstanceLock
from yantra.sdk.runtime import (
    RunHandle,
    SdkAuthorizationError,
    SdkError,
    YantraRuntime,
)

MetadataWriter = Callable[[Path, InstanceMetadata], object]
EndpointKind = Literal["unix", "loopback"]

_MAX_SOCKET_PATH_BYTES = 100


def _socket_path(state_dir: Path, instance_id: str) -> tuple[Path, Path | None]:
    """Return an owner-only Unix socket path and any temporary directory we made.

    On POSIX, Unix socket paths are limited to roughly 104 bytes. When the
    state directory path is too long for a socket, a private ``0o700``
    directory in the system temporary directory is derived from the state
    directory identity.
    """
    preferred = state_dir / "service.sock"
    if sys.platform == "win32" or len(str(preferred).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES:
        return preferred, None
    digest = hashlib.sha256(f"{state_dir}:{instance_id}".encode()).hexdigest()[:16]
    short_dir = Path(tempfile.gettempdir()) / f"yantra-rt-{digest}"
    short_dir.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(short_dir)
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
    ):
        # A predictable temporary name could be pre-created by another local
        # user; refuse anything that is not our own real directory.
        raise RuntimeServiceError("socket fallback directory is not owned by this user")
    os.chmod(short_dir, 0o700)
    return short_dir / "s.sock", short_dir


def _unlink_socket(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise RuntimeServiceError("refusing to remove a symbolic link at the socket path")
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeServiceError("refusing to remove a non-socket at the socket path")
    path.unlink(missing_ok=True)


def _error_frame(exc: RuntimeServiceError) -> dict[str, object]:
    return {"type": "error", "code": exc.code, "message": exc.message}


def _response_error_frame(request_id: object, exc: RuntimeServiceError) -> dict[str, object]:
    return {
        "type": "response",
        "id": request_id,
        "ok": False,
        "error": {"code": exc.code, "message": exc.message},
    }


def _require_uuid(params: Mapping[str, object], key: str) -> UUID:
    value = params.get(key)
    if not isinstance(value, str):
        raise RequestValidationError(f"{key} must be a UUID string")
    try:
        return UUID(value)
    except ValueError as exc:
        raise RequestValidationError(f"{key} must be a UUID string") from exc


def _require_int(
    params: Mapping[str, object],
    key: str,
    *,
    minimum: int,
    maximum: int,
    default: int | None = None,
) -> int:
    if key not in params or params[key] is None:
        if default is not None:
            return default
        raise RequestValidationError(f"{key} is required")
    value = params.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise RequestValidationError(f"{key} must be an integer between {minimum} and {maximum}")
    return value


def _require_str(params: Mapping[str, object], key: str, *, max_length: int = 512) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not 0 < len(value) <= max_length:
        raise RequestValidationError(f"{key} must be a bounded non-empty string")
    if any(char in value for char in "\r\n\0"):
        raise RequestValidationError(f"{key} contains control data")
    return value


class RuntimeService:
    """Local persistent runtime service boundary.

    The caller owns the :class:`InstanceLock` lifecycle up to starting the
    service; shutdown releases it after removing metadata and the socket.
    The service can run fully headless without any UI.
    """

    def __init__(
        self,
        runtime: YantraRuntime,
        principal: Principal,
        lock: InstanceLock,
        metadata_writer: MetadataWriter | None = None,
        state_dir: Path | None = None,
        *,
        endpoint_kind: EndpointKind | None = None,
        secret_store: SecretStore | None = None,
        instance_id: str | None = None,
        handshake_timeout_seconds: float = 10.0,
        shutdown_timeout_seconds: float = 5.0,
    ) -> None:
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise RuntimeServiceError("runtime service requires a trusted principal")
        self._runtime = runtime
        self._principal = principal
        self._lock = lock
        self._metadata_writer: MetadataWriter = metadata_writer or write_metadata
        self._state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self._requested_endpoint_kind: EndpointKind | None = endpoint_kind
        self._secret_store: SecretStore | None = secret_store
        self._instance_id = instance_id or uuid4().hex
        self._handshake_timeout_seconds = handshake_timeout_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._endpoint_kind: EndpointKind | None = None
        self._endpoint: str | None = None
        self._socket_path: Path | None = None
        self._temp_socket_dir: Path | None = None
        self._session_secret: str | None = None
        self._server: asyncio.AbstractServer | None = None
        self._metadata: InstanceMetadata | None = None
        self._admission_open = False
        self._started = False
        self._closed = False
        self._owned_sessions: dict[UUID, tuple[UUID, UUID]] = {}
        self._runs: dict[UUID, RunHandle] = {}
        self._writers: set[asyncio.StreamWriter] = set()
        self._connection_tasks: set[asyncio.Task[object]] = set()

    @property
    def instance_id(self) -> str:
        """Return this service instance identifier."""
        return self._instance_id

    @property
    def metadata(self) -> InstanceMetadata | None:
        """Return the published metadata after startup, otherwise ``None``."""
        return self._metadata

    @property
    def admission_open(self) -> bool:
        """Return whether new requests are currently admitted."""
        return self._admission_open

    def stop_admission(self) -> None:
        """Stop admitting new session/run work while existing I/O drains."""
        self._admission_open = False

    async def start(self) -> None:
        """Start the listener and publish protected discovery metadata."""
        if self._started and not self._closed:
            raise RuntimeServiceError("runtime service is already started")
        if self._closed:
            raise RuntimeServiceError("runtime service is closed")
        if not self._lock.held:
            raise RuntimeServiceError(
                "the owner instance lock must be acquired before starting the service"
            )
        requested = self._requested_endpoint_kind
        if requested is not None:
            kind: EndpointKind = requested
        elif sys.platform == "win32":
            kind = "loopback"
        else:
            kind = "unix"
        self._endpoint_kind = kind
        try:
            if kind == "unix":
                await self._start_unix()
            else:
                await self._start_loopback()
            metadata = InstanceMetadata(
                instance_id=self._instance_id,
                protocol_version=PROTOCOL_VERSION,
                schema_version=SCHEMA_VERSION,
                endpoint_kind=kind,
                endpoint=cast(str, self._endpoint),
                pid=os.getpid(),
                process_start_marker=_process_marker(),
                created_at=datetime.now(UTC).isoformat(),
            )
            outcome = self._metadata_writer(self._state_dir, metadata)
            if inspect.isawaitable(outcome):
                await cast(Awaitable[object], outcome)
            self._metadata = metadata
            self._admission_open = True
            self._started = True
        except BaseException:
            await self._cleanup_runtime_and_files()
            raise

    async def _start_unix(self) -> None:
        ensure_state_dir(self._state_dir)
        sock_path, temp_dir = _socket_path(self._state_dir, self._instance_id)
        self._temp_socket_dir = temp_dir
        if temp_dir is not None:
            ensure_state_dir(temp_dir)
        with contextlib.suppress(FileNotFoundError):
            _unlink_socket(sock_path)
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock_path), limit=MAX_FRAME_BYTES + 4
        )
        if sys.platform != "win32":
            os.chmod(sock_path, 0o600)
        self._socket_path = sock_path
        self._endpoint = str(sock_path)

    async def _start_loopback(self) -> None:
        secret = secrets.token_hex(32)
        store = self._secret_store
        if store is None:
            store = KeyringSecretStore()
        store.set_secret(self._instance_id, secret)
        self._secret_store = store
        self._session_secret = secret
        self._server = await asyncio.start_server(
            self._handle_client, host="127.0.0.1", port=0, limit=MAX_FRAME_BYTES + 4
        )
        sockets = self._server.sockets
        if not sockets:
            raise RuntimeServiceError("loopback listener did not expose a socket")
        sockname = cast(object, sockets[0].getsockname())
        if not isinstance(sockname, tuple):
            raise RuntimeServiceError("loopback listener has an unexpected address")
        addresses = cast(tuple[object, ...], sockname)
        if len(addresses) < 2:
            raise RuntimeServiceError("loopback listener has an unexpected address")
        port_value = addresses[1]
        if type(port_value) is not int:
            raise RuntimeServiceError("loopback listener has an unexpected port")
        self._endpoint = f"127.0.0.1:{port_value}"

    async def _cleanup_runtime_and_files(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
        for writer in list(self._writers):
            with contextlib.suppress(Exception):
                writer.close()
        tasks = [task for task in list(self._connection_tasks) if not task.done()]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=1.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        self._writers.clear()
        self._connection_tasks.clear()
        if server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)
        try:
            await asyncio.wait_for(self._runtime.aclose(), timeout=self._shutdown_timeout_seconds)
        except Exception:
            pass
        finally:
            if self._socket_path is not None:
                with contextlib.suppress(Exception):
                    _unlink_socket(self._socket_path)
            if self._temp_socket_dir is not None:
                with contextlib.suppress(Exception):
                    self._temp_socket_dir.rmdir()
            with contextlib.suppress(Exception):
                remove_metadata(self._state_dir)
            if self._endpoint_kind == "loopback" and self._secret_store is not None:
                with contextlib.suppress(Exception):
                    self._secret_store.delete_secret(self._instance_id)
            self._session_secret = None
            self._lock.release()

    async def aclose(self) -> None:
        """Stop admission, drain, close the runtime and release ownership."""
        if self._closed:
            return
        self._closed = True
        self._started = False
        self._admission_open = False
        await self._cleanup_runtime_and_files()

    async def close(self) -> None:
        """Alias for :meth:`aclose`."""
        await self.aclose()

    async def stop(self) -> None:
        """Alias for :meth:`aclose`."""
        await self.aclose()

    async def __aenter__(self) -> RuntimeService:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._connection_tasks.add(current)
        self._writers.add(writer)
        try:
            try:
                async with asyncio.timeout(self._handshake_timeout_seconds):
                    await self._handshake(reader, writer)
            except RuntimeServiceError as exc:
                with contextlib.suppress(Exception):
                    await write_frame(writer, _error_frame(exc))
                return
            except (TimeoutError, OSError):
                return
            await self._serve_requests(reader, writer)
        finally:
            self._writers.discard(writer)
            if current is not None:
                self._connection_tasks.discard(current)
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _handshake(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._endpoint_kind == "unix":
            self._verify_unix_peer(writer)
        hello = await read_frame(reader)
        if hello.get("type") != "hello":
            raise RequestValidationError("first frame must be a hello")
        protocol = hello.get("protocol")
        major, _minor = parse_protocol_version(protocol)
        validate_client_kind(hello.get("client_kind"))
        if major != PROTOCOL_MAJOR:
            raise ProtocolVersionError(
                f"unsupported protocol major {major}; service supports {PROTOCOL_VERSION}"
            )
        if self._endpoint_kind == "loopback":
            secret = self._session_secret
            if secret is None:
                raise AuthenticationError("service has no loopback session secret")
            challenge = secrets.token_hex(32)
            await write_frame(
                writer,
                {
                    "type": "auth_challenge",
                    "challenge": challenge,
                    "protocol": PROTOCOL_VERSION,
                },
            )
            response = await read_frame(reader)
            if response.get("type") != "auth_response":
                raise AuthenticationError("expected an auth_response frame")
            if not verify_authentication_mac(secret, challenge, response.get("mac")):
                raise AuthenticationError("loopback authentication failed")
        await write_frame(
            writer,
            {
                "type": "hello_ok",
                "protocol": PROTOCOL_VERSION,
                "schema_version": SCHEMA_VERSION,
                "instance_id": self._instance_id,
                "auth": "unix_peer" if self._endpoint_kind == "unix" else "hmac",
            },
        )

    def _verify_unix_peer(self, writer: asyncio.StreamWriter) -> None:
        if sys.platform not in ("linux", "darwin"):
            return
        sock = writer.get_extra_info("socket")
        uid = peer_uid(sock)
        if uid is None:
            raise AuthenticationError("could not verify Unix peer credentials")
        if uid != os.getuid():
            raise AuthenticationError("Unix peer credentials do not match the owner")

    async def _serve_requests(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        while True:
            try:
                frame = await read_frame(reader)
            except ServiceConnectionError:
                return
            except IpcProtocolError as exc:
                with contextlib.suppress(Exception):
                    await write_frame(writer, _error_frame(exc))
                return
            request_id = frame.get("id")
            try:
                if frame.get("type") != "request":
                    raise RequestValidationError("expected a request frame")
                method = frame.get("method")
                if not isinstance(method, str) or not method:
                    raise RequestValidationError("request method must be a non-empty string")
                params = frame.get("params", {})
                if not isinstance(params, dict):
                    raise RequestValidationError("request params must be a JSON object")
                result = await self._dispatch(method, cast(dict[str, object], params))
                await write_frame(
                    writer,
                    {"type": "response", "id": request_id, "ok": True, "result": result},
                )
            except RuntimeServiceError as exc:
                with contextlib.suppress(Exception):
                    await write_frame(writer, _response_error_frame(request_id, exc))
            except asyncio.CancelledError:
                raise
            except Exception:
                with contextlib.suppress(Exception):
                    await write_frame(
                        writer,
                        _response_error_frame(
                            request_id,
                            RuntimeServiceError("internal service error"),
                        ),
                    )

    async def _dispatch(self, method: str, params: Mapping[str, object]) -> dict[str, object]:
        if not self._admission_open and method != "health":
            raise ServiceUnavailableError("runtime service is not admitting work")
        self._authorize_service()
        if method == "health":
            return self._health()
        if method == "sessions.create":
            return await self._sessions_create(params)
        if method == "runs.start":
            return await self._runs_start(params)
        if method == "runs.status":
            return await self._runs_status(params)
        if method == "runs.cancel":
            return await self._runs_cancel(params)
        if method == "runs.events":
            return await self._runs_events(params)
        if method == "approvals.resolve":
            return await self._approvals_resolve(params)
        raise UnknownMethodError(f"unknown method {method!r}")

    def _authorize_service(self) -> None:
        runtime_principal = self._runtime.principal
        expected = (runtime_principal.owner_id, runtime_principal.tenant_id)
        observed = (self._principal.owner_id, self._principal.tenant_id)
        if observed != expected:
            raise ServiceAuthorizationError("service principal is not authorized for runtime")

    async def _authorize_session(self, session_id: UUID) -> None:
        runtime_principal = self._runtime.principal
        expected = (runtime_principal.owner_id, runtime_principal.tenant_id)
        recorded = self._owned_sessions.get(session_id)
        if recorded is not None and recorded != expected:
            raise ServiceAuthorizationError("session belongs to another principal")
        try:
            await self._runtime.attach(uuid4(), session_id, 0, principal=self._principal)
        except (SdkAuthorizationError, RecordNotFoundError) as exc:
            raise ServiceAuthorizationError("session is not available for this principal") from exc
        except SdkError as exc:
            raise RequestValidationError(exc.message) from exc

    def _health(self) -> dict[str, object]:
        return {
            "status": "ok",
            "instance_id": self._instance_id,
            "protocol_version": PROTOCOL_VERSION,
            "schema_version": SCHEMA_VERSION,
            "endpoint_kind": self._endpoint_kind,
            "pid": os.getpid(),
            "admission_open": self._admission_open,
            "principal": {
                "owner_id": str(self._principal.owner_id),
                "tenant_id": str(self._principal.tenant_id),
            },
        }

    async def _sessions_create(self, params: Mapping[str, object]) -> dict[str, object]:
        del params
        try:
            session = await self._runtime.sessions.create(principal=self._principal)
        except SdkAuthorizationError as exc:
            raise ServiceAuthorizationError(exc.message) from exc
        except SdkError as exc:
            raise RequestValidationError(exc.message) from exc
        self._owned_sessions[session.session_id] = (
            self._principal.owner_id,
            self._principal.tenant_id,
        )
        return {
            "session_id": str(session.session_id),
            "created_at": session.created_at.isoformat(),
        }

    async def _runs_start(self, params: Mapping[str, object]) -> dict[str, object]:
        session_id = _require_uuid(params, "session_id")
        payload = params.get("config")
        if not isinstance(payload, dict):
            raise RequestValidationError("config must be an object")
        try:
            config = AgentRunConfig.model_validate(payload)
        except (ValidationError, ValueError) as exc:
            raise RequestValidationError("run config is invalid") from exc
        if config.session_id != session_id:
            raise RequestValidationError("run config session_id must match session_id")
        try:
            handle = await self._runtime.start(
                agent=config, principal=self._principal, session=session_id
            )
        except SdkAuthorizationError as exc:
            raise ServiceAuthorizationError(exc.message) from exc
        except SdkError as exc:
            raise RequestValidationError(exc.message) from exc
        self._runs[handle.run_id] = handle
        return {
            "run_id": str(handle.run_id),
            "session_id": str(handle.session_id),
            "cursor": handle.cursor,
        }

    async def _runs_status(self, params: Mapping[str, object]) -> dict[str, object]:
        session_id = _require_uuid(params, "session_id")
        run_id = _require_uuid(params, "run_id")
        await self._authorize_session(session_id)
        handle = self._runs.get(run_id)
        response: dict[str, object] = {
            "run_id": str(run_id),
            "session_id": str(session_id),
            "known": handle is not None,
            "done": False,
            "state": "unknown",
            "cursor": 0,
        }
        if handle is None:
            return response
        response["cursor"] = handle.cursor
        if not handle.done:
            response["state"] = "running"
            return response
        response["done"] = True
        try:
            result = await handle.result()
        except asyncio.CancelledError:
            raise
        except Exception:
            response["state"] = "outcome_unknown"
            return response
        response["state"] = str(result.state.value)
        response["termination_reason"] = str(result.termination_reason.value)
        return response

    async def _runs_cancel(self, params: Mapping[str, object]) -> dict[str, object]:
        session_id = _require_uuid(params, "session_id")
        run_id = _require_uuid(params, "run_id")
        await self._authorize_session(session_id)
        handle = self._runs.get(run_id)
        if handle is None:
            raise RequestValidationError("run is not active in this service")
        if handle.session_id != session_id:
            raise ServiceAuthorizationError("run does not belong to this session")
        handle.cancel()
        return {"run_id": str(run_id), "cancelled": True}

    async def _runs_events(self, params: Mapping[str, object]) -> dict[str, object]:
        session_id = _require_uuid(params, "session_id")
        run_id = _require_uuid(params, "run_id")
        after_sequence = _require_int(
            params, "after_sequence", minimum=0, maximum=2**63 - 1, default=0
        )
        limit = _require_int(params, "limit", minimum=1, maximum=256, default=256)
        await self._authorize_session(session_id)
        try:
            events = await self._runtime.read_events(
                run_id,
                session_id,
                from_cursor=after_sequence,
                limit=limit,
                principal=self._principal,
            )
        except SdkAuthorizationError as exc:
            raise ServiceAuthorizationError(exc.message) from exc
        except SdkError as exc:
            raise RequestValidationError(exc.message) from exc
        cursor = after_sequence
        if events:
            last = events[-1].get("sequence")
            if type(last) is int:
                cursor = last
        return {
            "events": list(events),
            "cursor": cursor,
            "has_more": len(events) == limit,
        }

    async def _approvals_resolve(self, params: Mapping[str, object]) -> dict[str, object]:
        approval_id = _require_uuid(params, "approval_id")
        expected_digest = _require_str(params, "expected_digest", max_length=128)
        if len(expected_digest) != 64 or any(
            char not in "0123456789abcdef" for char in expected_digest
        ):
            raise RequestValidationError("expected_digest must be a lowercase sha256 hex digest")
        decision = params.get("decision")
        if decision not in ("approve", "deny"):
            raise RequestValidationError("decision must be 'approve' or 'deny'")
        try:
            resolved = await self._runtime.resolve_approval(
                approval_id,
                principal=self._principal,
                expected_digest=expected_digest,
                decision=decision,
            )
        except SdkAuthorizationError as exc:
            raise ServiceAuthorizationError(exc.message) from exc
        except SdkError as exc:
            raise RequestValidationError(exc.message) from exc
        return {"decision": resolved.model_dump(mode="json")}


def _process_marker() -> str:
    from yantra.runtime.service.discovery import current_process_marker

    return current_process_marker()


__all__ = [
    "EndpointKind",
    "RuntimeService",
]
