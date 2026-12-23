"""YANTRA: model-agnostic agent runtime contracts and adapters."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, cast

from yantra._version import __version__

if TYPE_CHECKING:
    from yantra.core.messages import Message, MessageRole, ToolCall, ToolResult
    from yantra.providers.gateway import GatewayResponse, ModelGateway
    from yantra.providers.mock import MockProvider
    from yantra.runtime import (
        AgentExecutionEngine,
        AgentRunConfig,
        AgentRunResult,
        CancellationToken,
    )
    from yantra.security.credentials import CredentialManager

__all__ = [
    "GatewayResponse",
    "AgentExecutionEngine",
    "AgentRunConfig",
    "AgentRunResult",
    "CancellationToken",
    "CredentialManager",
    "Message",
    "MessageRole",
    "MockProvider",
    "ModelGateway",
    "ToolCall",
    "ToolResult",
    "__version__",
]

_EXPORTS = {
    "GatewayResponse": ("yantra.providers.gateway", "GatewayResponse"),
    "AgentExecutionEngine": ("yantra.runtime", "AgentExecutionEngine"),
    "AgentRunConfig": ("yantra.runtime", "AgentRunConfig"),
    "AgentRunResult": ("yantra.runtime", "AgentRunResult"),
    "CancellationToken": ("yantra.runtime", "CancellationToken"),
    "CredentialManager": ("yantra.security.credentials", "CredentialManager"),
    "Message": ("yantra.core.messages", "Message"),
    "MessageRole": ("yantra.core.messages", "MessageRole"),
    "MockProvider": ("yantra.providers.mock", "MockProvider"),
    "ModelGateway": ("yantra.providers.gateway", "ModelGateway"),
    "ToolCall": ("yantra.core.messages", "ToolCall"),
    "ToolResult": ("yantra.core.messages", "ToolResult"),
}


def __getattr__(name: str) -> object:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = cast(object, getattr(importlib.import_module(module_name), attribute))
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
