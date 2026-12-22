"""MCP external tool adapter boundary (approved spec chapter 11)."""

from yantra.integrations.mcp.adapter import (
    AdapterState,
    AdapterStatus,
    AuthorizedExternalCall,
    CancellationReceipt,
    ExternalToolAdapter,
    ExternalToolDescriptor,
    ExternalToolResult,
    ExternalToolStatus,
    ServerIdentity,
    ToolDefinitionPage,
)
from yantra.integrations.mcp.catalog import (
    ExternalToolCatalog,
    ToolSemantics,
    TrustedServerConfig,
)
from yantra.integrations.mcp.errors import (
    DuplicateExternalToolError,
    ExternalInvocationFailedError,
    ExternalProtocolError,
    ExternalServiceUnavailableError,
    ExternalTransportError,
    InvalidServerIdentityError,
    InvalidToolDescriptorError,
    McpAdapterError,
    ProhibitedExternalOperationError,
    ToolChangePendingReviewError,
    UnknownExternalToolError,
)

__all__ = [
    "AdapterState",
    "AdapterStatus",
    "AuthorizedExternalCall",
    "CancellationReceipt",
    "DuplicateExternalToolError",
    "ExternalInvocationFailedError",
    "ExternalProtocolError",
    "ExternalServiceUnavailableError",
    "ExternalToolAdapter",
    "ExternalToolCatalog",
    "ExternalToolDescriptor",
    "ExternalToolResult",
    "ExternalToolStatus",
    "ExternalTransportError",
    "InvalidServerIdentityError",
    "InvalidToolDescriptorError",
    "McpAdapterError",
    "ProhibitedExternalOperationError",
    "ServerIdentity",
    "ToolChangePendingReviewError",
    "ToolDefinitionPage",
    "ToolSemantics",
    "TrustedServerConfig",
    "UnknownExternalToolError",
]
