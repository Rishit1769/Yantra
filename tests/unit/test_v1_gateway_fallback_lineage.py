"""Provider dispatch honors cross-provider reconstruction and source lineage."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.errors import ProviderUnavailableError, RoutingPolicyError
from yantra.core.lineage import Classification, ConfigEpoch, Lineage, SourceKind
from yantra.core.messages import Message, MessageRole, ProvenanceSource, TextContent
from yantra.providers.base import FinishReason, ModelRequest, ModelStreamEvent, ModelStreamEventType
from yantra.providers.gateway import ModelGateway
from yantra.providers.identifiers import ModelIdentifier
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.routing.continuation import ContinuationAuthority
from yantra.routing.policy import ModelRoutingPolicy


class DualProvider(MockProvider):
    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        response = await self.complete(request)
        for event_type in (
            ModelStreamEventType.RESPONSE_STARTED,
            ModelStreamEventType.RESPONSE_COMPLETED,
        ):
            yield ModelStreamEvent(
                event_type=event_type,
                request_id=request.request_id,
                model_id=request.model_id,
                provider_id=response.provider_id,
                finish_reason=FinishReason.STOP
                if event_type is ModelStreamEventType.RESPONSE_COMPLETED
                else None,
            )


def setup(
    request: ModelRequest, *, authorized_destination: str | None = None
) -> tuple[ModelGateway, DualProvider, DualProvider]:
    primary = DualProvider(
        [ProviderUnavailableError("offline", retryable=True)],
        provider_id="alpha",
        capabilities=ProviderCapabilities(streaming=True),
    )
    fallback = DualProvider(
        [MockProvider.text_response(request, "safe", provider_id="beta")],
        provider_id="beta",
        capabilities=ProviderCapabilities(streaming=True),
    )
    registry = ProviderRegistry()
    registry.register(primary)
    registry.register(fallback)
    policy = ModelRoutingPolicy(fallback_enabled=True, fallback_chain=("beta/model-b",)).approve()
    owner = uuid4()
    epoch = ConfigEpoch(
        version=1,
        schema_version=1,
        preference_digest="a" * 64,
        policy_version=1,
        grant_version=1,
        resource_ceiling_version=1,
    )

    def authority(forwarded: ModelRequest, target: ModelIdentifier) -> ContinuationAuthority:
        assert authorized_destination is not None
        assert forwarded.request_id == request.request_id
        assert target.reference == "beta/model-b"
        return ContinuationAuthority(
            owner_id=owner,
            current_provider_policy_version=1,
            purpose="chat",
            destination=target.provider_id,
            snapshot=epoch,
            current=epoch,
            now=datetime.now(UTC),
            sources={
                "alpha": Lineage(
                    owner_id=owner,
                    source_kind=SourceKind.LOCAL,
                    source_ref="initial",
                    source_version="1",
                    classification=Classification.USER_PRIVATE,
                    provider_policy_version=1,
                    purposes=("chat",),
                    destinations=(authorized_destination,),
                ),
            },
        )

    return (
        ModelGateway(
            registry,
            routing_policy=policy,
            fallback_authority=authority if authorized_destination is not None else None,
        ),
        primary,
        fallback,
    )


async def run(gateway: ModelGateway, request: ModelRequest, *, streaming: bool) -> None:
    if streaming:
        assert [event.provider_id async for event in gateway.stream(request)] == ["beta", "beta"]
    else:
        assert (await gateway.complete(request)).selected_model == "beta/model-b"


@pytest.mark.parametrize("streaming", [False, True])
async def test_forwarded_history_uses_allowed_lineage_and_strips_private_fields(
    streaming: bool,
) -> None:
    private = Message(
        role=MessageRole.ASSISTANT,
        content=(TextContent(text="previous reply"),),
        provider_extensions={"alpha.chat": {"signature": "synthetic-private"}},
        metadata={"private": "synthetic-private"},
    )
    question = Message(
        role=MessageRole.USER,
        content=(TextContent(text="follow-up"),),
        provenance=ProvenanceSource.EXTERNAL,
    )
    request = ModelRequest(
        model_id="alpha/model-a",
        messages=(private, question),
        provider_options={"vendor_setting": "synthetic-private"},
        metadata={"vendor_session": "synthetic-private"},
    )
    gateway, primary, fallback = setup(request, authorized_destination="beta")

    await run(gateway, request, streaming=streaming)

    assert len(primary.requests) == len(fallback.requests) == 1
    forwarded = fallback.requests[0]
    assert forwarded.messages[0].message_id == private.message_id
    assert forwarded.messages[0].content == private.content
    assert forwarded.messages[0].provider_extensions == forwarded.messages[0].metadata == {}
    assert forwarded.provider_options == forwarded.metadata == {}
    assert primary.requests[0].provider_options == request.provider_options


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("authorized_destination", [None, "alpha"])
async def test_disallowed_external_lineage_cannot_reach_fallback(
    streaming: bool, authorized_destination: str | None
) -> None:
    request = ModelRequest(
        model_id="alpha/model-a",
        messages=(
            Message(
                role=MessageRole.USER,
                provenance=ProvenanceSource.EXTERNAL,
                content=(TextContent(text="synthetic external observation"),),
            ),
        ),
    )
    gateway, primary, fallback = setup(request, authorized_destination=authorized_destination)

    with pytest.raises(RoutingPolicyError, match="lineage"):
        await run(gateway, request, streaming=streaming)

    assert len(primary.requests) == 1
    assert fallback.requests == ()
