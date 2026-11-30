"""Offline transport conformance matrix for the built-in provider adapters.

Every case runs through ``httpx.MockTransport`` only: there is no network call,
billable inference, live credential or entitlement claim here. The matrix proves
that each documented adapter configuration surfaces the same normalized failure
categories (auth, throttling with Retry-After, malformed response, connect and
read timeouts) without echoing response bodies or synthetic secrets, and that
the OpenCode Zen/Go delegates dispatch to their documented endpoint families.

Two positive gaps relative to the verification matrix are also covered with
mock fixtures: OpenRouter streaming tool-call deltas and the generic
OpenAI-compatible endpoint's tool round trip and text stream.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import pytest
from pydantic import JsonValue

from yantra.core.contracts import ModelCapability
from yantra.core.errors import (
    ProviderAuthenticationError,
    ProviderProtocolError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.tools_schema import ProviderToolSchema
from yantra.providers.adapters.anthropic import AnthropicAdapter
from yantra.providers.adapters.deepseek import DeepSeekAdapter
from yantra.providers.adapters.gemini import GeminiAdapter
from yantra.providers.adapters.generic import GenericOpenAICompatibleAdapter
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.adapters.openai import OpenAIAdapter
from yantra.providers.adapters.opencode import OpenCodeGoAdapter, OpenCodeZenAdapter
from yantra.providers.adapters.openrouter import OpenRouterAdapter
from yantra.providers.base import (
    FinishReason,
    GenerationSettings,
    ModelProvider,
    ModelRequest,
    ModelStreamEventType,
)
from yantra.security.credentials import CredentialManager

# Synthetic values. The secret is never a real credential; both strings exist
# only to prove that public diagnostics do not echo request or response bodies.
SYNTHETIC_SECRET = "synthetic-conformance-secret"
CANARY = "synthetic-response-body-canary"

CREDENTIALS = CredentialManager(environment={"YANTRA_CONFORMANCE_API_KEY": SYNTHETIC_SECRET})
CREDENTIAL_REFERENCE = "env://YANTRA_CONFORMANCE_API_KEY"

Handler = Callable[[httpx.Request], httpx.Response]
AdapterFactory = Callable[[httpx.AsyncClient], ModelProvider]


@dataclass(frozen=True)
class AdapterCase:
    """One documented adapter configuration and the request path it must use."""

    label: str
    provider_id: str
    model_id: str
    base_url: str
    request_path: str
    build: AdapterFactory
    # Endpoint diagnostics are only exposed for the fixed OpenCode route suffixes.
    diagnostic_path: str | None = None


def _opencode_zen(http: httpx.AsyncClient) -> OpenCodeZenAdapter:
    return OpenCodeZenAdapter(
        credential_reference=CREDENTIAL_REFERENCE,
        credential_manager=CREDENTIALS,
        client=http,
    )


def _opencode_go(http: httpx.AsyncClient) -> OpenCodeGoAdapter:
    return OpenCodeGoAdapter(
        credential_reference=CREDENTIAL_REFERENCE,
        credential_manager=CREDENTIALS,
        client=http,
    )


def _adapter_cases() -> tuple[AdapterCase, ...]:
    return (
        AdapterCase(
            "openai-responses",
            "openai",
            "gpt-test",
            "https://api.openai.com/v1/",
            "/v1/responses",
            lambda http: OpenAIAdapter(
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
        AdapterCase(
            "anthropic-messages",
            "anthropic",
            "claude-test",
            "https://api.anthropic.com/v1/",
            "/v1/messages",
            lambda http: AnthropicAdapter(
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
        AdapterCase(
            "gemini-content",
            "gemini",
            "gemini-test",
            "https://generativelanguage.googleapis.com/v1beta/",
            "/v1beta/models/gemini-test:generateContent",
            lambda http: GeminiAdapter(
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
        AdapterCase(
            "deepseek-chat",
            "deepseek",
            "deepseek-test",
            "https://api.deepseek.com/",
            "/chat/completions",
            lambda http: DeepSeekAdapter(
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
        AdapterCase(
            "ollama-local",
            "ollama",
            "llama-test",
            "http://127.0.0.1:11434/",
            "/api/chat",
            lambda http: OllamaAdapter(client=http),
        ),
        AdapterCase(
            "openrouter-chat",
            "openrouter",
            "vendor/model-test",
            "https://openrouter.ai/api/v1/",
            "/api/v1/chat/completions",
            lambda http: OpenRouterAdapter(
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
        AdapterCase(
            "opencode-zen-responses",
            "opencode-zen",
            "gpt-6-luna",
            "https://opencode.ai/zen/v1/",
            "/zen/v1/responses",
            _opencode_zen,
            "/zen/v1/responses",
        ),
        AdapterCase(
            "opencode-zen-anthropic",
            "opencode-zen",
            "claude-sonnet-5-5",
            "https://opencode.ai/zen/v1/",
            "/zen/v1/messages",
            _opencode_zen,
            "/zen/v1/messages",
        ),
        AdapterCase(
            "opencode-zen-gemini",
            "opencode-zen",
            "gemini-3.8-flash",
            "https://opencode.ai/zen/v1/",
            "/zen/v1/models/gemini-3.8-flash:generateContent",
            _opencode_zen,
            # The shared diagnostics allowlist only admits fixed route suffixes, so
            # the model-scoped Gemini path stays hidden by design (fail-closed).
            None,
        ),
        AdapterCase(
            "opencode-zen-chat",
            "opencode-zen",
            "deepseek-v4.1-flash",
            "https://opencode.ai/zen/v1/",
            "/zen/v1/chat/completions",
            _opencode_zen,
            "/zen/v1/chat/completions",
        ),
        AdapterCase(
            "opencode-go-responses",
            "opencode-go",
            "gpt-6-luna",
            "https://opencode.ai/zen/go/v1/",
            "/zen/go/v1/responses",
            _opencode_go,
            "/zen/go/v1/responses",
        ),
        AdapterCase(
            "opencode-go-anthropic",
            "opencode-go",
            "minimax-m3",
            "https://opencode.ai/zen/go/v1/",
            "/zen/go/v1/messages",
            _opencode_go,
            "/zen/go/v1/messages",
        ),
        AdapterCase(
            "opencode-go-chat",
            "opencode-go",
            "glm-5.3",
            "https://opencode.ai/zen/go/v1/",
            "/zen/go/v1/chat/completions",
            _opencode_go,
            "/zen/go/v1/chat/completions",
        ),
        AdapterCase(
            "generic-compatible",
            "custom-conformance",
            "custom-test",
            "https://inference.example/v1/",
            "/v1/chat/completions",
            lambda http: GenericOpenAICompatibleAdapter(
                "custom-conformance",
                "https://inference.example/v1",
                trusted_hosts=frozenset({"inference.example"}),
                credential_reference=CREDENTIAL_REFERENCE,
                credential_manager=CREDENTIALS,
                client=http,
            ),
        ),
    )


CASES = _adapter_cases()
CASE_IDS = [case.label for case in CASES]


def _request(model_id: str, *, tools: tuple[ProviderToolSchema, ...] = ()) -> ModelRequest:
    return ModelRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
        tools=tools,
        required_capabilities=(frozenset({ModelCapability.TOOL_CALLING}) if tools else frozenset()),
        generation=GenerationSettings(max_output_tokens=32),
    )


def _client(base_url: str, handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)


async def _complete_failure(
    case: AdapterCase, handler: Handler, expected: type[Exception]
) -> Exception:
    http = _client(case.base_url, handler)
    adapter = case.build(http)
    try:
        with pytest.raises(expected) as raised:
            await adapter.complete(_request(case.model_id))
        return raised.value
    finally:
        await http.aclose()


def _assert_no_leak(error: Exception) -> None:
    rendered = str(error)
    assert CANARY not in rendered
    assert SYNTHETIC_SECRET not in rendered


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.asyncio
async def test_auth_failure_is_normalized_without_body_canary(case: AdapterCase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == case.request_path
        return httpx.Response(401, json={"error": {"message": CANARY}})

    error = await _complete_failure(case, handler, ProviderAuthenticationError)
    assert isinstance(error, ProviderAuthenticationError)
    assert error.code == "provider_authentication_error"
    assert error.http_status == 401
    assert error.provider_id == case.provider_id
    assert error.endpoint_path == case.diagnostic_path
    _assert_no_leak(error)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.asyncio
async def test_rate_limit_preserves_larger_retry_after(case: AdapterCase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == case.request_path
        return httpx.Response(
            429,
            headers={"retry-after": "120"},
            json={"error": {"message": CANARY}},
        )

    error = await _complete_failure(case, handler, ProviderRateLimitError)
    assert isinstance(error, ProviderRateLimitError)
    assert error.retry_after_seconds == 120.0
    assert error.retryable is True
    assert error.accepted is False
    assert error.http_status == 429
    _assert_no_leak(error)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.asyncio
async def test_malformed_json_response_is_protocol_error(case: AdapterCase) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == case.request_path
        # Truncated JSON that still contains the canary value.
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=f'{{"message": "{CANARY}"',
        )

    error = await _complete_failure(case, handler, ProviderProtocolError)
    assert isinstance(error, ProviderProtocolError)
    assert error.code == "provider_protocol_error"
    assert "invalid JSON" in error.message
    _assert_no_leak(error)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.asyncio
async def test_transport_timeouts_are_normalized_with_acceptance_state(
    case: AdapterCase,
) -> None:
    def connect_timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("synthetic connect timeout")

    def read_timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic read timeout")

    connect_error = await _complete_failure(case, connect_timeout, ProviderTimeoutError)
    assert isinstance(connect_error, ProviderTimeoutError)
    # Nothing was transmitted, so a retry does not risk duplicate inference.
    assert connect_error.accepted is False
    assert connect_error.retryable is True
    assert connect_error.code == "provider_timeout"

    read_error = await _complete_failure(case, read_timeout, ProviderTimeoutError)
    assert isinstance(read_error, ProviderTimeoutError)
    # A read timeout occurs after submission: the outcome stays ambiguous.
    assert read_error.accepted is True
    assert read_error.retryable is True


def _tools() -> tuple[ProviderToolSchema, ...]:
    return (
        ProviderToolSchema(
            name="demo.echo",
            description="Echo text",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
    )


@pytest.mark.asyncio
async def test_openrouter_stream_normalizes_tool_deltas_and_usage() -> None:
    schema = _tools()[0]
    chunks: list[dict[str, JsonValue]] = [
        {
            "id": "or-stream-1",
            "model": "vendor/tool-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-or-1",
                                "type": "function",
                                "function": {"name": "demo.echo", "arguments": ""},
                            }
                        ]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "or-stream-1",
            "model": "vendor/tool-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [{"index": 0, "function": {"arguments": '{"text":"routed"}'}}]
                    },
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": "or-stream-1",
            "model": "vendor/tool-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/chat/completions"
        body = json.loads(request.content)
        assert body["provider"] == {"allow_fallbacks": False}
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        assert body["tools"][0]["function"]["name"] == schema.name
        data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=data + "data: [DONE]\n\n",
        )

    http = _client("https://openrouter.ai/api/v1/", handler)
    adapter = OpenRouterAdapter(
        credential_reference=CREDENTIAL_REFERENCE,
        credential_manager=CREDENTIALS,
        client=http,
    )
    try:
        events = [
            event async for event in adapter.stream(_request("vendor/tool-model", tools=_tools()))
        ]
    finally:
        await http.aclose()

    tool_deltas = [event.tool_call_delta for event in events if event.tool_call_delta is not None]
    assert tool_deltas[0].call_id == "call-or-1"
    assert "".join(delta.arguments_delta for delta in tool_deltas) == '{"text":"routed"}'
    assert events[0].event_type == ModelStreamEventType.RESPONSE_STARTED
    assert events[-1].event_type == ModelStreamEventType.RESPONSE_COMPLETED
    assert events[-1].finish_reason == FinishReason.TOOL_CALLS
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 5


@pytest.mark.asyncio
async def test_generic_compatible_endpoint_round_trips_tool_call() -> None:
    schema = _tools()[0]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["authorization"] == f"Bearer {SYNTHETIC_SECRET}"
        body = json.loads(request.content)
        assert body["max_completion_tokens"] == 32
        assert body["tools"][0]["function"]["name"] == schema.name
        return httpx.Response(
            200,
            json={
                "id": "custom-tool-1",
                "model": "custom-test",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-custom-1",
                                    "type": "function",
                                    "function": {
                                        "name": "demo.echo",
                                        "arguments": '{"text":"custom"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    http = _client("https://inference.example/v1/", handler)
    adapter = GenericOpenAICompatibleAdapter(
        "custom-conformance",
        "https://inference.example/v1",
        trusted_hosts=frozenset({"inference.example"}),
        credential_reference=CREDENTIAL_REFERENCE,
        credential_manager=CREDENTIALS,
        client=http,
    )
    try:
        response = await adapter.complete(_request("custom-test", tools=_tools()))
    finally:
        await http.aclose()

    call = response.message.tool_calls[0]
    assert (call.call_id, call.name, call.arguments) == (
        "call-custom-1",
        "demo.echo",
        {"text": "custom"},
    )
    assert response.finish_reason == FinishReason.TOOL_CALLS
    assert response.usage is not None
    assert response.usage.total_tokens == 5


@pytest.mark.asyncio
async def test_generic_compatible_endpoint_streams_text_and_usage() -> None:
    chunks = [
        {
            "id": "custom-stream-1",
            "model": "custom-test",
            "choices": [{"index": 0, "delta": {"content": "generic"}, "finish_reason": None}],
        },
        {
            "id": "custom-stream-1",
            "model": "custom-test",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        data = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=data + "data: [DONE]\n\n",
        )

    http = _client("https://inference.example/v1/", handler)
    adapter = GenericOpenAICompatibleAdapter(
        "custom-conformance",
        "https://inference.example/v1",
        trusted_hosts=frozenset({"inference.example"}),
        credential_reference=CREDENTIAL_REFERENCE,
        credential_manager=CREDENTIALS,
        client=http,
    )
    try:
        events = [event async for event in adapter.stream(_request("custom-test"))]
    finally:
        await http.aclose()

    assert [event.text_delta for event in events if event.text_delta is not None] == ["generic"]
    assert events[-1].event_type == ModelStreamEventType.RESPONSE_COMPLETED
    assert events[-1].usage is not None
    assert events[-1].usage.total_tokens == 3
