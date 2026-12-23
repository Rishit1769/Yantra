"""Typed MCP adapter errors with generic, payload-free messages."""

from __future__ import annotations

from pydantic import JsonValue

from yantra.core.errors import YantraError

__all__ = [
    "DuplicateExternalToolError",
    "ExternalInvocationFailedError",
    "ExternalProtocolError",
    "ExternalServiceUnavailableError",
    "ExternalTransportError",
    "InvalidServerIdentityError",
    "InvalidToolDescriptorError",
    "JsonRpcMalformedError",
    "JsonRpcRemoteError",
    "McpAdapterError",
    "McpProtocolVersionError",
    "McpRoundTripLimitError",
    "McpServerRequestLimitError",
    "McpSessionClosedError",
    "ProhibitedExternalOperationError",
    "ToolChangePendingReviewError",
    "UnknownExternalToolError",
]


class McpAdapterError(YantraError):
    """Base class for external tool adapter boundary failures."""

    code = "mcp_adapter_error"


class InvalidServerIdentityError(McpAdapterError):
    """A server identity or negotiated protocol version was rejected."""

    code = "invalid_server_identity"


class InvalidToolDescriptorError(McpAdapterError):
    """A discovered tool descriptor violated a structural bound."""

    code = "invalid_tool_descriptor"


class ExternalProtocolError(McpAdapterError):
    """The external service violated the bounded discovery protocol."""

    code = "external_protocol_error"


class JsonRpcMalformedError(ExternalProtocolError):
    """A JSON-RPC frame was malformed, oversized or violated framing bounds."""

    code = "jsonrpc_malformed"


class JsonRpcRemoteError(ExternalProtocolError):
    """The external service returned a JSON-RPC error object.

    Only the bounded numeric code is retained; server-supplied error text is
    never echoed.
    """

    code = "jsonrpc_remote_error"

    def __init__(self, rpc_code: int) -> None:
        self.rpc_code = rpc_code
        super().__init__(f"external service returned JSON-RPC error code {rpc_code}")


class McpProtocolVersionError(ExternalProtocolError):
    """The external service selected an unsupported protocol revision."""

    code = "mcp_protocol_version_unsupported"


class McpServerRequestLimitError(ExternalProtocolError):
    """A session exceeded its bounded server-originated request budget."""

    code = "mcp_server_request_limit"


class McpRoundTripLimitError(ExternalProtocolError):
    """One request exceeded its bounded server round-trip budget."""

    code = "mcp_round_trip_limit"


class ExternalServiceUnavailableError(McpAdapterError):
    """The external service is unavailable; new invocations are refused."""

    code = "external_service_unavailable"


class ExternalTransportError(McpAdapterError):
    """Transport failed after or during a call; acceptance may be unknown.

    Adapters raise this bare typed error without embedding server-supplied
    text. Callers normalize it into a classified outcome.
    """

    code = "external_transport_error"


class McpSessionClosedError(ExternalTransportError):
    """The external service session closed or could not be reached."""

    code = "mcp_session_closed"


class DuplicateExternalToolError(McpAdapterError):
    """A server advertised two tools that resolve to the same name."""

    code = "duplicate_external_tool"


class UnknownExternalToolError(McpAdapterError):
    """A requested external tool is not approved or not currently offered."""

    code = "unknown_external_tool"


class ToolChangePendingReviewError(McpAdapterError):
    """A pinned tool's definition changed and awaits explicit review."""

    code = "tool_change_pending_review"


class ProhibitedExternalOperationError(McpAdapterError):
    """An external tool is classified as a prohibited operation."""

    code = "prohibited_external_operation"


class ExternalInvocationFailedError(McpAdapterError):
    """An external invocation returned a non-successful normalized outcome."""

    code = "external_invocation_failed"

    def __init__(
        self,
        status: str,
        error_class: str | None = None,
        content: JsonValue = None,
    ) -> None:
        self.status = status
        self.error_class = error_class
        self.content = content
        detail = f"external tool invocation ended with classified status {status!r}"
        if error_class is not None:
            detail = f"{detail} ({error_class!r})"
        super().__init__(detail)
