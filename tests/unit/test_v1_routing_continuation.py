"""Deterministic cross-provider history reconstruction (dream_build 6.4-6.5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from yantra.core.lineage import (
    Classification,
    ConfigEpoch,
    DenialReason,
    Lineage,
    SourceKind,
)
from yantra.core.messages import (
    MediaRefContent,
    Message,
    MessageRole,
    StructuredDataContent,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.providers.base import ModelRequest
from yantra.routing.continuation import (
    ContinuationAuthority,
    ContinuationLineageError,
    ContinuationRepresentationError,
    build_cross_provider_history,
)

REQUEST_ID = UUID("b3d9f0b4-2f8e-4f0b-9a5a-0d5c1c9c8a11")
OWNER = UUID("123e4567-e89b-12d3-a456-426614174000")
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
EXPIRES = NOW + timedelta(hours=2)
DIGEST = "c" * 64


def _lineage(**overrides: object) -> Lineage:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "account_id": "account-one",
        "source_kind": SourceKind.ACCOUNT,
        "source_ref": "document-1",
        "source_version": "v1",
        "classification": Classification.PUBLIC,
        "purposes": ("chat",),
        "destinations": ("beta",),
        "provider_policy_version": 7,
        "expires_at": EXPIRES,
        "deletion_dependency_ids": (),
        "content_digest": None,
    }
    values.update(overrides)
    return Lineage.model_validate(values)


def _epoch(**overrides: object) -> ConfigEpoch:
    values: dict[str, object] = {
        "version": 4,
        "schema_version": 1,
        "preference_digest": DIGEST,
        "policy_version": 7,
        "grant_version": 2,
        "resource_ceiling_version": 3,
    }
    values.update(overrides)
    return ConfigEpoch.model_validate(values)


def _authority(**overrides: object) -> ContinuationAuthority:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "current_provider_policy_version": 7,
        "purpose": "chat",
        "destination": "beta",
        "snapshot": _epoch(),
        "current": _epoch(),
        "now": NOW,
        "sources": {"alpha": _lineage()},
    }
    values.update(overrides)
    return ContinuationAuthority.model_validate(values)


def _request(*messages: Message) -> ModelRequest:
    return ModelRequest(request_id=REQUEST_ID, model_id="alpha-large", messages=messages)


def _assistant_work_turn() -> tuple[Message, ...]:
    """One assistant turn proposing two tools, each with a committed observation."""

    return (
        Message(role=MessageRole.SYSTEM, content=(TextContent(text="be terse"),)),
        Message(role=MessageRole.USER, content=(TextContent(text="check both"),)),
        Message(
            role=MessageRole.ASSISTANT,
            content=(TextContent(text="running both"),),
            tool_calls=(
                ToolCall(call_id="call-a", name="lookup", arguments={"key": "a"}),
                ToolCall(call_id="call-b", name="lookup", arguments={"key": "b"}),
            ),
        ),
        Message(
            role=MessageRole.TOOL,
            tool_result=ToolResult(call_id="call-a", name="lookup", result={"value": 1}),
        ),
        Message(
            role=MessageRole.TOOL,
            tool_result=ToolResult(call_id="call-b", name="lookup", result={"value": 2}),
        ),
        Message(role=MessageRole.ASSISTANT, content=(TextContent(text="both done"),)),
    )


def _build(request: ModelRequest, authority: ContinuationAuthority | None = None) -> ModelRequest:
    return build_cross_provider_history(
        request,
        source_provider_id="alpha",
        destination_provider_id="beta",
        authority=authority,
    )


def test_multi_tool_turn_preserves_request_identity_order_and_results() -> None:
    original = _request(*_assistant_work_turn())

    rebuilt = _build(original, _authority())

    assert rebuilt.request_id == REQUEST_ID
    assert tuple(message.message_id for message in rebuilt.messages) == tuple(
        message.message_id for message in original.messages
    )
    assert tuple(message.role for message in rebuilt.messages) == tuple(
        message.role for message in original.messages
    )
    assert rebuilt.messages[2].tool_calls == original.messages[2].tool_calls
    assert rebuilt.messages[3].tool_result == ToolResult(
        call_id="call-a", name="lookup", result={"value": 1}
    )
    assert rebuilt.messages[4].tool_result == ToolResult(
        call_id="call-b", name="lookup", result={"value": 2}
    )
    assert rebuilt.messages[5].content == (TextContent(text="both done"),)
    assert rebuilt.model_id == original.model_id


def test_private_extensions_and_vendor_options_are_removed() -> None:
    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=(TextContent(text="answer"),),
        provider_extensions={"alpha.chat": {"reasoning_content": "private", "signature": "sig"}},
    )
    original = _request(assistant)
    original = original.model_copy(update={"provider_options": {"alpha": {"temperature": 1}}})

    rebuilt = _build(original)

    assert rebuilt.provider_options == {}
    assert rebuilt.messages[0].provider_extensions == {}
    assert rebuilt.messages[0].content == (TextContent(text="answer"),)


def test_orphan_tool_result_is_rejected() -> None:
    request = _request(
        Message(
            role=MessageRole.TOOL,
            tool_result=ToolResult(call_id="missing", name="lookup", result="ok"),
        )
    )

    with pytest.raises(ContinuationRepresentationError, match="orphan"):
        _build(request)


def test_duplicate_tool_call_ids_are_rejected() -> None:
    duplicate = Message(
        role=MessageRole.ASSISTANT,
        content=(TextContent(text="again"),),
        tool_calls=(ToolCall(call_id="call-a", name="lookup", arguments={}),),
    )
    proposal = Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id="call-a", name="lookup", arguments={}),),
    )
    committed = Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id="call-a", name="lookup", result={"ok": True}),
    )
    request = _request(proposal, committed, duplicate)

    with pytest.raises(ContinuationRepresentationError, match="duplicate"):
        _build(request)


def test_unresolved_tool_proposal_is_rejected() -> None:
    request = _request(
        Message(
            role=MessageRole.ASSISTANT,
            tool_calls=(ToolCall(call_id="call-a", name="lookup", arguments={}),),
        )
    )

    with pytest.raises(ContinuationRepresentationError, match="unresolved"):
        _build(request)


def test_mismatched_tool_result_name_is_rejected() -> None:
    request = _request(
        Message(
            role=MessageRole.ASSISTANT,
            tool_calls=(ToolCall(call_id="call-a", name="lookup", arguments={}),),
        ),
        Message(
            role=MessageRole.TOOL,
            tool_result=ToolResult(call_id="call-a", name="delete", result="ok"),
        ),
    )

    with pytest.raises(ContinuationRepresentationError, match="name"):
        _build(request)


def test_reasoning_only_assistant_message_is_refused() -> None:
    reasoning_only = Message(
        role=MessageRole.ASSISTANT,
        provider_extensions={"alpha.chat": {"reasoning_content": "hidden chain"}},
    )
    request = _request(
        Message(role=MessageRole.USER, content=(TextContent(text="go"),)),
        reasoning_only,
    )

    with pytest.raises(ContinuationRepresentationError, match="reasoning-only"):
        _build(request)


def test_non_text_content_is_rejected_until_a_translation_supports_it() -> None:
    request = _request(
        Message(
            role=MessageRole.USER,
            content=(StructuredDataContent(data={"a": 1}),),
        )
    )
    with pytest.raises(ContinuationRepresentationError):
        _build(request)

    media = _request(
        Message(
            role=MessageRole.USER,
            content=(MediaRefContent(reference="blob-1", media_type="image/png", size_bytes=10),),
        )
    )
    with pytest.raises(ContinuationRepresentationError):
        _build(media)


def test_same_provider_is_not_a_cross_provider_continuation() -> None:
    request = _request(Message(role=MessageRole.USER, content=(TextContent(text="hi"),)))

    with pytest.raises(ContinuationRepresentationError, match="distinct"):
        build_cross_provider_history(
            request, source_provider_id="alpha", destination_provider_id="alpha"
        )


def test_exact_trusted_lineage_allows_the_continuation() -> None:
    request = _request(*_assistant_work_turn())

    rebuilt = _build(request, _authority())

    assert len(rebuilt.messages) == len(request.messages)


def test_prohibited_lineage_destination_denies_forwarding() -> None:
    authority = _authority(sources={"alpha": _lineage(destinations=("local",))})

    request = _request(Message(role=MessageRole.USER, content=(TextContent(text="hi"),)))

    with pytest.raises(ContinuationLineageError) as denied:
        _build(request, authority)

    assert denied.value.reasons == (DenialReason.DESTINATION_NOT_PERMITTED,)


def test_stale_epoch_denies_forwarding_even_with_permitted_destination() -> None:
    authority = _authority(current=_epoch(version=3))

    request = _request(Message(role=MessageRole.USER, content=(TextContent(text="hi"),)))

    with pytest.raises(ContinuationLineageError) as denied:
        _build(request, authority)

    assert denied.value.reasons == (DenialReason.STALE_AUTHORIZATION,)


def test_configured_authority_must_cover_the_forwarding_source() -> None:
    authority = _authority(sources={"beta": _lineage()})

    request = _request(Message(role=MessageRole.USER, content=(TextContent(text="hi"),)))

    with pytest.raises(ContinuationLineageError) as denied:
        _build(request, authority)

    assert denied.value.reasons == (DenialReason.UNKNOWN_PROVENANCE,)


def test_authority_for_a_different_provider_cannot_be_reused() -> None:
    authority = _authority(
        destination="gamma", sources={"alpha": _lineage(destinations=("gamma",))}
    )
    request = _request(Message(role=MessageRole.USER, content=(TextContent(text="question"),)))
    with pytest.raises(ContinuationLineageError) as denied:
        _build(request, authority)
    assert denied.value.reasons == (DenialReason.DESTINATION_NOT_PERMITTED,)


def test_tool_history_requires_trusted_source_lineage() -> None:
    with pytest.raises(ContinuationLineageError) as denied:
        _build(_request(*_assistant_work_turn()))
    assert denied.value.reasons == (DenialReason.UNKNOWN_PROVENANCE,)


def test_proposal_results_cannot_cross_an_intervening_turn() -> None:
    system, prompt, proposal, first, second, final = _assistant_work_turn()
    with pytest.raises(ContinuationRepresentationError, match="unresolved tool proposals"):
        _build(_request(system, prompt, proposal, first, final, second), _authority())
