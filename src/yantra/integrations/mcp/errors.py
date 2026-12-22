"""Typed MCP adapter errors with generic, payload-free messages."""

from __future__ import annotations

from yantra.core.errors import YantraError

__all__ = [
    "DuplicateExternalToolError",
    "ExternalInvocationFailedError",
    "ExternalProtocolError",
    "ExternalServiceUnavailableError",
    "ExternalTransportError",
    "InvalidServerIdentityError",
    "InvalidToolDescriptorError",
    "McpAdapterError",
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


class ExternalServiceUnavailableError(McpAdapterError):
    """The external service is unavailable; new invocations are refused."""

    code = "external_service_unavailable"


class ExternalTransportError(McpAdapterError):
    """Transport failed after or during a call; acceptance may be unknown.

    Adapters raise this bare typed error without embedding server-supplied
    text. Callers normalize it into a classified outcome.
    """

    code = "external_transport_error"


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

    def __init__(self, status: str, error_class: str | None = None) -> None:
        self.status = status
        self.error_class = error_class
        detail = f"external tool invocation ended with classified status {status!r}"
        if error_class is not None:
            detail = f"{detail} ({error_class!r})"
        super().__init__(detail)
