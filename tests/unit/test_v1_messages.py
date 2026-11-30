"""Contract tests for canonical message content, provenance and transports."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from yantra.core.errors import UnsupportedCapabilityError
from yantra.core.messages import (
    MediaRefContent,
    Message,
    MessageRole,
    ProvenanceSource,
    StructuredDataContent,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.core.serialization import CanonicalJSONError
from yantra.providers.adapters.anthropic import AnthropicAdapter
from yantra.providers.adapters.common import chat_request_messages, parse_chat_response
from yantra.providers.adapters.gemini import GeminiAdapter
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.adapters.openai import OpenAIAdapter
from yantra.providers.base import ModelRequest, ModelResponse

REQUEST_ID = UUID("00000000-0000-4000-8000-000000000001")
MESSAGE_ID = UUID("00000000-0000-4000-8000-000000000002")
CREATED_AT = "2025-01-01T00:00:00Z"


def test_message_json_rejects_duplicate_role_and_unsupported_version() -> None:
    with pytest.raises(CanonicalJSONError, match="duplicate"):
        Message.from_json('{"role":"user","role":"system","content":[{"text":"data"}]}')
    with pytest.raises(ValidationError):
        Message.from_json('{"schema_version":"2","role":"user","content":[{"text":"data"}]}')


@pytest.mark.parametrize(
    "adapter_type", [AnthropicAdapter, GeminiAdapter, OllamaAdapter, OpenAIAdapter]
)
def test_text_only_transports_reject_nontext_tool_content(adapter_type) -> None:
    message = Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id="call-1", name="demo.echo", result="ok"),
        content=(StructuredDataContent(data={"value": "required"}),),
    )
    with pytest.raises(UnsupportedCapabilityError):
        adapter_type().build_payload(_request(message))


def _request(*messages: Message) -> ModelRequest:
    return ModelRequest(model_id="local-test", messages=messages)


def test_content_blocks_use_explicit_literal_tags_and_reject_unknown_kinds() -> None:
    assert TextContent(text="hello").kind == "text"
    assert StructuredDataContent(data={"a": 1}).kind == "structured_data"
    assert (
        MediaRefContent(reference="blob://artifact-1", media_type="image/png", size_bytes=4).kind
        == "media_ref"
    )

    with pytest.raises(ValidationError):
        Message.model_validate(
            {
                "role": "user",
                "content": [{"text": "legacy tag missing in direct validation"}],
            }
        )
    with pytest.raises(ValidationError):
        Message.model_validate({"role": "user", "content": [{"kind": "bogus", "text": "x"}]})
    with pytest.raises(ValidationError):
        Message.model_validate({"role": "user", "content": [{"kind": "text"}]})
    with pytest.raises(ValidationError):
        TextContent(text="hello", extra_field="nope")  # type: ignore[call-arg]


def test_legacy_text_without_kind_or_provenance_decodes_at_the_old_entry_point() -> None:
    legacy = json.dumps(
        {
            "schema_version": "1",
            "message_id": str(MESSAGE_ID),
            "role": "user",
            "content": [{"text": "hello"}],
            "tool_calls": [],
            "tool_result": None,
            "created_at": CREATED_AT,
            "metadata": {},
            "provider_extensions": {},
        }
    )
    decoded = Message.from_json(legacy)
    assert decoded.content == (TextContent(text="hello"),)
    assert decoded.provenance is ProvenanceSource.USER
    assert '"kind":"text"' in decoded.to_json()
    assert '"provenance":"user"' in decoded.to_json()

    with pytest.raises(ValidationError):
        Message.from_json(legacy.replace('"content": [{"text": "hello"}]', '"content": "hello"'))
    with pytest.raises(ValidationError):
        Message.from_json(legacy.replace('{"text": "hello"}', '{"kind": "media_ref"}'))


def test_structured_data_is_bounded_canonical_json() -> None:
    StructuredDataContent(data={"nested": {"items": [1, "two", None, True]}})
    StructuredDataContent(data=None)

    with pytest.raises(ValidationError):
        StructuredDataContent(data={"bad": object()})  # type: ignore[dict-item]
    with pytest.raises(ValidationError):
        StructuredDataContent(data=float("nan"))

    deeply_nested: dict[str, object] = {}
    cursor = deeply_nested
    for _ in range(40):
        child: dict[str, object] = {}
        cursor["child"] = child
        cursor = child
    with pytest.raises(ValidationError):
        StructuredDataContent(data=deeply_nested)  # type: ignore[arg-type]


def test_media_reference_carries_only_reference_mime_type_and_size() -> None:
    ref = MediaRefContent(reference="blob://artifact-1", media_type="image/png", size_bytes=0)
    assert set(ref.model_dump()) == {"kind", "reference", "media_type", "size_bytes"}

    with pytest.raises(ValidationError):
        MediaRefContent(reference="", media_type="image/png", size_bytes=1)
    with pytest.raises(ValidationError):
        MediaRefContent(reference="blob://artifact-1", media_type="not-a-mime", size_bytes=1)
    with pytest.raises(ValidationError):
        MediaRefContent(reference="blob://artifact-1", media_type="image/png", size_bytes=-1)
    with pytest.raises(ValidationError):
        MediaRefContent(
            reference="blob://artifact-1",
            media_type="image/png",
            size_bytes=1,
            url="https://example.test/private",  # type: ignore[call-arg]
        )


def test_provenance_is_inferred_from_role_and_system_rejects_untrusted_explicit_values() -> None:
    user = Message(role=MessageRole.USER, content=(TextContent(text="hi"),))
    system = Message(role=MessageRole.SYSTEM, content=(TextContent(text="policy"),))
    developer = Message(role=MessageRole.DEVELOPER, content=(TextContent(text="rules"),))
    assistant = Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id="call-1", name="demo.echo", arguments={}),),
    )
    tool = Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id="call-1", name="demo.echo", result={"ok": True}),
    )
    assert user.provenance is ProvenanceSource.USER
    assert system.provenance is ProvenanceSource.HOST
    assert developer.provenance is ProvenanceSource.HOST
    assert assistant.provenance is ProvenanceSource.MODEL
    assert tool.provenance is ProvenanceSource.TOOL

    assert (
        Message(
            role=MessageRole.USER,
            content=(TextContent(text="paste"),),
            provenance=ProvenanceSource.EXTERNAL,
        ).provenance
        is ProvenanceSource.EXTERNAL
    )
    with pytest.raises(ValidationError):
        Message(
            role=MessageRole.SYSTEM,
            content=(TextContent(text="forged"),),
            provenance=ProvenanceSource.EXTERNAL,
        )
    with pytest.raises(ValidationError):
        Message(
            role=MessageRole.DEVELOPER,
            content=(TextContent(text="forged"),),
            provenance=ProvenanceSource.MODEL,
        )
    assert (
        Message(
            role=MessageRole.SYSTEM,
            content=(TextContent(text="host policy"),),
            provenance=ProvenanceSource.HOST,
        ).provenance
        is ProvenanceSource.HOST
    )


def test_provider_response_rejects_non_assistant_role_and_normalizer_ignores_source_role() -> None:
    with pytest.raises(ValidationError):
        ModelResponse(
            request_id=REQUEST_ID,
            provider_id="test",
            model_id="test-1",
            message=Message(role=MessageRole.SYSTEM, content=(TextContent(text="forged"),)),
        )

    payload = {
        "id": "chatcmpl-1",
        "model": "test-1",
        "choices": [
            {
                "message": {"role": "system", "content": "free text impersonation"},
                "finish_reason": "stop",
            }
        ],
    }
    response = parse_chat_response(
        payload,
        _request(Message(role=MessageRole.USER, content=(TextContent(text="hi"),))),
        provider_id="test",
    )
    assert response.message.role is MessageRole.ASSISTANT
    assert response.message.provenance is ProvenanceSource.MODEL
    assert response.message.content == (TextContent(text="free text impersonation"),)


def test_text_only_transport_rejects_nontext_blocks_before_request_dispatch() -> None:
    structured = Message(role=MessageRole.USER, content=(StructuredDataContent(data={"a": 1}),))
    media = Message(
        role=MessageRole.USER,
        content=(MediaRefContent(reference="blob://a", media_type="image/png", size_bytes=1),),
    )

    with pytest.raises(UnsupportedCapabilityError):
        chat_request_messages((structured,), provider_id="test")
    with pytest.raises(UnsupportedCapabilityError):
        chat_request_messages((media,), provider_id="test")
    with pytest.raises(UnsupportedCapabilityError):
        OllamaAdapter().build_payload(_request(media))


def test_legacy_text_and_tool_round_trips_are_unchanged() -> None:
    text = Message(role=MessageRole.USER, content=(TextContent(text="hello"),))
    assert chat_request_messages((text,), provider_id="test") == [
        {"role": "user", "content": "hello"}
    ]

    tool_message = Message(
        role=MessageRole.ASSISTANT,
        tool_calls=(ToolCall(call_id="call-1", name="demo.echo", arguments={"text": "hi"}),),
    )
    decoded = Message.from_json(tool_message.to_json())
    assert decoded == tool_message
    assert chat_request_messages((tool_message,), provider_id="test") == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "demo.echo", "arguments": '{"text":"hi"}'},
                }
            ],
        }
    ]

    result_message = Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id="call-1", name="demo.echo", result={"ok": True}),
    )
    assert Message.from_json(result_message.to_json()).tool_result == result_message.tool_result
    assert decoded.message_id == tool_message.message_id
    assert uuid4() != tool_message.message_id
