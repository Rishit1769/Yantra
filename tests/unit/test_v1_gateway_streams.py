"""Gateway streaming lifecycle validation and provider terminal normalization (5.4-5.6)."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import ProviderProtocolError, ProviderTimeoutError, ProviderUnavailableError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.providers.adapters.gemini import GeminiAdapter
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from yantra.providers.base import (
    FinishReason,
    GenerationSettings,
    ModelRequest,
    ModelStreamEvent,
    ModelStreamEventType,
    ToolCallDelta,
)
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.providers.stream_validation import StreamValidationError, StreamViolation
from yantra.routing.policy import ModelRoutingPolicy

REQUEST_ID: UUID = uuid4()


def request(model: str = "test-model", *, request_id: UUID = REQUEST_ID) -> ModelRequest:
    return ModelRequest(
        request_id=request_id,
        model_id=model,
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
        generation=GenerationSettings(max_output_tokens=32),
    )


def event(
    event_type: ModelStreamEventType,
    model_request: ModelRequest,
    *,
    provider_id: str = "primary",
    request_id: UUID | None = None,
    model_id: str | None = None,
    text_delta: str | None = None,
    tool_call_delta: ToolCallDelta | None = None,
    usage: TokenUsage | None = None,
    finish_reason: FinishReason | None = None,
) -> ModelStreamEvent:
    return ModelStreamEvent(
        event_type=event_type,
        request_id=request_id or model_request.request_id,
        provider_id=provider_id,
        model_id=model_id or model_request.model_id,
        text_delta=text_delta,
        tool_call_delta=tool_call_delta,
        usage=usage,
        finish_reason=finish_reason,
    )


Script = Callable[[ModelRequest], AsyncIterator[ModelStreamEvent]]


class ScriptedStreamProvider:
    """Deterministic streaming adapter double; records lifecycle observations."""

    def __init__(self, provider_id: str, script: Script) -> None:
        self._provider_id = provider_id
        self._script = script
        self.stream_started = False
        self.stream_closed = False

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            tool_calling=True,
            token_usage=True,
            cancellation=True,
        )

    async def complete(self, _: ModelRequest) -> None:
        raise AssertionError("stream tests must not call complete")

    async def stream(self, model_request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        self.stream_started = True
        try:
            async for item in self._script(model_request):
                yield item
        finally:
            self.stream_closed = True


def gateway_for(*providers: ScriptedStreamProvider, policy: ModelRoutingPolicy | None = None):
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return ModelGateway(registry, routing_policy=policy or ModelRoutingPolicy())


async def collect(stream: AsyncIterator[ModelStreamEvent]) -> list[ModelStreamEvent]:
    return [item async for item in stream]


def usage() -> TokenUsage:
    return TokenUsage(input_tokens=2, output_tokens=1, total_tokens=3)


@pytest.mark.asyncio
async def test_gateway_stream_emits_validated_lifecycle_events() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="hel")
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="lo")
        yield event(ModelStreamEventType.USAGE, req, usage=usage())
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, finish_reason=FinishReason.STOP)

    provider = ScriptedStreamProvider("primary", script)
    events = await collect(gateway_for(provider).stream(model_request, model="primary/model-a"))

    assert [item.event_type for item in events] == [
        ModelStreamEventType.RESPONSE_STARTED,
        ModelStreamEventType.TEXT_DELTA,
        ModelStreamEventType.TEXT_DELTA,
        ModelStreamEventType.USAGE,
        ModelStreamEventType.RESPONSE_COMPLETED,
    ]
    assert "".join(item.text_delta or "" for item in events) == "hello"
    assert provider.stream_closed


@pytest.mark.asyncio
async def test_gateway_stream_rejects_foreign_request_identity() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.TEXT_DELTA, req, request_id=uuid4(), text_delta="x")

    provider = ScriptedStreamProvider("primary", script)
    with pytest.raises(StreamValidationError) as raised:
        await collect(gateway_for(provider).stream(model_request, model="primary/model-a"))

    assert raised.value.violation is StreamViolation.IDENTITY_MISMATCH


@pytest.mark.asyncio
async def test_gateway_stream_rejects_foreign_provider_identity() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="fallback")

    provider = ScriptedStreamProvider("primary", script)
    with pytest.raises(StreamValidationError) as raised:
        await collect(gateway_for(provider).stream(model_request, model="primary/model-a"))

    assert raised.value.violation is StreamViolation.IDENTITY_MISMATCH


@pytest.mark.asyncio
async def test_gateway_stream_preserves_partial_text_but_rejects_missing_terminal() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="partial")

    provider = ScriptedStreamProvider("primary", script)
    received: list[ModelStreamEvent] = []
    with pytest.raises(StreamValidationError) as raised:
        async for item in gateway_for(provider).stream(model_request, model="primary/model-a"):
            received.append(item)

    assert raised.value.violation is StreamViolation.MISSING_TERMINAL
    assert [item.event_type for item in received] == [
        ModelStreamEventType.RESPONSE_STARTED,
        ModelStreamEventType.TEXT_DELTA,
    ]
    assert received[-1].text_delta == "partial"


@pytest.mark.asyncio
async def test_gateway_stream_rejects_post_terminal_data() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.RESPONSE_COMPLETED, req, finish_reason=FinishReason.STOP)
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="late")

    provider = ScriptedStreamProvider("primary", script)
    with pytest.raises(StreamValidationError) as raised:
        await collect(gateway_for(provider).stream(model_request, model="primary/model-a"))

    assert raised.value.violation is StreamViolation.POST_TERMINAL_EVENT


@pytest.mark.asyncio
async def test_gateway_stream_accepts_complete_tool_call_proposal() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(
            ModelStreamEventType.TOOL_CALL_DELTA,
            req,
            tool_call_delta=ToolCallDelta(
                index=0, call_id="call-1", name_delta="lookup", arguments_delta='{"q":'
            ),
        )
        yield event(
            ModelStreamEventType.TOOL_CALL_DELTA,
            req,
            tool_call_delta=ToolCallDelta(index=0, arguments_delta='"yantra"}'),
        )
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED, req, finish_reason=FinishReason.TOOL_CALLS
        )

    provider = ScriptedStreamProvider("primary", script)
    events = await collect(gateway_for(provider).stream(model_request, model="primary/model-a"))

    assert events[-1].event_type is ModelStreamEventType.RESPONSE_COMPLETED
    assert events[-1].finish_reason is FinishReason.TOOL_CALLS


@pytest.mark.asyncio
async def test_gateway_stream_withholds_truncated_tool_call_completion() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(
            ModelStreamEventType.TOOL_CALL_DELTA,
            req,
            tool_call_delta=ToolCallDelta(
                index=0, call_id="call-1", name_delta="lookup", arguments_delta='{"q":'
            ),
        )
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED, req, finish_reason=FinishReason.TOOL_CALLS
        )

    provider = ScriptedStreamProvider("primary", script)
    received: list[ModelStreamEvent] = []
    with pytest.raises(StreamValidationError) as raised:
        async for item in gateway_for(provider).stream(model_request, model="primary/model-a"):
            received.append(item)

    assert raised.value.violation is StreamViolation.INVALID_TOOL_ARGUMENTS
    assert all(item.event_type is not ModelStreamEventType.RESPONSE_COMPLETED for item in received)


def fallback_policy() -> ModelRoutingPolicy:
    return ModelRoutingPolicy(
        fallback_enabled=True,
        approved_models=frozenset({"primary/model-a", "fallback/model-b"}),
        fallback_chain=("fallback/model-b",),
    ).approve()


@pytest.mark.asyncio
async def test_gateway_stream_fails_over_only_before_validated_output() -> None:
    model_request = request("model-a")

    async def failing(_: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        raise ProviderUnavailableError("offline", provider_id="primary", retryable=True)
        yield  # pragma: no cover - unreachable, keeps this an async generator

    async def healthy(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="fallback")
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            req,
            provider_id="fallback",
            model_id="model-b",
            finish_reason=FinishReason.STOP,
        )

    primary = ScriptedStreamProvider("primary", failing)
    fallback = ScriptedStreamProvider("fallback", healthy)
    events = await collect(
        gateway_for(primary, fallback, policy=fallback_policy()).stream(
            model_request, model="primary/model-a"
        )
    )

    assert [item.provider_id for item in events] == ["fallback", "fallback"]
    assert primary.stream_started
    assert primary.stream_closed
    assert fallback.stream_closed


@pytest.mark.asyncio
async def test_gateway_stream_does_not_fail_over_after_validated_output() -> None:
    model_request = request("model-a")

    async def failing(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="partial")
        raise ProviderUnavailableError("dropped", provider_id="primary", retryable=True)

    async def healthy(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="fallback")
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            req,
            provider_id="fallback",
            model_id="model-b",
            finish_reason=FinishReason.STOP,
        )

    primary = ScriptedStreamProvider("primary", failing)
    fallback = ScriptedStreamProvider("fallback", healthy)
    received: list[ModelStreamEvent] = []
    with pytest.raises(ProviderUnavailableError):
        async for item in gateway_for(primary, fallback, policy=fallback_policy()).stream(
            model_request, model="primary/model-a"
        ):
            received.append(item)

    assert [item.text_delta for item in received] == [None, "partial"]
    assert fallback.stream_started is False


@pytest.mark.asyncio
async def test_gateway_stream_denies_failover_on_ambiguous_acceptance() -> None:
    model_request = request("model-a")

    async def ambiguous(_: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        raise ProviderTimeoutError(
            "read timeout after submission", provider_id="primary", accepted=True
        )
        yield  # pragma: no cover - unreachable, keeps this an async generator

    async def healthy(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req, provider_id="fallback")
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            req,
            provider_id="fallback",
            model_id="model-b",
            finish_reason=FinishReason.STOP,
        )

    primary = ScriptedStreamProvider("primary", ambiguous)
    fallback = ScriptedStreamProvider("fallback", healthy)
    with pytest.raises(ProviderTimeoutError):
        await collect(
            gateway_for(primary, fallback, policy=fallback_policy()).stream(
                model_request, model="primary/model-a"
            )
        )
    assert fallback.stream_started is False


@pytest.mark.asyncio
async def test_gateway_stream_closes_adapter_stream_when_consumer_stops_early() -> None:
    model_request = request("model-a")

    async def script(req: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, req)
        yield event(ModelStreamEventType.TEXT_DELTA, req, text_delta="never consumed")

    provider = ScriptedStreamProvider("primary", script)
    stream = cast(
        "AsyncGenerator[ModelStreamEvent, None]",
        gateway_for(provider).stream(model_request, model="primary/model-a"),
    )
    async with aclosing(stream):
        first = await stream.__anext__()
        assert first.event_type is ModelStreamEventType.RESPONSE_STARTED

    assert provider.stream_started
    assert provider.stream_closed


def chat_stream_client(data: bytes, captured: list[dict[str, object]]) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=data + b"data: [DONE]\n\n",
        )

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://chat.example.test/v1/"
    )


def chat_adapter(http: httpx.AsyncClient) -> OpenAICompatibleAdapter:
    return OpenAICompatibleAdapter(
        "chat-stream",
        "https://chat.example.test/v1/",
        credential_reference=None,
        trusted_hosts=frozenset({"chat.example.test"}),
        client=http,
    )


def chat_gateway(adapter: OpenAICompatibleAdapter) -> ModelGateway:
    registry = ProviderRegistry()
    registry.register(adapter)
    return ModelGateway(registry, routing_policy=ModelRoutingPolicy())


@pytest.mark.asyncio
async def test_chat_stream_emits_trailing_usage_before_single_terminal() -> None:
    chunks: list[dict[str, object]] = [
        {
            "id": "chat-1",
            "model": "chat-model",
            "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
        },
        {
            "id": "chat-1",
            "model": "chat-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {
            "id": "chat-1",
            "model": "chat-model",
            "choices": [],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        },
    ]
    data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()
    captured: list[dict[str, object]] = []
    http = chat_stream_client(data, captured)
    adapter = chat_adapter(http)
    try:
        events = await collect(
            chat_gateway(adapter).stream(request("chat-model"), model="chat-stream/chat-model")
        )
    finally:
        await http.aclose()

    types = [item.event_type for item in events]
    assert types.count(ModelStreamEventType.RESPONSE_COMPLETED) == 1
    assert types.count(ModelStreamEventType.RESPONSE_STARTED) == 1
    usage_index = types.index(ModelStreamEventType.USAGE)
    assert usage_index < types.index(ModelStreamEventType.RESPONSE_COMPLETED)
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 3


@pytest.mark.asyncio
async def test_chat_stream_rejects_provider_identity_changes_for_one_tool_index() -> None:
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": call_id, "function": {"name": "echo"}},
                        ],
                    },
                    "finish_reason": None,
                },
            ],
        }
        for call_id in ("first-id", "second-id")
    ]
    data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()
    async with chat_stream_client(data, []) as http:
        with pytest.raises(ProviderProtocolError, match="changed its identity"):
            await collect(
                chat_gateway(chat_adapter(http)).stream(
                    request("chat-model"), model="chat-stream/chat-model"
                )
            )


@pytest.mark.asyncio
async def test_chat_stream_synthesizes_stable_tool_identities_when_omitted() -> None:
    model_request = request("chat-model")
    chunks: list[dict[str, object]] = [
        {
            "id": "chat-2",
            "model": "chat-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"name": "lookup", "arguments": '{"q":"yantra"}'},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "chat-2",
            "model": "chat-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        },
    ]
    data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()
    http = chat_stream_client(data, [])
    adapter = chat_adapter(http)
    try:
        events = await collect(
            chat_gateway(adapter).stream(model_request, model="chat-stream/chat-model")
        )
    finally:
        await http.aclose()

    deltas = [item.tool_call_delta for item in events if item.tool_call_delta is not None]
    assert [delta.call_id for delta in deltas] == [f"{model_request.request_id}-0"]
    assert events[-1].event_type is ModelStreamEventType.RESPONSE_COMPLETED
    assert events[-1].finish_reason is FinishReason.TOOL_CALLS


@pytest.mark.asyncio
async def test_ollama_stream_completes_tool_calls_without_provider_ids() -> None:
    model_request = request("llama-test")
    lines = [
        {
            "model": "llama-test",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "lookup", "arguments": {"q": "x"}}}],
            },
            "done": False,
        },
        {
            "model": "llama-test",
            "message": {"role": "assistant", "content": ""},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 2,
            "eval_count": 1,
        },
    ]
    body = "".join(json.dumps(line) + "\n" for line in lines).encode()

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/chat"
        return httpx.Response(200, content=body)

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:11434/"
    )
    adapter = OllamaAdapter(base_url="http://127.0.0.1:11434/", client=http)
    registry = ProviderRegistry()
    registry.register(adapter, is_local=True)
    try:
        events = await collect(
            ModelGateway(registry, routing_policy=ModelRoutingPolicy()).stream(
                model_request, model="ollama/llama-test"
            )
        )
    finally:
        await http.aclose()

    deltas = [item.tool_call_delta for item in events if item.tool_call_delta is not None]
    assert [delta.call_id for delta in deltas] == [f"{model_request.request_id}-0"]
    assert events[-1].finish_reason is FinishReason.TOOL_CALLS


def gemini_client(frames: list[dict[str, object]]) -> httpx.AsyncClient:
    data = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode()

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.endswith(":streamGenerateContent")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://generativelanguage.googleapis.com/v1beta/",
    )


@pytest.mark.asyncio
async def test_gemini_stream_holds_terminal_until_after_trailing_usage() -> None:
    model_request = request("gemini-test")
    frames: list[dict[str, object]] = [
        {
            "candidates": [{"content": {"parts": [{"text": "hi"}]}, "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": 2,
                "candidatesTokenCount": 1,
                "totalTokenCount": 3,
            },
        },
        {
            "candidates": [{"content": {"parts": []}}],
            "usageMetadata": {
                "promptTokenCount": 2,
                "candidatesTokenCount": 2,
                "totalTokenCount": 4,
            },
        },
    ]
    http = gemini_client(frames)
    adapter = GeminiAdapter(client=http, credential_reference=None)
    registry = ProviderRegistry()
    registry.register(adapter)
    try:
        with adapter.use_credential(SecretStr("test-gemini-key")):
            events = await collect(
                ModelGateway(registry, routing_policy=ModelRoutingPolicy()).stream(
                    model_request, model="gemini/gemini-test"
                )
            )
    finally:
        await http.aclose()

    types = [item.event_type for item in events]
    assert types.count(ModelStreamEventType.RESPONSE_COMPLETED) == 1
    assert types[-1] is ModelStreamEventType.RESPONSE_COMPLETED
    assert types.count(ModelStreamEventType.USAGE) == 2
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 4


@pytest.mark.asyncio
async def test_gemini_stream_keeps_tool_indices_distinct_across_chunks() -> None:
    model_request = request("gemini-test")
    frames: list[dict[str, object]] = [
        {
            "candidates": [
                {
                    "content": {
                        "parts": [{"functionCall": {"name": "lookup", "args": {"q": "a"}}}]
                    },
                    "finishReason": "STOP",
                }
            ]
        },
        {
            "candidates": [
                {"content": {"parts": [{"functionCall": {"name": "lookup", "args": {"q": "b"}}}]}}
            ]
        },
    ]
    http = gemini_client(frames)
    adapter = GeminiAdapter(client=http, credential_reference=None)
    registry = ProviderRegistry()
    registry.register(adapter)
    try:
        with adapter.use_credential(SecretStr("test-gemini-key")):
            events = await collect(
                ModelGateway(registry, routing_policy=ModelRoutingPolicy()).stream(
                    model_request, model="gemini/gemini-test"
                )
            )
    finally:
        await http.aclose()

    deltas = [item.tool_call_delta for item in events if item.tool_call_delta is not None]
    assert [delta.index for delta in deltas] == [0, 1]
    assert [delta.call_id for delta in deltas] == [
        f"{model_request.request_id}-0",
        f"{model_request.request_id}-1",
    ]
    assert events[-1].finish_reason is FinishReason.TOOL_CALLS
