"""Authenticated local client for the owner-scoped YANTRA runtime service.

The client discovers the service through protected metadata, verifies the
protocol major/schema before issuing commands, authenticates (peer-checked
Unix socket or HMAC challenge response over loopback) and then calls typed
service methods. Event iteration polls pages by durable cursor and resumes
from that cursor after reconnecting; it never starts a duplicate run.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import sys
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

from yantra.core.states import RunState, is_terminal_state
from yantra.runtime.models import AgentRunConfig
from yantra.runtime.service.discovery import (
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    DiscoveryError,
    InstanceMetadata,
    KeyringSecretStore,
    SecretStore,
    read_metadata,
)
from yantra.runtime.service.ipc import (
    MAX_FRAME_BYTES,
    PROTOCOL_MAJOR,
    AuthenticationError,
    IpcProtocolError,
    ProtocolVersionError,
    RequestValidationError,
    RuntimeServiceError,
    ServiceConnectionError,
    authentication_mac,
    error_type_for_code,
    parse_protocol_version,
    read_frame,
    validate_client_kind,
    write_frame,
)

_TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})


def _uuid_text(value: UUID | str, name: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise RequestValidationError(f"{name} must be a UUID") from exc


def _plain_text(value: str, name: str, *, max_length: int = 128) -> str:
    if not value or len(value) > max_length:
        raise RequestValidationError(f"{name} must be a bounded non-empty string")
    return value


def _error_from_payload(payload: Mapping[str, object]) -> RuntimeServiceError:
    code = payload.get("code")
    message = payload.get("message")
    error = payload.get("error")
    if isinstance(error, dict):
        nested = cast(dict[str, object], error)
        code = nested.get("code")
        message = nested.get("message")
    error_cls = error_type_for_code(code)
    if not isinstance(message, str) or not message:
        message = "runtime service error"
    return error_cls(message)


def _check_compatible(
    metadata: InstanceMetadata,
    protocol_version: str,
    expected_schema_version: int,
) -> None:
    client_major, _client_minor = parse_protocol_version(protocol_version)
    if client_major != PROTOCOL_MAJOR:
        raise ProtocolVersionError(
            f"client protocol major {client_major} is not supported by this client"
        )
    metadata_major, _metadata_minor = parse_protocol_version(metadata.protocol_version)
    if metadata_major != client_major:
        raise ProtocolVersionError(
            f"service protocol major {metadata_major} does not match client major {client_major}"
        )
    if metadata.schema_version != expected_schema_version:
        raise ProtocolVersionError(
            f"service schema version {metadata.schema_version} is incompatible"
        )


def _event_is_terminal(event: Mapping[str, object]) -> bool:
    event_type = event.get("event_type")
    if isinstance(event_type, str) and event_type in _TERMINAL_EVENT_TYPES:
        return True
    state = event.get("state")
    if isinstance(state, str):
        try:
            return is_terminal_state(RunState(state))
        except ValueError:
            return False
    return False


class RuntimeServiceClient:
    """Authenticated client for one discovered local runtime service."""

    def __init__(
        self,
        *,
        state_dir: Path,
        metadata: InstanceMetadata,
        client_kind: str,
        protocol_version: str,
        secret_store: SecretStore | None,
    ) -> None:
        self._state_dir = state_dir
        self._metadata = metadata
        self._client_kind = client_kind
        self._protocol_version = protocol_version
        self._secret_store = secret_store
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def metadata(self) -> InstanceMetadata:
        """Return the discovered service metadata used by this client."""
        return self._metadata

    @property
    def instance_id(self) -> str:
        """Return the service instance identifier."""
        return self._metadata.instance_id

    @classmethod
    async def connect(
        cls,
        state_dir: str | Path,
        *,
        client_kind: str = "client",
        secret_store: SecretStore | None = None,
        protocol_version: str = PROTOCOL_VERSION,
        expected_schema_version: int = SCHEMA_VERSION,
        timeout: float = 10.0,
    ) -> RuntimeServiceClient:
        """Discover, verify, authenticate and return a connected client."""
        state_path = Path(state_dir)
        validate_client_kind(client_kind)
        parse_protocol_version(protocol_version)
        metadata = read_metadata(state_path)
        _check_compatible(metadata, protocol_version, expected_schema_version)
        client = cls(
            state_dir=state_path,
            metadata=metadata,
            client_kind=client_kind,
            protocol_version=protocol_version,
            secret_store=secret_store,
        )
        await client._open(timeout=timeout)
        return client

    async def _open_transport(
        self,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        metadata = self._metadata
        limit = MAX_FRAME_BYTES + 4
        if metadata.endpoint_kind == "unix":
            if sys.platform == "win32":
                raise IpcProtocolError("unix endpoints are unavailable on Windows")
            return await asyncio.open_unix_connection(metadata.endpoint, limit=limit)
        host, separator, port_text = metadata.endpoint.rpartition(":")
        if not separator or host != "127.0.0.1":
            raise IpcProtocolError("loopback endpoint must bind 127.0.0.1")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise IpcProtocolError("loopback endpoint port is invalid") from exc
        if not 1 <= port <= 65535:
            raise IpcProtocolError("loopback endpoint port is out of range")
        return await asyncio.open_connection("127.0.0.1", port, limit=limit)

    async def _open(self, *, timeout: float) -> None:
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(timeout):
                reader, writer = await self._open_transport()
                await self._handshake(reader, writer)
        except RuntimeServiceError:
            await self._discard_transport(writer)
            raise
        except TimeoutError as exc:
            await self._discard_transport(writer)
            raise ServiceConnectionError("timed out connecting to runtime service") from exc
        except OSError as exc:
            await self._discard_transport(writer)
            raise ServiceConnectionError(
                f"cannot connect to runtime service: {exc.strerror or exc}"
            ) from exc
        self._reader = reader
        self._writer = writer
        self._closed = False

    @staticmethod
    async def _discard_transport(writer: asyncio.StreamWriter | None) -> None:
        if writer is None:
            return
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()

    async def _handshake(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await write_frame(
            writer,
            {
                "type": "hello",
                "protocol": self._protocol_version,
                "client_kind": self._client_kind,
            },
        )
        frame = await read_frame(reader)
        if frame.get("type") == "error":
            raise _error_from_payload(frame)
        if self._metadata.endpoint_kind == "loopback":
            if frame.get("type") != "auth_challenge":
                raise IpcProtocolError("expected an auth_challenge frame")
            challenge = frame.get("challenge")
            if not isinstance(challenge, str) or not challenge:
                raise IpcProtocolError("auth_challenge is malformed")
            store = self._secret_store
            if store is None:
                store = KeyringSecretStore()
                self._secret_store = store
            secret = store.get_secret(self._metadata.instance_id)
            if secret is None:
                raise AuthenticationError("loopback session secret is unavailable")
            await write_frame(
                writer,
                {
                    "type": "auth_response",
                    "mac": authentication_mac(secret, challenge),
                },
            )
            frame = await read_frame(reader)
            if frame.get("type") == "error":
                raise _error_from_payload(frame)
        if frame.get("type") != "hello_ok":
            raise IpcProtocolError("expected a hello_ok frame")
        protocol = frame.get("protocol")
        major, _minor = parse_protocol_version(protocol)
        if major != PROTOCOL_MAJOR:
            raise ProtocolVersionError("service handshake protocol major is incompatible")
        schema_version = frame.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise ProtocolVersionError("service handshake schema version is incompatible")
        if frame.get("instance_id") != self._metadata.instance_id:
            raise IpcProtocolError("service instance identifier does not match metadata")

    async def _close_transport(self) -> None:
        writer = self._writer
        reader = self._reader
        self._writer = None
        self._reader = None
        del reader
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def aclose(self) -> None:
        """Close the client connection; safe to call repeatedly."""
        self._closed = True
        await self._close_transport()

    async def close(self) -> None:
        """Alias for :meth:`aclose`."""
        await self.aclose()

    async def __aenter__(self) -> RuntimeServiceClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        await self.aclose()

    async def _reconnect(self) -> None:
        if self._closed:
            raise ServiceConnectionError("runtime service client is closed")
        await self._close_transport()
        try:
            self._metadata = read_metadata(self._state_dir)
        except DiscoveryError as exc:
            raise ServiceConnectionError("runtime service metadata is unavailable") from exc
        _check_compatible(self._metadata, self._protocol_version, SCHEMA_VERSION)
        last_error: Exception | None = None
        for attempt in range(5):
            try:
                await self._open(timeout=2.0)
                return
            except ServiceConnectionError as exc:
                last_error = exc
                await asyncio.sleep(0.05 * (attempt + 1))
        raise ServiceConnectionError("could not reconnect to runtime service") from last_error

    async def call(
        self, method: str, params: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """Send one request frame and return the result object."""
        if self._closed:
            raise ServiceConnectionError("runtime service client is closed")
        reader = self._reader
        writer = self._writer
        if reader is None or writer is None:
            raise ServiceConnectionError("runtime service client is not connected")
        request_id = uuid4().hex
        async with self._lock:
            try:
                await write_frame(
                    writer,
                    {
                        "type": "request",
                        "id": request_id,
                        "method": method,
                        "params": dict(params or {}),
                    },
                )
            except OSError as exc:
                raise ServiceConnectionError("runtime service connection was lost") from exc
            while True:
                try:
                    frame = await read_frame(reader)
                except OSError as exc:
                    raise ServiceConnectionError("runtime service connection was lost") from exc
                frame_type = frame.get("type")
                if frame_type == "error":
                    raise _error_from_payload(frame)
                if frame_type != "response":
                    raise IpcProtocolError("unexpected frame type from runtime service")
                if frame.get("id") != request_id:
                    raise IpcProtocolError("response identifier does not match the request")
                if frame.get("ok") is True:
                    result = frame.get("result")
                    if not isinstance(result, dict):
                        raise IpcProtocolError("response result must be a JSON object")
                    return cast(dict[str, object], result)
                raise _error_from_payload(frame)

    async def create_session(self) -> UUID:
        """Create an owner-scoped session through the service."""
        result = await self.call("sessions.create", {})
        return UUID(str(result["session_id"]))

    async def sessions_create(self) -> UUID:
        """Alias for :meth:`create_session`."""
        return await self.create_session()

    async def start_run(
        self, session_id: UUID | str, config: AgentRunConfig | Mapping[str, object]
    ) -> UUID:
        """Start one run from a validated config or its JSON-compatible mapping."""
        if isinstance(config, AgentRunConfig):
            payload: dict[str, object] = cast(dict[str, object], config.model_dump(mode="json"))
        else:
            payload = dict(config)
        result = await self.call(
            "runs.start",
            {"session_id": _uuid_text(session_id, "session_id"), "config": payload},
        )
        return UUID(str(result["run_id"]))

    async def runs_start(
        self, session_id: UUID | str, config: AgentRunConfig | Mapping[str, object]
    ) -> UUID:
        """Alias for :meth:`start_run`."""
        return await self.start_run(session_id, config)

    async def run_status(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        """Return the service's current state snapshot for one run."""
        return await self.call(
            "runs.status",
            {
                "run_id": _uuid_text(run_id, "run_id"),
                "session_id": _uuid_text(session_id, "session_id"),
            },
        )

    async def runs_status(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        """Alias for :meth:`run_status`."""
        return await self.run_status(run_id, session_id)

    async def cancel_run(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        """Request cooperative cancellation of one run."""
        return await self.call(
            "runs.cancel",
            {
                "run_id": _uuid_text(run_id, "run_id"),
                "session_id": _uuid_text(session_id, "session_id"),
            },
        )

    async def runs_cancel(self, run_id: UUID | str, session_id: UUID | str) -> dict[str, object]:
        """Alias for :meth:`cancel_run`."""
        return await self.cancel_run(run_id, session_id)

    async def events_page(
        self,
        run_id: UUID | str,
        session_id: UUID | str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> dict[str, object]:
        """Read one redacted event page strictly after ``after_sequence``."""
        if type(after_sequence) is not int or after_sequence < 0:
            raise RequestValidationError("after_sequence must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise RequestValidationError("limit must be an integer between 1 and 256")
        return await self.call(
            "runs.events",
            {
                "run_id": _uuid_text(run_id, "run_id"),
                "session_id": _uuid_text(session_id, "session_id"),
                "after_sequence": after_sequence,
                "limit": limit,
            },
        )

    async def runs_events(
        self,
        run_id: UUID | str,
        session_id: UUID | str,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> dict[str, object]:
        """Alias for :meth:`events_page`."""
        return await self.events_page(
            run_id, session_id, after_sequence=after_sequence, limit=limit
        )

    async def resolve_approval(
        self,
        approval_id: UUID | str,
        *,
        expected_digest: str,
        decision: str,
    ) -> dict[str, object]:
        """Resolve one trusted pending approval by exact preview digest."""
        return await self.call(
            "approvals.resolve",
            {
                "approval_id": _uuid_text(approval_id, "approval_id"),
                "expected_digest": expected_digest,
                "decision": decision,
            },
        )

    async def approvals_resolve(
        self,
        approval_id: UUID | str,
        *,
        expected_digest: str,
        decision: str,
    ) -> dict[str, object]:
        """Alias for :meth:`resolve_approval`."""
        return await self.resolve_approval(
            approval_id, expected_digest=expected_digest, decision=decision
        )

    async def health(self) -> dict[str, object]:
        """Return a sanitized service health snapshot."""
        return await self.call("health", {})

    # ------------------------------------------- optional accounts capability
    async def accounts_list(self) -> dict[str, object]:
        """List owner-scoped account bindings from the service."""
        return await self.call("accounts.list", {})

    async def accounts_disconnect(self, account_id: str) -> dict[str, object]:
        """Disconnect one account through the service's binding registry."""
        return await self.call(
            "accounts.disconnect",
            {"account_id": _plain_text(account_id, "account_id")},
        )

    async def accounts_begin_connect(
        self, provider: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        """Start a provider authorization attempt and return its public URL."""
        params: dict[str, object] = {"provider": _plain_text(provider, "provider", max_length=64)}
        if redirect_uri is not None:
            params["redirect_uri"] = _plain_text(redirect_uri, "redirect_uri", max_length=2048)
        return await self.call("accounts.begin_connect", params)

    async def accounts_reauthorize(
        self, account_id: str, *, redirect_uri: str | None = None
    ) -> dict[str, object]:
        """Start a fresh authorization attempt for an existing binding."""
        params: dict[str, object] = {
            "account_id": _plain_text(account_id, "account_id"),
        }
        if redirect_uri is not None:
            params["redirect_uri"] = _plain_text(redirect_uri, "redirect_uri", max_length=2048)
        return await self.call("accounts.reauthorize", params)

    async def accounts_complete_connect(
        self, attempt_id: str, callback_url: str
    ) -> dict[str, object]:
        """Complete a pending authorization attempt with its loopback callback URL."""
        return await self.call(
            "accounts.complete_connect",
            {
                "attempt_id": _plain_text(attempt_id, "attempt_id"),
                "callback_url": _plain_text(callback_url, "callback_url", max_length=2048),
            },
        )

    # --------------------------------------------- optional remote capability
    async def remote_list(self) -> dict[str, object]:
        """List owner-scoped remote bindings from the service."""
        return await self.call("remote.list", {})

    async def remote_revoke(self, binding_id: str) -> dict[str, object]:
        """Revoke one remote binding through the service's pairing authority."""
        return await self.call(
            "remote.revoke",
            {"binding_id": _plain_text(binding_id, "binding_id")},
        )

    async def remote_status(self, binding_id: str | None = None) -> dict[str, object]:
        """Return redacted remote online state, optionally for one binding."""
        if binding_id is None:
            return await self.call("remote.status", {})
        return await self.call(
            "remote.status",
            {"binding_id": _plain_text(binding_id, "binding_id")},
        )

    async def remote_begin_pair(self, channel: str) -> dict[str, object]:
        """Create a short single-use pairing challenge for one channel."""
        return await self.call(
            "remote.begin_pair",
            {"channel": _plain_text(channel, "channel", max_length=32)},
        )

    async def events(
        self,
        run_id: UUID | str,
        session_id: UUID | str,
        from_cursor: int = 0,
        *,
        limit: int = 256,
        poll_interval_seconds: float = 0.05,
        reconnect: bool = True,
        max_idle_polls: int | None = None,
    ) -> AsyncIterator[dict[str, object]]:
        """Yield redacted events after a durable cursor until terminal.

        If the connection is lost the client reconnects from protected metadata
        and resumes strictly after the last yielded sequence. It never starts
        or restarts a run.
        """
        if type(from_cursor) is not int or from_cursor < 0:
            raise RequestValidationError("from_cursor must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise RequestValidationError("limit must be an integer between 1 and 256")
        if (
            type(poll_interval_seconds) not in (int, float)
            or not math.isfinite(poll_interval_seconds)
            or poll_interval_seconds <= 0
        ):
            raise RequestValidationError("poll_interval_seconds must be a positive duration")
        cursor = from_cursor
        idle_polls = 0
        while True:
            try:
                page = await self.events_page(
                    run_id, session_id, after_sequence=cursor, limit=limit
                )
            except ServiceConnectionError:
                if not reconnect:
                    raise
                await self._reconnect()
                continue
            raw_events = page.get("events")
            if not isinstance(raw_events, list):
                raise IpcProtocolError("events page is malformed")
            events = cast(list[object], raw_events)
            if not events:
                idle_polls += 1
                if max_idle_polls is not None and idle_polls >= max_idle_polls:
                    return
                try:
                    status = await self.run_status(run_id, session_id)
                except ServiceConnectionError:
                    if not reconnect:
                        raise
                    await self._reconnect()
                    continue
                if status.get("done") is True:
                    return
                await asyncio.sleep(float(poll_interval_seconds))
                continue
            idle_polls = 0
            for raw in events:
                if not isinstance(raw, dict):
                    raise IpcProtocolError("event entry must be a JSON object")
                event = cast(dict[str, object], raw)
                sequence = event.get("sequence")
                if type(sequence) is not int:
                    raise IpcProtocolError("event sequence must be an integer")
                if sequence <= cursor:
                    raise IpcProtocolError("event sequence did not advance past the cursor")
                cursor = sequence
                yield event
                if _event_is_terminal(event):
                    return
