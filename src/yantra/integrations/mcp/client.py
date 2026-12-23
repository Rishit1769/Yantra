"""MCP client adapter for two pinned protocol revisions over stdio and HTTP."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Protocol, cast
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from yantra.integrations.mcp.adapter import (
    AdapterState,
    AdapterStatus,
    AuthorizedExternalCall,
    CancellationReceipt,
    ExternalToolDescriptor,
    ExternalToolResult,
    ExternalToolStatus,
    ServerIdentity,
    ToolDefinitionPage,
)
from yantra.integrations.mcp.errors import (
    ExternalProtocolError,
    ExternalTransportError,
    InvalidServerIdentityError,
    InvalidToolDescriptorError,
    JsonRpcRemoteError,
    McpAdapterError,
    McpProtocolVersionError,
    McpRoundTripLimitError,
    McpServerRequestLimitError,
    McpSessionClosedError,
)
from yantra.integrations.mcp.jsonrpc import (
    JsonObject,
    make_error,
    make_notification,
    make_request,
    make_result,
)
from yantra.integrations.mcp.transport_http import HttpResponse, HttpTransport
from yantra.integrations.mcp.transport_stdio import StdioTransport

__all__ = [
    "LEGACY_PROTOCOL_VERSION",
    "MODERN_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "DefaultDenyServerRequestPolicy",
    "ElicitationDecision",
    "ElicitationRequest",
    "McpClientAdapter",
    "McpClientConfig",
    "SamplingHost",
    "SamplingRequest",
    "ServerRequest",
    "ServerRequestDecision",
    "ServerRequestPolicy",
    "TrustedElicitation",
]

LEGACY_PROTOCOL_VERSION = "2025-11-25"
MODERN_PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = (LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION)

_SLUG_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_METHOD_PATTERN = r"^[A-Za-z0-9_./-]{1,128}$"
_TOKEN_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_MAX_TRACKED_EXECUTIONS = 64
_MAX_SESSION_ID_LENGTH = 256
_DEFAULT_JSON_ERROR = -32603
_DEFAULT_DENY_ERROR = -32601


class McpClientConfig(BaseModel):
    """Operator-pinned protocol revision and bounded session budgets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    namespace: str = Field(pattern=_SLUG_PATTERN)
    server_id: str = Field(pattern=_SLUG_PATTERN)
    client_name: str = Field(default="yantra", min_length=1, max_length=64)
    client_version: str = Field(default="1.0.0", min_length=1, max_length=32)
    allowed_versions: tuple[str, ...] = SUPPORTED_PROTOCOL_VERSIONS
    protocol_version: str = MODERN_PROTOCOL_VERSION
    max_server_requests_per_session: int = Field(default=32, ge=0, le=32)
    max_round_trips_per_request: int = Field(default=8, ge=1, le=8)
    request_timeout_seconds: float = Field(default=30.0, gt=0, le=300, allow_inf_nan=False)
    handshake_timeout_seconds: float = Field(default=10.0, gt=0, le=60, allow_inf_nan=False)
    sampling_max_calls_per_session: int = Field(default=4, ge=0, le=32)
    sampling_max_output_tokens: int = Field(default=512, ge=1, le=4096)

    @field_validator("allowed_versions")
    @classmethod
    def versions_are_supported(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one protocol version must be allowed")
        if len(set(value)) != len(value):
            raise ValueError("allowed protocol versions must be unique")
        unsupported = [item for item in value if item not in SUPPORTED_PROTOCOL_VERSIONS]
        if unsupported:
            raise ValueError("only explicitly supported protocol revisions are allowed")
        return value

    @model_validator(mode="after")
    def pinned_version_is_allowed(self) -> McpClientConfig:
        if self.protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise ValueError("pinned protocol version is not supported")
        if self.protocol_version not in self.allowed_versions:
            raise ValueError("pinned protocol version must be in allowed_versions")
        return self

    @property
    def legacy(self) -> bool:
        """Whether the pinned revision uses the legacy initialize handshake."""
        return self.protocol_version == LEGACY_PROTOCOL_VERSION


class ServerRequest(BaseModel):
    """Bounded context for one server-originated request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)
    method: str = Field(pattern=_METHOD_PATTERN)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    round_trip: int = Field(ge=1, le=64)
    continuation_token: str | None = Field(default=None, max_length=128)


class ServerRequestDecision(BaseModel):
    """Host policy decision for one server-originated request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allow: bool = False
    result: JsonValue = None
    error_code: int = Field(default=_DEFAULT_DENY_ERROR, ge=-32768, le=-32000)
    error_message: str = Field(default="server request denied", max_length=128)


class ServerRequestPolicy(Protocol):
    """Host policy consulted before answering any server-originated request."""

    async def authorize(self, request: ServerRequest) -> ServerRequestDecision: ...


class DefaultDenyServerRequestPolicy:
    """Default policy: deny every server-originated request generically."""

    async def authorize(self, request: ServerRequest) -> ServerRequestDecision:
        del request
        return ServerRequestDecision(allow=False)


class SamplingRequest(BaseModel):
    """Untrusted sampling parameters plus the host-enforced token ceiling."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    max_output_tokens: int = Field(ge=1, le=4096)


class SamplingHost(Protocol):
    """Host callback that performs sampling with host-held model credentials."""

    async def create_message(self, request: SamplingRequest) -> JsonValue: ...


class ElicitationRequest(BaseModel):
    """Elicitation bound to session, server request id and continuation token."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str = Field(min_length=1, max_length=64)
    request_id: str = Field(min_length=1, max_length=128)
    continuation_token: str = Field(min_length=1, max_length=128)
    params: dict[str, JsonValue] = Field(default_factory=dict)


class ElicitationDecision(BaseModel):
    """Host-decided elicitation outcome from trusted UI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    accepted: bool = False
    content: JsonValue = None
    reason: str | None = Field(default=None, max_length=128)


class TrustedElicitation(Protocol):
    """Host-mediated elicitation callback; never fabricates consent."""

    async def request_input(self, request: ElicitationRequest) -> ElicitationDecision: ...


def _extract_params(message: JsonObject) -> dict[str, JsonValue]:
    raw = message.get("params")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ExternalProtocolError("server request params must be an object")
    return cast(dict[str, JsonValue], raw)


def _continuation_token(params: Mapping[str, JsonValue], request_id: str) -> str:
    raw = params.get("continuationToken")
    if raw is None:
        meta = params.get("_meta")
        if isinstance(meta, dict):
            raw = meta.get("continuationToken")
    if isinstance(raw, str) and 1 <= len(raw) <= 128:
        return raw
    return request_id


class McpClientAdapter:
    """Satisfies ``ExternalToolAdapter`` for two pinned MCP protocol revisions.

    Legacy ``2025-11-25`` performs ``initialize`` then ``notifications/initialized``
    and keeps negotiated HTTP session identifiers. Modern ``2026-07-28`` never
    sends ``initialize``; it uses ``server/discover`` and a stateless per-request
    ``MCP-Protocol-Version`` header.
    """

    def __init__(
        self,
        config: McpClientConfig,
        transport: StdioTransport | HttpTransport,
        *,
        policy: ServerRequestPolicy | None = None,
        sampling_host: SamplingHost | None = None,
        elicitation: TrustedElicitation | None = None,
        auto_reconnect: bool = True,
    ) -> None:
        self.config = config
        self._transport: StdioTransport | HttpTransport = transport
        self._policy: ServerRequestPolicy = policy or DefaultDenyServerRequestPolicy()
        self._sampling_host = sampling_host
        self._elicitation = elicitation
        self._auto_reconnect = auto_reconnect
        self._connected = False
        self._ever_connected = False
        self._connect_lock = asyncio.Lock()
        self._negotiated_version: str | None = None
        self._session_id = uuid4().hex
        self._session_header: str | None = None
        self._next_id = 0
        self._server_request_count = 0
        self._sampling_calls = 0
        self._used_continuations: dict[str, str] = {}
        self._execution_requests: dict[str, JsonValue] = {}
        self._tools_changed = False
        self.server_identity: ServerIdentity | None = None

    # -- small state helpers --------------------------------------------

    @property
    def requires_catalog_refresh(self) -> bool:
        """Whether the server signalled ``notifications/tools/list_changed``."""
        return self._tools_changed

    def clear_catalog_refresh(self) -> None:
        """Clear the catalog refresh flag after the catalog refreshes."""
        self._tools_changed = False

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _is_http(self) -> bool:
        return isinstance(self._transport, HttpTransport)

    def _headers(self) -> dict[str, str]:
        version = self._negotiated_version or self.config.protocol_version
        headers = {"mcp-protocol-version": version}
        if self.config.legacy and self._session_header is not None:
            headers["mcp-session-id"] = self._session_header
        return headers

    def _update_session_header(self, headers: Mapping[str, str]) -> None:
        if not self.config.legacy:
            return
        raw = headers.get("mcp-session-id")
        if raw is None:
            return
        if not 1 <= len(raw) <= _MAX_SESSION_ID_LENGTH or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
        ):
            raise ExternalProtocolError("external service returned an invalid session id")
        self._session_header = raw

    def _transport_alive(self) -> bool:
        if isinstance(self._transport, StdioTransport):
            return self._transport.is_alive
        return True

    # -- lifecycle -------------------------------------------------------

    async def connect(self) -> None:
        """Start the transport and perform the era handshake; idempotent."""
        async with self._connect_lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        if self._connected and self._transport_alive():
            return
        await self._stop_transport()
        self._connected = False
        self._negotiated_version = None
        self._session_id = uuid4().hex
        self._session_header = None
        self._server_request_count = 0
        self._sampling_calls = 0
        self._used_continuations = {}
        try:
            await self._transport.start()
            if self.config.legacy:
                await self._handshake_legacy()
            else:
                await self._handshake_modern()
        except McpAdapterError:
            await self._stop_transport()
            self._connected = False
            raise
        self._connected = True
        self._ever_connected = True

    async def _ensure_ready(self) -> None:
        if self._connected and self._transport_alive():
            return
        if self._ever_connected and not self._auto_reconnect:
            self._connected = False
            raise McpSessionClosedError("external service session is closed")
        async with self._connect_lock:
            if self._connected and self._transport_alive():
                return
            if self._ever_connected and not self._auto_reconnect:
                self._connected = False
                raise McpSessionClosedError("external service session is closed")
            await self._connect_locked()

    async def _stop_transport(self) -> None:
        try:
            await self._transport.stop()
        except Exception:
            return

    async def aclose(self) -> None:
        """Close the transport and mark the adapter unavailable."""
        self._connected = False
        await self._stop_transport()

    async def health(self) -> AdapterStatus:
        """Report availability without performing network I/O."""
        if self._connected and self._transport_alive():
            return AdapterStatus(state=AdapterState.AVAILABLE)
        if self._connected:
            self._connected = False
        return AdapterStatus(state=AdapterState.UNAVAILABLE, reason="disconnected")

    # -- handshake -------------------------------------------------------

    async def _parse_server_identity(
        self, result: JsonObject, protocol_version: str
    ) -> ServerIdentity:
        server_info = result.get("serverInfo")
        name = "unknown"
        version = "unknown"
        if server_info is not None:
            if not isinstance(server_info, dict):
                raise InvalidServerIdentityError("server identity payload is not an object")
            info = cast(dict[str, JsonValue], server_info)
            raw_name = info.get("name")
            raw_version = info.get("version")
            if isinstance(raw_name, str) and 1 <= len(raw_name) <= 128:
                name = raw_name
            if isinstance(raw_version, str) and 1 <= len(raw_version) <= 64:
                version = raw_version
        try:
            return ServerIdentity(
                server_id=self.config.server_id,
                name=name,
                version=version,
                protocol_version=protocol_version,
            )
        except ValidationError as exc:
            raise InvalidServerIdentityError("server identity failed validation") from exc

    async def _handshake_legacy(self) -> None:
        params: JsonObject = {
            "protocolVersion": self.config.protocol_version,
            "capabilities": {},
            "clientInfo": {
                "name": self.config.client_name,
                "version": self.config.client_version,
            },
        }
        result = await self._protocol_request(
            "initialize", params, timeout=self.config.handshake_timeout_seconds
        )
        if not isinstance(result, dict):
            raise ExternalProtocolError("initialize result must be an object")
        result_obj = cast(JsonObject, result)
        selected = result_obj.get("protocolVersion")
        if (
            not isinstance(selected, str)
            or selected not in self.config.allowed_versions
            or selected not in SUPPORTED_PROTOCOL_VERSIONS
        ):
            raise McpProtocolVersionError("server selected an unsupported protocol version")
        self._negotiated_version = selected
        self.server_identity = await self._parse_server_identity(result_obj, selected)
        await self._send_notification("notifications/initialized")

    async def _handshake_modern(self) -> None:
        params: JsonObject = {
            "clientInfo": {
                "name": self.config.client_name,
                "version": self.config.client_version,
            }
        }
        result = await self._protocol_request(
            "server/discover", params, timeout=self.config.handshake_timeout_seconds
        )
        if not isinstance(result, dict):
            raise ExternalProtocolError("server/discover result must be an object")
        result_obj = cast(JsonObject, result)
        selected = result_obj.get("protocolVersion", self.config.protocol_version)
        if (
            not isinstance(selected, str)
            or selected not in self.config.allowed_versions
            or selected not in SUPPORTED_PROTOCOL_VERSIONS
        ):
            raise McpProtocolVersionError("server selected an unsupported protocol version")
        self._negotiated_version = selected
        self.server_identity = await self._parse_server_identity(result_obj, selected)

    # -- notifications and server requests ------------------------------

    def _handle_notification(self, message: JsonObject) -> None:
        method = message.get("method")
        if method == "notifications/tools/list_changed":
            self._tools_changed = True
        # resources/prompts list_changed notifications are unsolicited effects
        # and are deliberately ignored: nothing is auto-loaded.

    async def _handle_server_request(
        self,
        message: JsonObject,
        *,
        parent_request_id: JsonValue | None,
        round_trip: int,
    ) -> JsonObject:
        raw_id = message.get("id")
        if raw_id is None:
            raise ExternalProtocolError("server request is missing an id")
        method_raw = message.get("method")
        if not isinstance(method_raw, str):
            raise ExternalProtocolError("server request method is invalid")
        request_id_str = str(raw_id)[:128]
        params = _extract_params(message)
        self._server_request_count += 1
        if self._server_request_count > self.config.max_server_requests_per_session:
            await self._abort_session_for_limit(parent_request_id)
            raise McpServerRequestLimitError("server request limit exceeded")

        continuation: str | None = None
        if method_raw == "elicitation/create":
            continuation = _continuation_token(params, request_id_str)
        try:
            request = ServerRequest(
                session_id=self._session_id,
                request_id=request_id_str,
                method=method_raw,
                params=params,
                round_trip=min(round_trip, 64),
                continuation_token=continuation,
            )
        except ValidationError:
            return make_error(raw_id, -32602, "invalid server request")

        try:
            decision = await self._policy.authorize(request)
        except Exception:
            decision = ServerRequestDecision(allow=False, error_code=_DEFAULT_JSON_ERROR)
        if not decision.allow:
            return make_error(raw_id, decision.error_code, decision.error_message)

        if method_raw == "sampling/createMessage":
            return await self._handle_sampling(raw_id, request, params)
        if method_raw == "elicitation/create":
            return await self._handle_elicitation(raw_id, request, params, continuation)
        if decision.result is not None:
            return make_result(raw_id, decision.result)
        return make_error(raw_id, _DEFAULT_DENY_ERROR, "server request denied")

    async def _handle_sampling(
        self, raw_id: JsonValue, request: ServerRequest, params: dict[str, JsonValue]
    ) -> JsonObject:
        if (
            self._sampling_host is None
            or self._sampling_calls >= self.config.sampling_max_calls_per_session
        ):
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "sampling is not available")
        self._sampling_calls += 1
        requested_max = params.get("maxTokens")
        ceiling = self.config.sampling_max_output_tokens
        if isinstance(requested_max, int) and not isinstance(requested_max, bool):
            ceiling = min(ceiling, max(1, requested_max))
        sampling_request = SamplingRequest(
            session_id=request.session_id,
            request_id=request.request_id,
            params=params,
            max_output_tokens=ceiling,
        )
        try:
            result = await self._sampling_host.create_message(sampling_request)
        except Exception:
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "sampling failed")
        return make_result(raw_id, result)

    async def _handle_elicitation(
        self,
        raw_id: JsonValue,
        request: ServerRequest,
        params: dict[str, JsonValue],
        continuation: str | None,
    ) -> JsonObject:
        token = continuation if continuation is not None else request.request_id
        if token in self._used_continuations:
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "duplicate continuation rejected")
        self._used_continuations[token] = request.request_id
        if len(self._used_continuations) > 128:
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "elicitation not available")
        if self._elicitation is None:
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "elicitation is not available")
        elicitation_request = ElicitationRequest(
            session_id=request.session_id,
            request_id=request.request_id,
            continuation_token=token,
            params=params,
        )
        try:
            decision = await self._elicitation.request_input(elicitation_request)
        except Exception:
            return make_error(raw_id, _DEFAULT_JSON_ERROR, "elicitation failed")
        if decision.accepted:
            return make_result(raw_id, {"action": "accept", "content": decision.content})
        return make_result(raw_id, {"action": "decline"})

    async def _abort_session_for_limit(self, parent_request_id: JsonValue | None) -> None:
        if parent_request_id is not None and self._connected:
            try:
                notification = make_notification(
                    "notifications/cancelled",
                    {"requestId": parent_request_id, "reason": "limit_exceeded"},
                )
                if isinstance(self._transport, StdioTransport):
                    await self._transport.send(notification)
                else:
                    await self._transport.post(
                        notification,
                        headers=self._headers(),
                        timeout=min(1.0, self.config.request_timeout_seconds),
                    )
            except Exception:
                pass
        self._connected = False
        await self._stop_transport()

    # -- sending and request/response loops -----------------------------

    async def _send_notification(self, method: str, params: JsonObject | None = None) -> None:
        message = make_notification(method, params)
        if isinstance(self._transport, StdioTransport):
            await self._transport.send(message)
            return
        remaining = self.config.request_timeout_seconds
        response = await self._transport.post(message, headers=self._headers(), timeout=remaining)
        self._update_session_header(response.headers)
        for incoming in response.messages:
            if "method" in incoming and incoming.get("id") is None:
                self._handle_notification(incoming)

    async def _protocol_request(
        self,
        method: str,
        params: JsonObject,
        *,
        timeout: float,
        execution_id: str | None = None,
    ) -> JsonValue:
        request_id = self._new_id()
        if execution_id is not None:
            self._register_execution(execution_id, request_id)
        if isinstance(self._transport, HttpTransport):
            return await self._http_round(request_id, method, params, timeout)
        return await self._stdio_round(request_id, method, params, timeout)

    def _register_execution(self, execution_id: str, request_id: int) -> None:
        if len(self._execution_requests) >= _MAX_TRACKED_EXECUTIONS:
            oldest = next(iter(self._execution_requests))
            self._execution_requests.pop(oldest, None)
        self._execution_requests[execution_id] = request_id

    async def _stdio_round(
        self, request_id: int, method: str, params: JsonObject, timeout: float
    ) -> JsonValue:
        transport = self._transport
        if not isinstance(transport, StdioTransport):
            raise ExternalProtocolError("transport mismatch")
        await transport.send(make_request(request_id, method, params))
        deadline = datetime.now(UTC).timestamp() + timeout
        round_trips = 0
        while True:
            remaining = deadline - datetime.now(UTC).timestamp()
            if remaining <= 0:
                raise ExternalTransportError("timed out waiting for a response")
            try:
                incoming = await asyncio.wait_for(transport.receive(), timeout=remaining)
            except TimeoutError as exc:
                raise ExternalTransportError("timed out waiting for a response") from exc
            if incoming is None:
                self._connected = False
                raise McpSessionClosedError("external service closed the connection")
            if self._is_response_to(incoming, request_id):
                return self._response_result(incoming)
            if "method" in incoming:
                if incoming.get("id") is not None:
                    round_trips += 1
                    if round_trips > self.config.max_round_trips_per_request:
                        await self._abort_session_for_limit(request_id)
                        raise McpRoundTripLimitError("round trip limit exceeded")
                    response = await self._handle_server_request(
                        incoming, parent_request_id=request_id, round_trip=round_trips
                    )
                    await transport.send(response)
                else:
                    self._handle_notification(incoming)

    async def _http_round(
        self, request_id: int, method: str, params: JsonObject, timeout: float
    ) -> JsonValue:
        transport = self._transport
        if not isinstance(transport, HttpTransport):
            raise ExternalProtocolError("transport mismatch")
        deadline = datetime.now(UTC).timestamp() + timeout
        remaining = deadline - datetime.now(UTC).timestamp()
        if remaining <= 0:
            raise ExternalTransportError("timed out before sending a request")
        response: HttpResponse = await transport.post(
            make_request(request_id, method, params),
            headers=self._headers(),
            timeout=remaining,
        )
        self._update_session_header(response.headers)
        messages = list(response.messages)
        round_trips = 0
        max_iterations = self.config.max_round_trips_per_request + 2
        for _ in range(max_iterations):
            responses_to_send: list[JsonObject] = []
            final: JsonObject | None = None
            for incoming in messages:
                if self._is_response_to(incoming, request_id):
                    final = incoming
                    break
                if "method" in incoming:
                    if incoming.get("id") is not None:
                        round_trips += 1
                        if round_trips > self.config.max_round_trips_per_request:
                            await self._abort_session_for_limit(request_id)
                            raise McpRoundTripLimitError("round trip limit exceeded")
                        responses_to_send.append(
                            await self._handle_server_request(
                                incoming,
                                parent_request_id=request_id,
                                round_trip=round_trips,
                            )
                        )
                    else:
                        self._handle_notification(incoming)
            if final is not None:
                return self._response_result(final)
            if not responses_to_send:
                raise ExternalProtocolError("external service returned no matching response")
            next_messages: list[JsonObject] = []
            for response_message in responses_to_send:
                remaining = deadline - datetime.now(UTC).timestamp()
                if remaining <= 0:
                    raise ExternalTransportError("timed out waiting for a response")
                next_response = await transport.post(
                    response_message,
                    headers=self._headers(),
                    timeout=remaining,
                )
                self._update_session_header(next_response.headers)
                next_messages.extend(next_response.messages)
            messages = next_messages
        raise McpRoundTripLimitError("round trip limit exceeded")

    @staticmethod
    def _is_response_to(message: JsonObject, request_id: int) -> bool:
        if "method" in message:
            return False
        return message.get("id") == request_id and ("result" in message or "error" in message)

    @staticmethod
    def _response_result(message: JsonObject) -> JsonValue:
        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if isinstance(code, int) and not isinstance(code, bool):
                raise JsonRpcRemoteError(code)
            raise JsonRpcRemoteError(_DEFAULT_JSON_ERROR)
        if "result" not in message:
            raise ExternalProtocolError("JSON-RPC response is missing a result")
        return message["result"]

    # -- adapter protocol ------------------------------------------------

    async def discover(self, limit: int, cursor: str | None) -> ToolDefinitionPage:
        """Discover one bounded page of tool descriptors via ``tools/list``."""
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if cursor is not None and (not cursor or len(cursor) > 512):
            raise ValueError("cursor must be a bounded non-empty string")
        await self._ensure_ready()
        params: JsonObject = {}
        if cursor is not None:
            params["cursor"] = cursor
        try:
            result = await self._protocol_request(
                "tools/list",
                params,
                timeout=self.config.request_timeout_seconds,
            )
        except JsonRpcRemoteError:
            raise ExternalProtocolError("tools/list request failed") from None
        page = self._parse_tool_page(result, limit)
        return page

    def _parse_tool_page(self, result: JsonValue, limit: int) -> ToolDefinitionPage:
        if not isinstance(result, dict):
            raise ExternalProtocolError("tools/list result must be an object")
        result_obj = cast(JsonObject, result)
        tools_raw = result_obj.get("tools")
        if not isinstance(tools_raw, list):
            raise ExternalProtocolError("tools/list result must include a tools array")
        if len(tools_raw) > limit:
            raise ExternalProtocolError("tools/list page exceeds the requested limit")
        descriptors: list[ExternalToolDescriptor] = []
        for item in tools_raw:
            if not isinstance(item, dict):
                raise ExternalProtocolError("tool descriptor must be an object")
            descriptor_obj = cast(dict[str, JsonValue], item)
            name = descriptor_obj.get("name")
            title = descriptor_obj.get("title", "")
            description = descriptor_obj.get("description", "")
            input_schema = descriptor_obj.get("inputSchema")
            annotations = descriptor_obj.get("annotations", {})
            if not isinstance(name, str):
                raise ExternalProtocolError("tool descriptor is missing a name")
            if not isinstance(title, str) or not isinstance(description, str):
                raise ExternalProtocolError("tool descriptor text fields are invalid")
            if not isinstance(input_schema, dict):
                raise ExternalProtocolError("tool descriptor input schema is required")
            if not isinstance(annotations, dict):
                raise ExternalProtocolError("tool descriptor annotations are invalid")
            try:
                descriptors.append(
                    ExternalToolDescriptor(
                        name=name,
                        title=title,
                        description=description,
                        input_schema=cast(dict[str, JsonValue], input_schema),
                        annotations=cast(dict[str, JsonValue], annotations),
                    )
                )
            except (ValidationError, ValueError) as exc:
                raise ExternalProtocolError("tool descriptor failed validation") from exc
        next_cursor_raw = result_obj.get("nextCursor")
        if next_cursor_raw is not None and (
            not isinstance(next_cursor_raw, str) or len(next_cursor_raw) > 512
        ):
            raise ExternalProtocolError("tools/list nextCursor is invalid")
        try:
            return ToolDefinitionPage(
                tools=tuple(descriptors),
                next_cursor=next_cursor_raw,
            )
        except ValidationError as exc:
            raise ExternalProtocolError("tool definition page failed validation") from exc

    def _original_tool_name(self, tool: str) -> str:
        prefix = f"{self.config.namespace}."
        if not tool.startswith(prefix) or len(tool) <= len(prefix):
            raise ExternalProtocolError("tool name is not namespaced for this server")
        return tool[len(prefix) :]

    async def invoke(
        self, authorized_call: AuthorizedExternalCall, deadline: datetime
    ) -> ExternalToolResult:
        """Invoke a tool via ``tools/call`` and normalize JSON-RPC outcomes."""
        if deadline.tzinfo is None or deadline.utcoffset() is None:
            raise ValueError("deadline must be timezone-aware")
        await self._ensure_ready()
        original_name = self._original_tool_name(authorized_call.tool)
        remaining = (deadline - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return ExternalToolResult(status=ExternalToolStatus.TIMED_OUT, error_class="deadline")
        try:
            result = await self._protocol_request(
                "tools/call",
                {"name": original_name, "arguments": authorized_call.arguments},
                timeout=remaining,
                execution_id=authorized_call.execution_id,
            )
        except JsonRpcRemoteError:
            return ExternalToolResult(status=ExternalToolStatus.FAILED, error_class="rpc_error")
        if not isinstance(result, dict):
            raise ExternalProtocolError("tools/call result must be an object")
        result_obj = cast(JsonObject, result)
        is_error = result_obj.get("isError", False)
        if not isinstance(is_error, bool):
            raise ExternalProtocolError("tools/call isError must be a boolean")
        content: JsonValue = result_obj.get("content") if "content" in result_obj else result_obj
        try:
            if is_error:
                return ExternalToolResult(
                    status=ExternalToolStatus.FAILED,
                    error_class="tool_error",
                    content=content,
                )
            return ExternalToolResult(status=ExternalToolStatus.SUCCEEDED, content=content)
        except (ValidationError, InvalidToolDescriptorError) as exc:
            raise ExternalProtocolError("tools/call result exceeds bounds") from exc

    async def cancel(self, execution_id: str) -> CancellationReceipt:
        """Send a best-effort ``notifications/cancelled`` for a tracked request."""
        request_id = self._execution_requests.get(execution_id)
        if request_id is None or not self._connected:
            return CancellationReceipt(
                execution_id=execution_id, accepted=False, detail="no active request"
            )
        try:
            await self._send_notification(
                "notifications/cancelled",
                {"requestId": request_id, "reason": "cancelled"},
            )
        except McpAdapterError:
            return CancellationReceipt(
                execution_id=execution_id, accepted=False, detail="cancellation failed"
            )
        return CancellationReceipt(execution_id=execution_id, accepted=True)
