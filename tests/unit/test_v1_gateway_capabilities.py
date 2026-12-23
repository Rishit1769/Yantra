"""Gateway capability description, bounded catalog listing and media preflight.

Every provider here is a local fixture: there is no network call, credential or
billable inference. The tests pin the public contract added for dream_build
sections 5.1-5.4 and 6.1: tri-state descriptions, media-derived hard
requirements and pagination over the existing cached catalog.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import httpx
import pytest

from yantra.core.contracts import (
    CapabilityStatus,
    ModelCapability,
    ProviderCapabilities,
    merge_capabilities,
)
from yantra.core.errors import (
    ProviderNotFoundError,
    ProviderUnavailableError,
    UnsupportedCapabilityError,
)
from yantra.core.messages import MediaRefContent, Message, MessageRole, TextContent
from yantra.providers.adapters.anthropic import AnthropicAdapter
from yantra.providers.adapters.gemini import GeminiAdapter
from yantra.providers.adapters.generic import GenericOpenAICompatibleAdapter
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.adapters.openai import OpenAIAdapter
from yantra.providers.adapters.openrouter import OpenRouterAdapter
from yantra.providers.base import ModelProvider, ModelRequest, ModelResponse
from yantra.providers.catalog import ModelCatalogEntry
from yantra.providers.gateway import (
    MAX_CATALOG_PAGE_SIZE,
    CapabilityDescriptionSource,
    ModelGateway,
)
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.routing.policy import ModelRoutingPolicy
from yantra.security.credentials import CredentialManager

PROVIDER = "media-mock"
TEXT_ONLY = "text-only"
VISION_MODEL = "vision-model"
AUDIO_MODEL = "audio-model"


def media_message(
    media_type: str = "image/png", *, reference: str = "blob://fixture-media"
) -> Message:
    return Message(
        role=MessageRole.USER,
        content=(
            TextContent(text="describe this artifact"),
            MediaRefContent(reference=reference, media_type=media_type, size_bytes=32),
        ),
    )


def text_message() -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text="hello"),))


def request(model_id: str, message: Message | None = None) -> ModelRequest:
    return ModelRequest(model_id=model_id, messages=(message or text_message(),))


class CatalogProvider:
    """Offline adapter with private discovery and a request counter."""

    def __init__(
        self,
        provider_id: str,
        capabilities: ProviderCapabilities,
        models: Sequence[ModelCatalogEntry] = (),
        *,
        error: Exception | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.capabilities = capabilities
        self.models = tuple(models)
        self.discovery_calls = 0
        self.requests: list[ModelRequest] = []
        self.error = error

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return MockProvider.text_response(request, "ok", provider_id=self.provider_id)

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        self.discovery_calls += 1
        return self.models


def catalog_entry(
    model_id: str,
    *,
    capabilities: ProviderCapabilities,
    context_window_tokens: int | None = None,
    max_output_tokens: int | None = None,
    provider_id: str = PROVIDER,
) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        provider_id=provider_id,
        model_id=model_id,
        capabilities=capabilities,
        context_window_tokens=context_window_tokens,
        max_output_tokens=max_output_tokens,
    )


def gateway_for(
    provider: CatalogProvider, routing_policy: ModelRoutingPolicy | None = None
) -> ModelGateway:
    registry = ProviderRegistry()
    registry.register(provider)
    return ModelGateway(registry, routing_policy=routing_policy)


async def test_describe_uses_adapter_declaration_without_discovery() -> None:
    provider = CatalogProvider(
        PROVIDER,
        ProviderCapabilities(text=True, vision=True, tool_calling=False),
        (
            catalog_entry(
                "catalog-only",
                capabilities=ProviderCapabilities(text=True),
                context_window_tokens=4096,
            ),
        ),
    )
    gateway = gateway_for(provider)

    description = await gateway.describe(f"{PROVIDER}/{VISION_MODEL}")

    assert description.source is CapabilityDescriptionSource.ADAPTER
    assert description.cached is False
    assert description.observed_at is None
    assert description.max_output_tokens is None
    assert description.status(ModelCapability.TEXT) is CapabilityStatus.SUPPORTED
    assert description.status(ModelCapability.VISION) is CapabilityStatus.SUPPORTED
    assert description.status(ModelCapability.TOOL_CALLING) is CapabilityStatus.UNSUPPORTED
    assert description.status(ModelCapability.AUDIO) is CapabilityStatus.UNKNOWN
    assert provider.discovery_calls == 0


async def test_describe_merges_cached_catalog_metadata_and_known_limits() -> None:
    provider = CatalogProvider(
        PROVIDER,
        ProviderCapabilities(text=True, vision=True),
        (
            catalog_entry(
                VISION_MODEL,
                capabilities=ProviderCapabilities(vision=True, audio=False, tool_calling=True),
                context_window_tokens=8192,
                max_output_tokens=1024,
            ),
        ),
    )
    gateway = gateway_for(provider)
    page = await gateway.list_models(PROVIDER)
    refreshed_at = page.models[0].last_refreshed_at
    assert provider.discovery_calls == 1

    description = await gateway.describe(f"{PROVIDER}/{VISION_MODEL}")

    assert description.source is CapabilityDescriptionSource.ADAPTER_AND_CATALOG
    assert description.cached is True
    assert description.status(ModelCapability.TEXT) is CapabilityStatus.SUPPORTED
    assert description.status(ModelCapability.VISION) is CapabilityStatus.SUPPORTED
    assert description.status(ModelCapability.AUDIO) is CapabilityStatus.UNSUPPORTED
    assert description.status(ModelCapability.STRUCTURED_OUTPUT) is CapabilityStatus.UNKNOWN
    assert description.context_window_tokens == 8192
    assert description.max_output_tokens == 1024
    assert description.observed_at == refreshed_at
    assert provider.discovery_calls == 1


async def test_merge_capabilities_preserves_media_declarations() -> None:
    baseline = ProviderCapabilities(text=True, audio=True)
    specific = ProviderCapabilities(vision=True)

    merged = merge_capabilities(baseline, specific)

    assert merged.text is True
    assert merged.audio is True
    assert merged.vision is True
    assert merged.tool_calling is None


async def test_unknown_capability_status_never_satisfies_requirement() -> None:
    provider = CatalogProvider(PROVIDER, ProviderCapabilities(text=True))
    gateway = gateway_for(provider)
    media_request = request(f"{PROVIDER}/{VISION_MODEL}").model_copy(
        update={"required_capabilities": frozenset({ModelCapability.VISION})}
    )

    with pytest.raises(UnsupportedCapabilityError, match="vision"):
        await gateway.complete(media_request)

    assert provider.requests == []


@pytest.mark.parametrize(
    ("media_type", "capability"),
    [("image/png", ModelCapability.VISION), ("audio/wav", ModelCapability.AUDIO)],
)
async def test_manual_media_request_rejected_for_incapable_provider(
    media_type: str, capability: ModelCapability
) -> None:
    provider = CatalogProvider(PROVIDER, ProviderCapabilities(text=True))
    gateway = gateway_for(provider)

    with pytest.raises(UnsupportedCapabilityError, match=capability.value):
        await gateway.complete(request(f"{PROVIDER}/{TEXT_ONLY}", media_message(media_type)))

    assert provider.requests == []


async def test_typed_media_block_adds_hard_requirement_without_declaration() -> None:
    provider = CatalogProvider(PROVIDER, ProviderCapabilities(text=True, vision=True))
    gateway = gateway_for(provider)

    response = await gateway.complete(request(f"{PROVIDER}/{VISION_MODEL}", media_message()))

    assert response.response.provider_id == PROVIDER
    submitted = provider.requests[0]
    assert ModelCapability.VISION in submitted.required_capabilities
    assert any(isinstance(block, MediaRefContent) for block in submitted.messages[0].content)


async def test_unknown_media_kind_fails_before_dispatch() -> None:
    provider = CatalogProvider(PROVIDER, ProviderCapabilities(text=True, vision=True))
    gateway = gateway_for(provider)

    with pytest.raises(UnsupportedCapabilityError, match="video"):
        await gateway.complete(request(f"{PROVIDER}/{VISION_MODEL}", media_message("video/mp4")))

    assert provider.requests == []


async def test_text_only_request_needs_no_new_capability_declaration() -> None:
    text_only_request = request(f"{PROVIDER}/{TEXT_ONLY}")
    provider = MockProvider(
        [MockProvider.text_response(text_only_request, "ok", provider_id=PROVIDER)],
        provider_id=PROVIDER,
    )
    registry = ProviderRegistry()
    registry.register(provider)
    gateway = ModelGateway(registry)

    response = await gateway.complete(text_only_request)

    assert response.selected_model == f"{PROVIDER}/{TEXT_ONLY}"
    assert provider.capabilities.text is True
    assert provider.requests[0].required_capabilities == frozenset()


async def test_automatic_routing_filters_text_only_models_for_media() -> None:
    provider = CatalogProvider(
        PROVIDER,
        ProviderCapabilities(text=True, vision=True),
        (
            catalog_entry(TEXT_ONLY, capabilities=ProviderCapabilities(text=True)),
            catalog_entry(VISION_MODEL, capabilities=ProviderCapabilities(text=True, vision=True)),
        ),
    )
    policy = ModelRoutingPolicy(
        automatic_enabled=True,
        automatic_model_order=(f"{PROVIDER}/{TEXT_ONLY}", f"{PROVIDER}/{VISION_MODEL}"),
    ).approve()
    gateway = gateway_for(provider, policy)

    response = await gateway.complete(request(VISION_MODEL, media_message()), model="auto")

    assert response.selected_model == f"{PROVIDER}/{VISION_MODEL}"
    assert provider.requests[0].model_id == VISION_MODEL
    assert ModelCapability.VISION in provider.requests[0].required_capabilities


async def test_fallback_never_downgrades_an_incapable_media_route() -> None:
    primary = CatalogProvider(
        "vision-primary",
        ProviderCapabilities(text=True, vision=True),
        error=ProviderUnavailableError("primary unavailable", provider_id="vision-primary"),
    )
    fallback = CatalogProvider("text-fallback", ProviderCapabilities(text=True))
    registry = ProviderRegistry()
    registry.register(primary)
    registry.register(fallback)
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        fallback_chain=("text-fallback/text-model",),
    ).approve()
    gateway = ModelGateway(registry, routing_policy=policy)

    with pytest.raises(UnsupportedCapabilityError, match="vision"):
        await gateway.complete(request("vision-primary/vision-model", media_message()))

    assert len(primary.requests) == 1
    assert fallback.requests == []


async def test_catalog_listing_is_bounded_and_reuses_one_discovery() -> None:
    models = tuple(
        catalog_entry(f"model-{index}", capabilities=ProviderCapabilities(text=True))
        for index in range(5)
    )
    provider = CatalogProvider(PROVIDER, ProviderCapabilities(text=True), models)
    gateway = gateway_for(provider)

    first = await gateway.list_models(PROVIDER, limit=2)
    second = await gateway.list_models(PROVIDER, limit=2, cursor=first.next_cursor)
    third = await gateway.list_models(PROVIDER, limit=2, cursor=second.next_cursor)

    assert [len(page.models) for page in (first, second, third)] == [2, 2, 1]
    assert first.total == 5
    assert first.next_cursor == "2"
    assert second.next_cursor == "4"
    assert third.next_cursor is None
    assert [entry.model_id for entry in first.models] == ["model-0", "model-1"]
    assert provider.discovery_calls == 1


async def test_catalog_listing_rejects_out_of_bounds_arguments() -> None:
    provider = CatalogProvider(
        PROVIDER,
        ProviderCapabilities(text=True),
        (catalog_entry("model-a", capabilities=ProviderCapabilities(text=True)),),
    )
    gateway = gateway_for(provider)

    for limit in (0, MAX_CATALOG_PAGE_SIZE + 1, -1):
        with pytest.raises(ValueError, match="limit"):
            await gateway.list_models(PROVIDER, limit=limit)
    for cursor in ("", "-1", "1.5", " 1"):
        with pytest.raises(ValueError, match="cursor"):
            await gateway.list_models(PROVIDER, cursor=cursor)
    assert provider.discovery_calls == 0


async def test_listing_unknown_provider_fails_with_typed_error() -> None:
    gateway = gateway_for(CatalogProvider(PROVIDER, ProviderCapabilities(text=True)))

    with pytest.raises(ProviderNotFoundError):
        await gateway.list_models("missing-provider")


ADAPTER_FACTORIES: tuple[tuple[str, Callable[[httpx.AsyncClient], ModelProvider]], ...] = (
    (
        "openai",
        lambda client: OpenAIAdapter(
            credential_reference="env://MEDIA_TEST_KEY",
            credential_manager=CredentialManager(environment={"MEDIA_TEST_KEY": "fixture"}),
            client=client,
        ),
    ),
    (
        "anthropic",
        lambda client: AnthropicAdapter(
            credential_reference="env://MEDIA_TEST_KEY",
            credential_manager=CredentialManager(environment={"MEDIA_TEST_KEY": "fixture"}),
            client=client,
        ),
    ),
    (
        "gemini",
        lambda client: GeminiAdapter(
            credential_reference="env://MEDIA_TEST_KEY",
            credential_manager=CredentialManager(environment={"MEDIA_TEST_KEY": "fixture"}),
            client=client,
        ),
    ),
    ("ollama", lambda client: OllamaAdapter(client=client)),
    (
        "openrouter",
        lambda client: OpenRouterAdapter(
            credential_reference="env://MEDIA_TEST_KEY",
            credential_manager=CredentialManager(environment={"MEDIA_TEST_KEY": "fixture"}),
            client=client,
        ),
    ),
    (
        "openai-compatible",
        lambda client: GenericOpenAICompatibleAdapter(
            "custom",
            "https://custom.example/v1",
            trusted_hosts=frozenset({"custom.example"}),
            credential_reference="env://MEDIA_TEST_KEY",
            credential_manager=CredentialManager(environment={"MEDIA_TEST_KEY": "fixture"}),
            client=client,
        ),
    ),
)


@pytest.mark.parametrize(("label", "build"), ADAPTER_FACTORIES)
async def test_builtin_text_only_adapters_deny_media_before_transport(
    label: str, build: Callable[[httpx.AsyncClient], ModelProvider]
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"unexpected": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = build(client)
        with pytest.raises(UnsupportedCapabilityError, match="media"):
            await adapter.complete(request("media-model", media_message()))

    assert calls == [], label


def test_catalog_entry_observed_time_is_timezone_aware() -> None:
    before = datetime.now(UTC)
    entry = catalog_entry("model-a", capabilities=ProviderCapabilities(text=True))
    after = datetime.now(UTC)

    assert entry.last_refreshed_at.tzinfo is not None
    # Inclusive bounds: a coarse clock (Windows) can return the same instant twice.
    assert before <= entry.last_refreshed_at <= after


async def test_catalog_media_flag_cannot_enable_an_incapable_adapter() -> None:
    provider = CatalogProvider(
        PROVIDER,
        ProviderCapabilities(text=True, vision=False),
        (catalog_entry(VISION_MODEL, capabilities=ProviderCapabilities(vision=True)),),
    )
    gateway = gateway_for(provider)
    await gateway.list_models(PROVIDER)

    description = await gateway.describe(f"{PROVIDER}/{VISION_MODEL}")
    assert description.status(ModelCapability.VISION) is CapabilityStatus.UNSUPPORTED
    with pytest.raises(UnsupportedCapabilityError, match="vision"):
        await gateway.complete(request(f"{PROVIDER}/{VISION_MODEL}", media_message()))
    assert provider.requests == []
