"""Harness providers: unknown capability assumptions, streaming parity and errors."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any, cast

import httpx
import pytest
from pydantic import SecretStr

from yantra.app.providers import build_registry
from yantra.app.session import _default_gateway
from yantra.app.settings import Settings
from yantra.core.contracts import ModelCapability, ProviderCapabilities, TokenUsage
from yantra.core.errors import (
    ProviderAuthenticationError,
    ProviderAuthorizationError,
    ProviderInvalidRequestError,
    ProviderRateLimitError,
    ProviderUnavailableError,
    UnsupportedCapabilityError,
)
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall, ToolResult
from yantra.core.tools_schema import ProviderToolSchema
from yantra.providers.adapters.anthropic import AnthropicAdapter
from yantra.providers.adapters.gemini import GeminiAdapter
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.adapters.openai import OpenAIAdapter
from yantra.providers.adapters.opencode import OpenCodeGoAdapter, OpenCodeZenAdapter
from yantra.providers.base import (
    FinishReason,
    GenerationSettings,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
)
from yantra.providers.catalog import ModelCatalogEntry
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.providers.retries import RetryPolicy
from yantra.routing.policy import ModelRoutingPolicy
from yantra.security.credentials import CredentialManager

MODEL = "demo-model"
TOOL = ProviderToolSchema(
    name="demo.echo",
    description="Echo text",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    },
)
ASSUME = frozenset({ModelCapability.TOOL_CALLING, ModelCapability.STREAMING})


def user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def model_request(
    *,
    model: str = MODEL,
    tools: tuple[ProviderToolSchema, ...] = (TOOL,),
    timeout_seconds: float = 30.0,
) -> ModelRequest:
    return ModelRequest(
        model_id=model,
        messages=(user_message(),),
        tools=tools,
        required_capabilities=(frozenset({ModelCapability.TOOL_CALLING}) if tools else frozenset()),
        generation=GenerationSettings(max_output_tokens=32),
        timeout_seconds=timeout_seconds,
        estimated_input_tokens=4,
    )


def client(base_url: str, handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url=base_url, follow_redirects=False
    )


def sse(*payloads: object) -> bytes:
    return b"".join(
        f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode() for payload in payloads
    )


def registry_with(adapter: object, *, is_local: bool = True) -> ProviderRegistry:
    registry = ProviderRegistry()
    registry.register(adapter, is_local=is_local)
    return registry


def gateway_for(
    adapter: object,
    *,
    assume: frozenset[ModelCapability] = ASSUME,
    policy: ModelRoutingPolicy | None = None,
    retry_policy: RetryPolicy | None = None,
) -> ModelGateway:
    return ModelGateway(
        registry_with(adapter),
        routing_policy=policy or ModelRoutingPolicy(),
        retry_policy=retry_policy,
        assume_unknown_capabilities=assume,
    )


class UnknownCapabilityProvider:
    provider_id = "unknown-caps"

    def __init__(
        self,
        capabilities: ProviderCapabilities,
        *,
        responses: Sequence[ModelResponse | Exception] = (),
        models: Sequence[ModelCatalogEntry] = (),
        stream_events: Sequence[ModelStreamEvent | Exception] = (),
    ) -> None:
        self.capabilities = capabilities
        self._responses = list(responses)
        self._models = tuple(models)
        self._stream_events = list(stream_events)
        self.requests: list[ModelRequest] = []
        self.complete_calls = 0
        self.stream_calls = 0

    async def list_models(self) -> tuple[ModelCatalogEntry, ...]:
        return self._models

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.complete_calls += 1
        self.requests.append(request)
        outcome = self._responses.pop(0) if self._responses else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="ok"),),
                provider_extensions={"unknown-caps.chat": {"reasoning_content": "secret"}},
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=2, output_tokens=1, total_tokens=3),
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        self.stream_calls += 1
        self.requests.append(request)
        for outcome in self._stream_events:
            if isinstance(outcome, Exception):
                raise outcome
            yield outcome


def test_default_gateway_assumes_unknown_tools_and_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = UnknownCapabilityProvider(ProviderCapabilities(text=True))
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)
    monkeypatch.setattr("yantra.app.providers.build_registry", lambda _settings: registry)
    gateway = _default_gateway(Settings(model="unknown-caps/demo-model"), "unknown-caps/demo-model")
    assert ModelCapability.TOOL_CALLING in gateway.assume_unknown_capabilities
    assert ModelCapability.STREAMING in gateway.assume_unknown_capabilities
    assert gateway.retry_policy.max_attempts == 4
    assert gateway.routing_policy.optional_routing_approved is True


@pytest.mark.asyncio
async def test_adapter_own_capability_check_defers_to_gateway() -> None:
    base = model_request()
    response = MockProvider.text_response(base, "ok", provider_id="mock-unknown", usage=None)
    adapter = MockProvider(
        [response],
        provider_id="mock-unknown",
        capabilities=ProviderCapabilities(text=True),
    )
    gateway = gateway_for(adapter)
    result = await gateway.complete(base, model="mock-unknown/demo-model")
    assert result.response.message.content[0].kind == "text"
    assert result.response.message.content[0].text == "ok"
    assert adapter.requests[0].required_capabilities == frozenset()


@pytest.mark.asyncio
async def test_unknown_capabilities_are_rejected_by_default() -> None:
    adapter = UnknownCapabilityProvider(ProviderCapabilities(text=True))
    gateway = gateway_for(adapter, assume=frozenset())
    with pytest.raises(UnsupportedCapabilityError, match="tool_calling"):
        await gateway.complete(model_request(), model="unknown-caps/demo-model")
    assert adapter.complete_calls == 0


@pytest.mark.asyncio
async def test_unknown_capabilities_can_be_assumed_for_tools() -> None:
    adapter = UnknownCapabilityProvider(ProviderCapabilities(text=True))
    gateway = gateway_for(adapter)
    result = await gateway.complete(model_request(), model="unknown-caps/demo-model")
    assert result.response.message.content[0].text == "ok"
    assert adapter.complete_calls == 1
    # The adapter receives the request without the gateway-assumed requirement.
    assert ModelCapability.TOOL_CALLING not in adapter.requests[0].required_capabilities
    assert adapter.requests[0].tools == (TOOL,)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_false_from", ["adapter", "catalog"])
async def test_explicit_false_still_refuses_under_assumption(explicit_false_from: str) -> None:
    adapter_caps = ProviderCapabilities(
        text=True, tool_calling=False if explicit_false_from == "adapter" else None
    )
    models = (
        ModelCatalogEntry(
            provider_id="unknown-caps",
            model_id=MODEL,
            capabilities=ProviderCapabilities(
                text=True, tool_calling=False if explicit_false_from == "catalog" else None
            ),
        ),
    )
    adapter = UnknownCapabilityProvider(adapter_caps, models=models)
    gateway = gateway_for(adapter)
    await gateway.catalog.list_models("unknown-caps")
    with pytest.raises(UnsupportedCapabilityError, match=MODEL) as raised:
        await gateway.complete(model_request(), model="unknown-caps/demo-model")
    assert "tool_calling" in raised.value.message
    assert adapter.complete_calls == 0


@pytest.mark.asyncio
async def test_explicit_false_adapter_still_refuses_assumed_streaming() -> None:
    adapter = UnknownCapabilityProvider(ProviderCapabilities(text=True, streaming=False))
    gateway = gateway_for(adapter)
    with pytest.raises(UnsupportedCapabilityError, match="streaming"):
        [
            event
            async for event in gateway.stream(
                model_request(tools=()), model="unknown-caps/demo-model"
            )
        ]


@pytest.mark.asyncio
async def test_automatic_selection_accepts_unknown_required_capability() -> None:
    entry = ModelCatalogEntry(
        provider_id="unknown-caps",
        model_id=MODEL,
        capabilities=ProviderCapabilities(text=True),
    )
    adapter = UnknownCapabilityProvider(ProviderCapabilities(text=True), models=(entry,))
    policy = ModelRoutingPolicy(
        automatic_enabled=True,
        automatic_model_order=(f"unknown-caps/{MODEL}",),
    ).approve()
    gateway = gateway_for(adapter, policy=policy)
    result = await gateway.complete(model_request(), model="auto")
    assert result.selected_model == f"unknown-caps/{MODEL}"
    assert adapter.complete_calls == 1


@pytest.mark.asyncio
async def test_fallback_accepts_unknown_required_capability() -> None:
    primary = UnknownCapabilityProvider(
        ProviderCapabilities(text=True),
        responses=(ProviderUnavailableError("down", provider_id="unknown-caps"),),
    )
    fallback = UnknownCapabilityProvider(ProviderCapabilities(text=True))
    fallback.provider_id = "fallback-caps"
    registry = ProviderRegistry()
    registry.register(primary)
    registry.register(fallback)
    policy = ModelRoutingPolicy(
        fallback_enabled=True,
        fallback_chain=(f"fallback-caps/{MODEL}",),
    ).approve()
    gateway = ModelGateway(registry, routing_policy=policy, assume_unknown_capabilities=ASSUME)
    result = await gateway.complete(model_request(), model=f"unknown-caps/{MODEL}")
    assert result.selected_model == f"fallback-caps/{MODEL}"
    assert primary.complete_calls == 1
    assert fallback.complete_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_http_auth_errors_name_provider_and_env_var_never_key(status: int) -> None:
    secret = "super-secret-key-canary"
    env_name = "YANTRA_TEST_PROVIDER_KEY"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": secret}})

    http = client("https://api.anthropic.com/v1/", handler)
    adapter = AnthropicAdapter(
        credential_reference=f"env://{env_name}",
        credential_manager=CredentialManager(environment={env_name: secret}),
        client=http,
    )
    gateway = gateway_for(adapter, assume=ASSUME)
    expected = ProviderAuthenticationError if status == 401 else ProviderAuthorizationError
    try:
        with pytest.raises(expected) as raised:
            await gateway.complete(model_request(), model="anthropic/demo-model")
    finally:
        await http.aclose()
    message = raised.value.message
    assert "anthropic" in message
    assert env_name in message
    assert secret not in message
    assert secret not in str(raised.value)


@pytest.mark.asyncio
async def test_adapter_tool_rejection_names_model() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "tools are not supported"}})

    http = client("https://api.anthropic.com/v1/", handler)
    adapter = AnthropicAdapter(credential_reference=None, client=http)
    gateway = gateway_for(adapter)
    try:
        with pytest.raises(ProviderInvalidRequestError, match="demo-model") as raised:
            await gateway.complete(model_request(), model="anthropic/demo-model")
    finally:
        await http.aclose()
    assert "tool" in raised.value.message.lower()


def _stream_events() -> list[ModelStreamEvent]:
    return []


@pytest.mark.asyncio
async def test_stream_retries_rate_limit_before_first_event() -> None:
    request = model_request(tools=())
    scripted = ScriptedStreamProvider(
        [ProviderRateLimitError("throttled", provider_id="stream-test"), "ok"]
    )
    gateway = gateway_for(
        scripted,
        assume=frozenset(),
        policy=ModelRoutingPolicy(max_attempts_per_provider=4).approve(),
        retry_policy=RetryPolicy(max_attempts=4, base_delay_seconds=0, max_delay_seconds=0),
    )
    events = [event async for event in gateway.stream(request, model="stream-test/demo-model")]
    assert scripted.stream_calls == 2
    assert events[-1].event_type is ModelStreamEventType.RESPONSE_COMPLETED


@pytest.mark.asyncio
async def test_stream_exhausts_three_rate_limit_retries() -> None:
    request = model_request(tools=())
    scripted = ScriptedStreamProvider(
        [ProviderRateLimitError("throttled", provider_id="stream-test") for _ in range(4)]
    )
    gateway = gateway_for(
        scripted,
        assume=frozenset(),
        policy=ModelRoutingPolicy(max_attempts_per_provider=4).approve(),
        retry_policy=RetryPolicy(max_attempts=4, base_delay_seconds=0, max_delay_seconds=0),
    )
    with pytest.raises(ProviderRateLimitError):
        [event async for event in gateway.stream(request, model="stream-test/demo-model")]
    assert scripted.stream_calls == 4


@pytest.mark.asyncio
async def test_stream_retries_5xx_before_first_event_when_accepted_retry_approved() -> None:
    request = model_request(tools=())
    scripted = ScriptedStreamProvider(
        [
            ProviderUnavailableError(
                "HTTP 503", provider_id="stream-test", retryable=True, accepted=True
            ),
            "ok",
        ]
    )
    gateway = gateway_for(
        scripted,
        assume=frozenset(),
        policy=ModelRoutingPolicy(max_attempts_per_provider=4).approve(),
        retry_policy=RetryPolicy(
            max_attempts=4, base_delay_seconds=0, max_delay_seconds=0, retry_accepted=True
        ),
    )
    events = [event async for event in gateway.stream(request, model="stream-test/demo-model")]
    assert scripted.stream_calls == 2
    assert events[-1].event_type is ModelStreamEventType.RESPONSE_COMPLETED


@pytest.mark.asyncio
async def test_stream_never_retries_after_first_event_was_shown() -> None:
    request = model_request(tools=())

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield ModelStreamEvent(
            event_type=ModelStreamEventType.RESPONSE_STARTED,
            request_id=req.request_id,
            provider_id="stream-test",
            model_id=req.model_id,
        )
        raise ProviderUnavailableError(
            "HTTP 503", provider_id="stream-test", retryable=True, accepted=True
        )

    class FirstEventProvider(ScriptedStreamProvider):
        async def stream(self, req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
            self.stream_calls += 1
            async for item in script(req):
                yield item

    scripted = FirstEventProvider([])
    gateway = gateway_for(
        scripted,
        assume=frozenset(),
        policy=ModelRoutingPolicy(max_attempts_per_provider=4).approve(),
        retry_policy=RetryPolicy(
            max_attempts=4, base_delay_seconds=0, max_delay_seconds=0, retry_accepted=True
        ),
    )
    received: list[ModelStreamEvent] = []
    with pytest.raises(ProviderUnavailableError):
        async for item in gateway.stream(request, model="stream-test/demo-model"):
            received.append(item)
    assert scripted.stream_calls == 1
    assert [item.event_type for item in received] == [ModelStreamEventType.RESPONSE_STARTED]


class ScriptedStreamProvider:
    provider_id = "stream-test"
    capabilities = ProviderCapabilities(text=True, streaming=True, tool_calling=True)

    def __init__(self, outcomes: Sequence[str | ProviderUnavailableError | ProviderRateLimitError]):
        self._outcomes = list(outcomes)
        self.stream_calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("complete must not be called for a streaming provider")

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        self.stream_calls += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        async for item in _ok_events(request, self.provider_id):
            yield item


async def _ok_events(request: ModelRequest, provider_id: str) -> AsyncIterator[ModelStreamEvent]:
    yield ModelStreamEvent(
        event_type=ModelStreamEventType.RESPONSE_STARTED,
        request_id=request.request_id,
        provider_id=provider_id,
        model_id=request.model_id,
    )
    yield ModelStreamEvent(
        event_type=ModelStreamEventType.RESPONSE_COMPLETED,
        request_id=request.request_id,
        provider_id=provider_id,
        model_id=request.model_id,
        finish_reason=FinishReason.STOP,
    )


def _recorded_tool_result(call: ToolCall) -> Message:
    return Message(
        role=MessageRole.TOOL,
        tool_result=ToolResult(call_id=call.call_id, name=call.name, result={"ok": True}),
    )


async def assert_streaming_parity(
    adapter: object,
    *,
    model_ref: str,
    base_request: ModelRequest,
    captured: list[dict[str, Any]],
) -> tuple[ModelResponse, ModelResponse]:
    assert isinstance(
        adapter,
        (
            AnthropicAdapter,
            OpenAIAdapter,
            GeminiAdapter,
            OllamaAdapter,
            OpenCodeZenAdapter,
            OpenCodeGoAdapter,
        ),
    )
    complete_response = await adapter.complete(base_request)
    gateway = gateway_for(adapter)
    texts: list[str] = []
    reasonings: list[str] = []

    async def on_text(text: str) -> None:
        texts.append(text)

    async def on_reasoning(text: str) -> None:
        reasonings.append(text)

    streamed = await gateway.generate_streaming(
        model=model_ref,
        messages=base_request.messages,
        tools=base_request.tools,
        generation=base_request.generation,
        on_text=on_text,
        on_reasoning=on_reasoning,
    )
    stream_response = streamed.response
    assert stream_response.message.content == complete_response.message.content
    assert stream_response.message.tool_calls == complete_response.message.tool_calls
    assert (
        stream_response.message.provider_extensions == complete_response.message.provider_extensions
    )
    assert stream_response.finish_reason == complete_response.finish_reason
    assert stream_response.usage == complete_response.usage
    assert stream_response.model_id == complete_response.model_id
    assert "".join(texts) == "".join(
        block.text for block in complete_response.message.content if isinstance(block, TextContent)
    )
    assert "".join(reasonings) == "hidden"

    complete_next = base_request.model_copy(
        update={
            "messages": (
                *base_request.messages,
                complete_response.message,
                *tuple(
                    _recorded_tool_result(call) for call in complete_response.message.tool_calls
                ),
            )
        }
    )
    stream_next = base_request.model_copy(
        update={
            "messages": (
                *base_request.messages,
                stream_response.message,
                *tuple(_recorded_tool_result(call) for call in stream_response.message.tool_calls),
            )
        }
    )
    captured.clear()
    await adapter.complete(complete_next)
    await adapter.complete(stream_next)
    assert len(captured) == 2
    assert captured[0] == captured[1]
    return complete_response, stream_response


def _anthropic_records() -> tuple[dict[str, Any], bytes]:
    complete: dict[str, Any] = {
        "id": "msg-1",
        "model": "claude-test",
        "content": [
            {"type": "thinking", "thinking": "hidden", "signature": "sig-1"},
            {"type": "text", "text": "hello"},
            {"type": "tool_use", "id": "toolu-1", "name": "demo.echo", "input": {"text": "one"}},
            {"type": "tool_use", "id": "toolu-2", "name": "demo.echo", "input": {"text": "two"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 4, "output_tokens": 3, "cache_read_input_tokens": 1},
    }
    events = [
        {
            "type": "message_start",
            "message": {
                "model": "claude-test",
                "usage": {"input_tokens": 4, "output_tokens": 0, "cache_read_input_tokens": 1},
            },
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "hidden"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig-1"},
        },
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "text_delta", "text": "hello"},
        },
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "toolu-1", "name": "demo.echo"},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"text":"one"}'},
        },
        {
            "type": "content_block_start",
            "index": 3,
            "content_block": {"type": "tool_use", "id": "toolu-2", "name": "demo.echo"},
        },
        {
            "type": "content_block_delta",
            "index": 3,
            "delta": {"type": "input_json_delta", "partial_json": '{"text":"two"}'},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 3},
        },
        {"type": "message_stop"},
    ]
    return complete, sse(*events)


@pytest.mark.asyncio
async def test_anthropic_stream_matches_complete_message() -> None:
    complete, stream_body = _anthropic_records()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(cast(dict[str, Any], json.loads(request.content)))
        if captured[-1].get("stream") is True:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=stream_body
            )
        return httpx.Response(200, json=complete)

    http = client("https://api.anthropic.com/v1/", handler)
    adapter = AnthropicAdapter(credential_reference=None, client=http)
    try:
        await assert_streaming_parity(
            adapter,
            model_ref="anthropic/claude-test",
            base_request=model_request(model="claude-test"),
            captured=captured,
        )
    finally:
        await http.aclose()


def _openai_records() -> tuple[dict[str, Any], bytes]:
    complete: dict[str, Any] = {
        "id": "resp-1",
        "model": "gpt-test",
        "status": "completed",
        "output": [
            {
                "type": "reasoning",
                "id": "rs-1",
                "summary": [{"type": "summary_text", "text": "hidden"}],
                "encrypted_content": "enc-1",
            },
            {
                "type": "message",
                "content": [{"type": "output_text", "text": "hello"}],
            },
            {
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-1",
                "name": "demo.echo",
                "arguments": '{"text":"one"}',
            },
            {
                "type": "function_call",
                "id": "fc-2",
                "call_id": "call-2",
                "name": "demo.echo",
                "arguments": '{"text":"two"}',
            },
        ],
        "usage": {
            "input_tokens": 4,
            "output_tokens": 3,
            "total_tokens": 7,
            "input_tokens_details": {"cached_tokens": 1},
        },
    }
    events = [
        {"type": "response.created", "response": {"id": "resp-1", "model": "gpt-test"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "type": "reasoning",
                "id": "rs-1",
                "summary": [{"type": "summary_text", "text": "hidden"}],
                "encrypted_content": "enc-1",
            },
        },
        {"type": "response.reasoning_summary_text.delta", "item_id": "rs-1", "delta": "hidden"},
        {"type": "response.output_text.delta", "delta": "hel"},
        {"type": "response.output_text.delta", "delta": "lo"},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-1",
                "name": "demo.echo",
                "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc-1",
            "delta": '{"text":"one"}',
        },
        {
            "type": "response.output_item.added",
            "output_index": 2,
            "item": {
                "type": "function_call",
                "id": "fc-2",
                "call_id": "call-2",
                "name": "demo.echo",
                "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc-2",
            "delta": '{"text":"two"}',
        },
        {"type": "response.completed", "response": complete},
    ]
    return complete, sse(*events)


@pytest.mark.asyncio
async def test_openai_responses_stream_matches_complete_message() -> None:
    complete, stream_body = _openai_records()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(cast(dict[str, Any], json.loads(request.content)))
        if captured[-1].get("stream") is True:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=stream_body
            )
        return httpx.Response(200, json=complete)

    http = client("https://api.openai.com/v1/", handler)
    adapter = OpenAIAdapter(credential_reference=None, client=http)
    try:
        await assert_streaming_parity(
            adapter,
            model_ref="openai/gpt-test",
            base_request=model_request(model="gpt-test"),
            captured=captured,
        )
    finally:
        await http.aclose()


def _gemini_records() -> tuple[dict[str, Any], bytes]:
    complete: dict[str, Any] = {
        "modelVersion": "gemini-test",
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "hidden", "thought": True, "thoughtSignature": "sig-g"},
                        {"text": "hello"},
                        {
                            "functionCall": {
                                "id": "call-g1",
                                "name": "demo.echo",
                                "args": {"text": "one"},
                            }
                        },
                        {
                            "functionCall": {
                                "id": "call-g2",
                                "name": "demo.echo",
                                "args": {"text": "two"},
                            }
                        },
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 4,
            "candidatesTokenCount": 3,
            "totalTokenCount": 7,
        },
    }
    frames = [
        {
            "modelVersion": "gemini-test",
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "hid", "thought": True, "thoughtSignature": "sig-g"},
                            {"text": "hel"},
                        ]
                    }
                }
            ],
        },
        {
            "modelVersion": "gemini-test",
            "candidates": [
                {"content": {"parts": [{"text": "den", "thought": True}, {"text": "lo"}]}}
            ],
        },
        {
            "modelVersion": "gemini-test",
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {
                                    "id": "call-g1",
                                    "name": "demo.echo",
                                    "args": {"text": "one"},
                                }
                            },
                            {
                                "functionCall": {
                                    "id": "call-g2",
                                    "name": "demo.echo",
                                    "args": {"text": "two"},
                                }
                            },
                        ]
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 4,
                "candidatesTokenCount": 3,
                "totalTokenCount": 7,
            },
        },
    ]
    return complete, sse(*frames)


@pytest.mark.asyncio
async def test_gemini_stream_matches_complete_message() -> None:
    complete, stream_body = _gemini_records()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(cast(dict[str, Any], json.loads(request.content)))
        if request.url.path.endswith(":streamGenerateContent"):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=stream_body
            )
        return httpx.Response(200, json=complete)

    http = client("https://generativelanguage.googleapis.com/v1beta/", handler)
    adapter = GeminiAdapter(
        credential_reference="env://GEMINI_TEST_KEY",
        credential_manager=CredentialManager(environment={"GEMINI_TEST_KEY": "gemini-key"}),
        client=http,
    )
    try:
        await assert_streaming_parity(
            adapter,
            model_ref="gemini/gemini-test",
            base_request=model_request(model="gemini-test"),
            captured=captured,
        )
    finally:
        await http.aclose()


def _ollama_records() -> tuple[dict[str, Any], bytes]:
    complete: dict[str, Any] = {
        "model": "llama-test",
        "message": {
            "role": "assistant",
            "content": "hello",
            "thinking": "hidden",
            "tool_calls": [
                {
                    "id": "call-o1",
                    "function": {"name": "demo.echo", "arguments": {"text": "one"}},
                },
                {
                    "id": "call-o2",
                    "function": {"name": "demo.echo", "arguments": {"text": "two"}},
                },
            ],
        },
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 4,
        "eval_count": 3,
    }
    lines = [
        {
            "model": "llama-test",
            "message": {"role": "assistant", "content": "hel", "thinking": "hid"},
            "done": False,
        },
        {
            "model": "llama-test",
            "message": {
                "role": "assistant",
                "content": "lo",
                "thinking": "den",
                "tool_calls": [
                    {
                        "id": "call-o1",
                        "function": {"name": "demo.echo", "arguments": {"text": "one"}},
                    },
                    {
                        "id": "call-o2",
                        "function": {"name": "demo.echo", "arguments": {"text": "two"}},
                    },
                ],
            },
            "done": False,
        },
        {
            "model": "llama-test",
            "message": {"role": "assistant", "content": ""},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 4,
            "eval_count": 3,
        },
    ]
    body = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines).encode()
    return complete, body


@pytest.mark.asyncio
async def test_ollama_stream_matches_complete_message() -> None:
    complete, stream_body = _ollama_records()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(cast(dict[str, Any], json.loads(request.content)))
        if captured[-1].get("stream") is True:
            return httpx.Response(200, content=stream_body)
        return httpx.Response(200, json=complete)

    http = client("http://127.0.0.1:11434/", handler)
    adapter = OllamaAdapter(client=http)
    try:
        await assert_streaming_parity(
            adapter,
            model_ref="ollama/llama-test",
            base_request=model_request(model="llama-test"),
            captured=captured,
        )
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_opencode_zen_stream_matches_complete_through_delegate() -> None:
    complete, stream_body = _anthropic_records()
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/zen/v1/messages"
        captured.append(cast(dict[str, Any], json.loads(request.content)))
        if captured[-1].get("stream") is True:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=stream_body
            )
        return httpx.Response(200, json=complete)

    http = client("https://opencode.ai/zen/v1/", handler)
    adapter = OpenCodeZenAdapter(
        credential_reference="env://OPENCODE_ZEN_API_KEY",
        credential_manager=CredentialManager(environment={"OPENCODE_ZEN_API_KEY": "zen-key"}),
        client=http,
    )
    try:
        await assert_streaming_parity(
            adapter,
            model_ref="opencode-zen/claude-test",
            base_request=model_request(model="claude-test"),
            captured=captured,
        )
    finally:
        await http.aclose()


def test_opencode_stream_equivalence_asks_delegate() -> None:
    adapter = OpenCodeZenAdapter(
        credential_reference=None,
        protocol_overrides={},
    )
    assert adapter.streams_equivalent_message("gpt-6-luna") is True
    assert adapter.streams_equivalent_message("claude-sonnet-5-5") is True
    assert adapter.streams_equivalent_message("gemini-3.8-flash") is True
    assert adapter.streams_equivalent_message("deepseek-v4.1-flash") is True
    assert adapter.streams_equivalent_message("future-model-protocol-unknown") is False
    assert adapter.streams_equivalent_message("jev-test") is False


@pytest.mark.asyncio
async def test_default_gateway_streams_tools_for_every_builtin_through_assumed_unknown() -> None:
    # build_registry constructs every built-in adapter; the gateway decision must accept
    # their undeclared (None) tool/streaming declarations without changing default callers.
    settings = Settings()
    registry = build_registry(settings)
    for provider_id in (
        "ollama",
        "openai",
        "anthropic",
        "gemini",
        "openrouter",
        "deepseek",
        "opencode-zen",
        "opencode-go",
    ):
        adapter = registry.get(provider_id).adapter
        declared = adapter.capabilities_for("some-model")
        assert declared.tool_calling is None
        if provider_id in {"opencode-zen", "opencode-go"}:
            assert declared.streaming is None


@pytest.mark.parametrize("streaming", [False, True])
async def test_opencode_go_gets_the_conversation_id_and_errors_name_the_provider_code(
    streaming: bool,
) -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-opencode-session"))
        return httpx.Response(
            400, json={"type": "error", "error": {"type": "MissingSessionID", "message": "no"}}
        )

    async def ignore(_text: str) -> None:
        return None

    registry = ProviderRegistry()
    http = client("https://opencode.ai/zen/go/v1/", handler)
    adapter = OpenCodeGoAdapter(credential_reference=None, client=http)
    registry.register(adapter)
    gateway = ModelGateway(
        registry,
        assume_unknown_capabilities=frozenset(
            {ModelCapability.TOOL_CALLING, ModelCapability.STREAMING}
        ),
        session_id="conversation-1",
    )
    messages = (Message(role=MessageRole.USER, content=(TextContent(text="hi"),)),)
    model = "opencode-go/deepseek-v4.1-flash"
    with (
        adapter.use_credential(SecretStr("test-key")),
        pytest.raises(ProviderInvalidRequestError) as caught,
    ):
        if streaming:
            await gateway.generate_streaming(
                model=model, messages=messages, tools=(TOOL,), on_text=ignore, on_reasoning=ignore
            )
        else:
            await gateway.generate(model=model, messages=messages, tools=(TOOL,))
    await http.aclose()
    assert seen == ["conversation-1"]
    assert "MissingSessionID" in caught.value.message
