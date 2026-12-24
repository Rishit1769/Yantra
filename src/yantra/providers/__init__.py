"""Model provider contracts and deterministic test adapters."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from yantra.providers.adapters import (
    AnthropicAdapter,
    DeepSeekAdapter,
    GeminiAdapter,
    GenericOpenAICompatibleAdapter,
    OllamaAdapter,
    OpenAIAdapter,
    OpenAICompatibleAdapter,
    OpenCodeGoAdapter,
    OpenCodeZenAdapter,
    OpenRouterAdapter,
)
from yantra.providers.base import (
    FinishReason,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelResponseChunk,
    StreamingModelProvider,
    TokenUsage,
)
from yantra.providers.catalog import ModelCatalog, ModelCatalogEntry, ModelPricing
from yantra.providers.identifiers import ModelIdentifier
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry

if TYPE_CHECKING:
    from yantra.providers.gateway import GatewayResponse, ModelGateway

__all__ = [
    "AnthropicAdapter",
    "DeepSeekAdapter",
    "FinishReason",
    "GeminiAdapter",
    "GenericOpenAICompatibleAdapter",
    "GatewayResponse",
    "ModelCatalog",
    "ModelCatalogEntry",
    "ModelGateway",
    "ModelIdentifier",
    "ModelPricing",
    "MockProvider",
    "ModelProvider",
    "ModelRequest",
    "ModelResponse",
    "ModelResponseChunk",
    "OllamaAdapter",
    "OpenAIAdapter",
    "OpenAICompatibleAdapter",
    "OpenCodeGoAdapter",
    "OpenCodeZenAdapter",
    "OpenRouterAdapter",
    "StreamingModelProvider",
    "TokenUsage",
    "ProviderRegistry",
]

# The gateway needs yantra.routing, whose policy needs this package's catalog.
_GATEWAY_EXPORTS = frozenset({"GatewayResponse", "ModelGateway"})


def __getattr__(name: str) -> object:
    if name not in _GATEWAY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value: object = getattr(importlib.import_module("yantra.providers.gateway"), name)
    globals()[name] = value
    return value
