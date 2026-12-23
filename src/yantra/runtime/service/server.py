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
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from pydantic import ValidationError

from yantra.core.errors import RecordNotFoundError, YantraError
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

if TYPE_CHECKING:
    import httpx

    from yantra.integrations.accounts import (
        AccountBinding,
        AccountRegistry,
        IdTokenVerifier,
        PendingAuthorization,
        ProviderOAuthConfig,
        TokenVault,
    )
    from yantra.remote.contracts import RelayBinding
    from yantra.remote.pairing import PairingService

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
    if sys.platform == "win32":
        return preferred, None
    if len(str(preferred).encode("utf-8")) <= _MAX_SOCKET_PATH_BYTES:
        return preferred, None
    digest = hashlib.sha256(f"{state_dir}:{instance_id}".encode()).hexdigest()[:16]
    short_dir = Path(tempfile.gettempdir()) / f"yantra-rt-{digest}"
    short_dir.mkdir(mode=0o700, exist_ok=True)
    info = os.lstat(short_dir)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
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
        account_registry: AccountRegistry | None = None,
        account_providers: Mapping[str, ProviderOAuthConfig] | None = None,
        account_vault: TokenVault | None = None,
        id_token_verifier: IdTokenVerifier | None = None,
        http_client: httpx.AsyncClient | None = None,
        pairing_service: PairingService | None = None,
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
        self._account_registry = account_registry
        self._account_providers: dict[str, ProviderOAuthConfig] = (
            dict(account_providers) if account_providers is not None else {}
        )
        self._account_vault = account_vault
        self._id_token_verifier = id_token_verifier
        self._http_client = http_client
        self._pairing_service = pairing_service
        self._pending_authorizations: dict[str, tuple[PendingAuthorization, str, str | None]] = {}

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
        if sys.platform == "win32":
            raise RuntimeServiceError("Unix sockets are unavailable on Windows")
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock_path), limit=MAX_FRAME_BYTES + 4
        )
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
            self._pending_authorizations.clear()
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
        if sys.platform == "win32" or sys.platform not in ("linux", "darwin"):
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
        if method == "accounts.list":
            return self._accounts_list(params)
        if method == "accounts.disconnect":
            return self._accounts_disconnect(params)
        if method == "accounts.begin_connect":
            return self._accounts_begin_connect(params)
        if method == "accounts.reauthorize":
            return self._accounts_reauthorize(params)
        if method == "accounts.complete_connect":
            return await self._accounts_complete_connect(params)
        if method == "remote.list":
            return self._remote_list(params)
        if method == "remote.revoke":
            return self._remote_revoke(params)
        if method == "remote.status":
            return self._remote_status(params)
        if method == "remote.begin_pair":
            return self._remote_begin_pair(params)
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

    # ------------------------------------------- optional accounts capability
    def _require_account_registry(self) -> AccountRegistry:
        registry = self._account_registry
        if registry is None:
            raise UnknownMethodError(
                "accounts capability is not configured for this runtime service"
            )
        return registry

    def _require_pairing_service(self) -> PairingService:
        pairing = self._pairing_service
        if pairing is None:
            raise UnknownMethodError("remote capability is not configured for this runtime service")
        return pairing

    def _provider_config(self, key: str) -> ProviderOAuthConfig:
        config = self._account_providers.get(key)
        if config is None:
            for candidate in self._account_providers.values():
                if candidate.provider == key:
                    config = candidate
                    break
        if config is None:
            raise RequestValidationError(
                f"account provider {key!r} is not configured for this runtime service"
            )
        return config

    def _begin_account_authorization(
        self,
        *,
        provider_label: str,
        config: ProviderOAuthConfig,
        requested_scopes: tuple[str, ...],
        account_id: str | None = None,
        redirect_uri: str | None = None,
    ) -> tuple[str, dict[str, object]]:
        from yantra.integrations.accounts import start_authorization

        self._prune_pending_authorizations()
        owner_id = str(self._principal.owner_id)
        try:
            if redirect_uri is None:
                pending = start_authorization(owner_id, config, requested_scopes)
            else:
                pending = start_authorization(
                    owner_id, config, requested_scopes, redirect_uri=redirect_uri
                )
        except RuntimeServiceError:
            raise
        except (ValueError, YantraError) as exc:
            detail = str(exc)[:512] or "account authorization could not start"
            raise RequestValidationError(detail) from exc
        attempt_id = uuid4().hex
        self._pending_authorizations[attempt_id] = (pending, provider_label, account_id)
        return attempt_id, {
            "attempt_id": attempt_id,
            "provider": provider_label,
            "authorization_url": pending.authorization_url,
            "expires_at": pending.expires_at.isoformat(),
        }

    def _prune_pending_authorizations(self) -> None:
        now = datetime.now(UTC)
        for attempt_id, (pending, _label, _account_id) in list(
            self._pending_authorizations.items()
        ):
            if pending.expires_at <= now:
                del self._pending_authorizations[attempt_id]

    @staticmethod
    def _account_summary(binding: AccountBinding) -> dict[str, object]:
        return {
            "account_id": binding.account_id,
            "provider": binding.provider,
            "display_email": binding.display_email,
            "alias": binding.alias,
            "status": binding.status.value,
            "granted_scopes": list(binding.granted_scopes),
            "local_tool_grants": list(binding.local_tool_grants),
            "last_verified_at": (
                binding.last_verified_at.isoformat()
                if binding.last_verified_at is not None
                else None
            ),
            "grant_version": binding.grant_version,
        }

    def _accounts_list(self, params: Mapping[str, object]) -> dict[str, object]:
        del params
        registry = self._require_account_registry()
        owner_id = str(self._principal.owner_id)
        try:
            bindings = registry.list_for_owner(owner_id)
        except YantraError as exc:
            raise RequestValidationError(str(exc)[:512]) from exc
        return {"accounts": [self._account_summary(binding) for binding in bindings]}

    def _accounts_disconnect(self, params: Mapping[str, object]) -> dict[str, object]:
        registry = self._require_account_registry()
        account_id = _require_str(params, "account_id", max_length=128)
        owner_id = str(self._principal.owner_id)
        try:
            result = registry.disconnect(owner_id, account_id)
        except YantraError as exc:
            raise RequestValidationError(str(exc)[:512]) from exc
        return {
            "account_id": account_id,
            "disconnected": True,
            "provider_revoked": result.revoked,
            "instructions": result.instructions,
        }

    def _accounts_begin_connect(self, params: Mapping[str, object]) -> dict[str, object]:
        self._require_account_registry()
        provider = _require_str(params, "provider", max_length=64)
        config = self._provider_config(provider)
        redirect_uri = self._optional_redirect_uri(params)
        _attempt_id, response = self._begin_account_authorization(
            provider_label=provider,
            config=config,
            requested_scopes=tuple(config.scopes),
            redirect_uri=redirect_uri,
        )
        return response

    def _accounts_reauthorize(self, params: Mapping[str, object]) -> dict[str, object]:
        registry = self._require_account_registry()
        account_id = _require_str(params, "account_id", max_length=128)
        owner_id = str(self._principal.owner_id)
        try:
            binding = registry.select(owner_id, account_id)
        except YantraError as exc:
            raise RequestValidationError(str(exc)[:512]) from exc
        config = self._provider_config(binding.provider)
        scopes = binding.granted_scopes or tuple(config.scopes)
        redirect_uri = self._optional_redirect_uri(params)
        _attempt_id, response = self._begin_account_authorization(
            provider_label=binding.provider,
            config=config,
            requested_scopes=scopes,
            account_id=account_id,
            redirect_uri=redirect_uri,
        )
        response["account_id"] = account_id
        return response

    @staticmethod
    def _optional_redirect_uri(params: Mapping[str, object]) -> str | None:
        if params.get("redirect_uri") is None:
            return None
        redirect_uri = _require_str(params, "redirect_uri", max_length=2048)
        parsed = urlsplit(redirect_uri)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise RequestValidationError("redirect_uri must be http://127.0.0.1:<port>/<path>")
        return redirect_uri

    def _require_authorization_completion(
        self,
    ) -> tuple[AccountRegistry, TokenVault, IdTokenVerifier, httpx.AsyncClient]:
        registry = self._require_account_registry()
        vault = self._account_vault
        verifier = self._id_token_verifier
        http_client = self._http_client
        if vault is None or verifier is None or http_client is None:
            raise UnknownMethodError(
                "accounts capability is not configured for this runtime service"
            )
        return registry, vault, verifier, http_client

    async def _accounts_complete_connect(self, params: Mapping[str, object]) -> dict[str, object]:
        from yantra.integrations.accounts import complete_authorization

        registry, vault, verifier, http_client = self._require_authorization_completion()
        attempt_id = _require_str(params, "attempt_id", max_length=128)
        callback_url = _require_str(params, "callback_url", max_length=2048)
        parsed = urlsplit(callback_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or not parsed.path
        ):
            raise RequestValidationError("callback_url must be a loopback http URL with a query")
        query = parse_qs(parsed.query, keep_blank_values=True)
        if any(len(values) != 1 for values in query.values()):
            raise RequestValidationError("callback_url contains duplicate parameters")
        callback_params = {key: values[0] for key, values in query.items()}
        redirect_base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        entry = self._pending_authorizations.pop(attempt_id, None)
        if entry is None:
            raise RequestValidationError("authorization attempt is unknown or already used")
        pending, provider_label, _account_id = entry
        now = datetime.now(UTC)
        if pending.expires_at <= now:
            raise RequestValidationError("authorization attempt has expired")
        config = self._provider_config(provider_label)
        try:
            binding = await complete_authorization(
                pending,
                callback_params,
                http=http_client,
                now=now,
                owner_id=str(self._principal.owner_id),
                registry=registry,
                vault=vault,
                provider_config=config,
                id_token_verifier=verifier,
                callback_redirect_uri=redirect_base,
            )
        except YantraError as exc:
            raise RequestValidationError(str(exc)[:512] or "account authorization failed") from exc
        return self._account_summary(binding)

    # --------------------------------------------- optional remote capability
    @staticmethod
    def _binding_summary(binding: RelayBinding) -> dict[str, object]:
        return {
            "binding_id": binding.binding_id,
            "channel": binding.channel.value,
            "state": binding.state.value,
            "user_id": binding.user_id,
            "allowed_chat_id": binding.allowed_chat_id,
            "granted_remote_scopes": sorted(scope.value for scope in binding.granted_remote_scopes),
            "created_at": binding.created_at.isoformat(),
            "revoked_at": (
                binding.revoked_at.isoformat() if binding.revoked_at is not None else None
            ),
        }

    def _remote_list(self, params: Mapping[str, object]) -> dict[str, object]:
        del params
        pairing = self._require_pairing_service()
        return {"bindings": [self._binding_summary(binding) for binding in pairing.bindings]}

    def _remote_revoke(self, params: Mapping[str, object]) -> dict[str, object]:
        from yantra.remote.contracts import BindingState
        from yantra.remote.pairing import PairingError

        pairing = self._require_pairing_service()
        binding_id = _require_str(params, "binding_id", max_length=128)
        try:
            binding = pairing.revoke(binding_id)
        except PairingError as exc:
            raise RequestValidationError(str(exc)[:512]) from exc
        return {
            "binding_id": binding.binding_id,
            "state": binding.state.value,
            "revoked": binding.state is BindingState.REVOKED,
        }

    def _remote_status(self, params: Mapping[str, object]) -> dict[str, object]:
        pairing = self._require_pairing_service()
        raw_binding_id = params.get("binding_id")
        if raw_binding_id is None:
            entries = [
                {
                    "binding_id": binding.binding_id,
                    "channel": binding.channel.value,
                    "state": binding.state.value,
                    "online": False,
                }
                for binding in pairing.bindings
            ]
            return {"bindings": entries, "online": False}
        binding_id = _require_str(params, "binding_id", max_length=128)
        binding = pairing.get_binding(binding_id)
        if binding is None:
            return {
                "binding_id": binding_id,
                "known": False,
                "state": "unknown",
                "online": False,
            }
        return {
            "binding_id": binding.binding_id,
            "known": True,
            "channel": binding.channel.value,
            "state": binding.state.value,
            "online": False,
        }

    def _remote_begin_pair(self, params: Mapping[str, object]) -> dict[str, object]:
        from yantra.remote.contracts import RemoteChannel
        from yantra.remote.pairing import PairingError

        pairing = self._require_pairing_service()
        channel_text = _require_str(params, "channel", max_length=32)
        if channel_text not in ("telegram", "discord"):
            raise RequestValidationError("channel must be 'telegram' or 'discord'")
        try:
            challenge = pairing.create_challenge(RemoteChannel(channel_text))
        except (PairingError, ValueError) as exc:
            raise RequestValidationError(str(exc)[:512]) from exc
        return {
            "challenge_id": challenge.challenge_id,
            "channel": challenge.channel.value,
            "code": challenge.code,
            "expires_at": challenge.expires_at.isoformat(),
        }


def _process_marker() -> str:
    from yantra.runtime.service.discovery import current_process_marker

    return current_process_marker()


__all__ = [
    "EndpointKind",
    "RuntimeService",
]
