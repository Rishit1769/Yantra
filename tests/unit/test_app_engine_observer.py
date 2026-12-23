"""Live progress callbacks and streamed responses for the engine and gateway."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Sequence

import httpx
import pytest
from pydantic import BaseModel, Field

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import ProviderError, ProviderProtocolError
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall, ToolResult
from yantra.core.states import RunState
from yantra.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from yantra.providers.base import (
    FinishReason,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelStreamEventType,
    ToolCallDelta,
)
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, AgentTerminationReason
from yantra.tools import ExecutionMode, SideEffect, ToolDefinition, ToolRegistry

Turn = Callable[[ModelRequest], AsyncIterator[ModelStreamEvent]]


def user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def event(
    event_type: ModelStreamEventType,
    request: ModelRequest,
    *,
    provider_id: str = "stream",
    text_delta: str | None = None,
    tool_call_delta: ToolCallDelta | None = None,
    usage: TokenUsage | None = None,
    finish_reason: FinishReason | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> ModelStreamEvent:
    return ModelStreamEvent(
        event_type=event_type,
        request_id=request.request_id,
        provider_id=provider_id,
        model_id=request.model_id,
        text_delta=text_delta,
        tool_call_delta=tool_call_delta,
        usage=usage,
        finish_reason=finish_reason,
        error_code=error_code,
        error_message=error_message,
    )


def text_turn(*chunks: str) -> Turn:
    async def script(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        for chunk in chunks:
            yield event(ModelStreamEventType.TEXT_DELTA, request, text_delta=chunk)
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            request,
            finish_reason=FinishReason.STOP,
        )

    return script


def tool_turn(
    *,
    call_id: str,
    name: str,
    argument_parts: Sequence[str],
    text_chunks: Sequence[str] = (),
    reasoning_chunks: Sequence[str] = (),
) -> Turn:
    async def script(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        for chunk in text_chunks:
            yield event(ModelStreamEventType.TEXT_DELTA, request, text_delta=chunk)
        for chunk in reasoning_chunks:
            yield event(ModelStreamEventType.REASONING_DELTA, request, text_delta=chunk)
        for index, fragment in enumerate(argument_parts):
            yield event(
                ModelStreamEventType.TOOL_CALL_DELTA,
                request,
                tool_call_delta=ToolCallDelta(
                    index=0,
                    call_id=call_id if index == 0 else None,
                    name_delta=name if index == 0 else None,
                    arguments_delta=fragment,
                ),
            )
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            request,
            finish_reason=FinishReason.TOOL_CALLS,
        )

    return script


class StreamProvider:
    provider_id = "stream"
    streams_equivalent_message = True
    capabilities = ProviderCapabilities(
        text=True,
        streaming=True,
        tool_calling=True,
        token_usage=True,
        cancellation=True,
    )

    def __init__(self, turns: Sequence[Turn]) -> None:
        self._turns = list(turns)
        self.requests: list[ModelRequest] = []
        self.stream_calls = 0
        self.complete_calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.complete_calls += 1
        self.requests.append(request)
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(role=MessageRole.ASSISTANT, content=(TextContent(text="non-stream"),)),
            finish_reason=FinishReason.STOP,
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        self.stream_calls += 1
        self.requests.append(request)
        turn = self._turns.pop(0)
        async for item in turn(request):
            yield item


class PlainProvider(StreamProvider):
    """Adapter without streaming-message parity; its stream must not be used."""

    provider_id = "plain"
    streams_equivalent_message = False

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("non-equivalent adapter stream must not be called")
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)  # pragma: no cover


class NoStreamCapabilityProvider(StreamProvider):
    capabilities = ProviderCapabilities(
        text=True,
        streaming=False,
        tool_calling=True,
        token_usage=True,
    )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        raise AssertionError("model without streaming capability must not stream")
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)  # pragma: no cover


class RecordingObserver:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.messages: list[Message] = []
        self.started: list[ToolCall] = []
        self.finished: list[tuple[ToolCall, ToolResult]] = []
        self.fail_started: Exception | None = None

    async def on_text_delta(self, text: str) -> None:
        self.events.append(f"text:{text}")

    async def on_reasoning_delta(self, text: str) -> None:
        self.events.append(f"reasoning:{text}")

    async def on_message(self, message: Message) -> None:
        self.messages.append(message)
        if message.role is MessageRole.TOOL:
            self.events.append("message:tool")
            return
        text = "".join(block.text for block in message.content if isinstance(block, TextContent))
        self.events.append(f"message:{message.role.value}:{text}")

    async def on_tool_started(self, call: ToolCall) -> None:
        if self.fail_started is not None:
            raise self.fail_started
        self.started.append(call)
        self.events.append(f"tool_started:{call.name}")

    async def on_tool_finished(self, call: ToolCall, result: ToolResult) -> None:
        self.finished.append((call, result))
        self.events.append(f"tool_finished:{call.name}")


def echo_registry(executed: list[str] | None = None) -> ToolRegistry:
    class EchoInput(BaseModel):
        text: str = Field(min_length=1)

    class EchoOutput(BaseModel):
        text: str

    def echo(arguments: EchoInput) -> EchoOutput:
        if executed is not None:
            executed.append(arguments.text)
        return EchoOutput(text=arguments.text)

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="demo.echo",
            input_model=EchoInput,
            output_model=EchoOutput,
            executor=echo,
            execution_mode=ExecutionMode.SYNC,
            side_effect=SideEffect.READ_ONLY,
        )
    )
    return registry


def engine_for(
    provider: StreamProvider, registry: ToolRegistry | None = None
) -> tuple[AgentExecutionEngine, ModelGateway]:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)
    return AgentExecutionEngine(gateway, registry or ToolRegistry()), gateway


@pytest.mark.asyncio
async def test_observer_callbacks_follow_text_tool_text_order() -> None:
    provider = StreamProvider(
        [
            tool_turn(
                call_id="call-1",
                name="demo.echo",
                argument_parts=['{"text": "hi"}'],
                text_chunks=("thinking ",),
            ),
            text_turn("allo", " done"),
        ]
    )
    observer = RecordingObserver()
    engine, _ = engine_for(provider, echo_registry())

    result = await engine.run(
        AgentRunConfig(
            model="stream/model",
            messages=(user_message(),),
            tool_names=("demo.echo",),
        ),
        observer=observer,
    )

    assert result.state is RunState.COMPLETED
    assert result.output == "allo done"
    assert provider.stream_calls == 2
    assert provider.complete_calls == 0
    assert observer.events == [
        "text:thinking ",
        "message:assistant:thinking ",
        "tool_started:demo.echo",
        "tool_finished:demo.echo",
        "message:tool",
        "text:allo",
        "text: done",
        "message:assistant:allo done",
    ]


@pytest.mark.asyncio
async def test_denied_tool_finishes_without_starting() -> None:
    provider = StreamProvider(
        [
            tool_turn(
                call_id="call-denied",
                name="demo.echo",
                argument_parts=['{"text": "hi"}'],
            ),
            text_turn("done"),
        ]
    )
    executed: list[str] = []
    observer = RecordingObserver()
    engine, _ = engine_for(provider, echo_registry(executed))

    result = await engine.run(
        AgentRunConfig(model="stream/model", messages=(user_message(),)),
        observer=observer,
    )

    assert result.state is RunState.COMPLETED
    assert executed == []
    assert observer.started == []
    assert len(observer.finished) == 1
    call, finished_result = observer.finished[0]
    assert call.call_id == "call-denied"
    assert finished_result.is_error is True
    assert finished_result.result == {
        "error_code": "tool_not_permitted",
        "message": "tool is not enabled for this run",
    }
    assert "tool_started:demo.echo" not in observer.events
    assert observer.events.index("tool_finished:demo.echo") < observer.events.index("message:tool")


@pytest.mark.asyncio
async def test_tool_started_exception_prevents_execution() -> None:
    provider = StreamProvider(
        [
            tool_turn(
                call_id="call-1",
                name="demo.echo",
                argument_parts=['{"text": "hi"}'],
            ),
            text_turn("must not run"),
        ]
    )
    executed: list[str] = []
    observer = RecordingObserver()
    observer.fail_started = RuntimeError("observer failed")
    engine, _ = engine_for(provider, echo_registry(executed))

    result = await engine.run(
        AgentRunConfig(
            model="stream/model",
            messages=(user_message(),),
            tool_names=("demo.echo",),
        ),
        observer=observer,
    )

    assert result.state is RunState.FAILED
    assert executed == []
    assert observer.finished == []
    assert len(provider.requests) == 1


@pytest.mark.asyncio
async def test_streamed_tool_call_split_over_three_deltas_is_merged() -> None:
    provider = StreamProvider(
        [
            tool_turn(
                call_id="call-split",
                name="demo.echo",
                argument_parts=['{"te', 'xt": "sp', 'lit"}'],
            ),
            text_turn("done"),
        ]
    )
    executed: list[str] = []
    observer = RecordingObserver()
    engine, _ = engine_for(provider, echo_registry(executed))

    result = await engine.run(
        AgentRunConfig(
            model="stream/model",
            messages=(user_message(),),
            tool_names=("demo.echo",),
        ),
        observer=observer,
    )

    assert result.state is RunState.COMPLETED
    assert executed == ["split"]
    assistant = observer.messages[0]
    assert [(call.call_id, call.name, call.arguments) for call in assistant.tool_calls] == [
        ("call-split", "demo.echo", {"text": "split"})
    ]
    assert observer.started[0].arguments == {"text": "split"}


@pytest.mark.asyncio
async def test_failed_stream_becomes_a_failed_run_not_a_success() -> None:
    async def failed_turn(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        yield event(ModelStreamEventType.TEXT_DELTA, request, text_delta="partial")
        yield event(
            ModelStreamEventType.RESPONSE_FAILED,
            request,
            finish_reason=FinishReason.UNKNOWN,
            error_code="provider_unavailable",
            error_message="stream failed",
        )

    provider = StreamProvider([failed_turn])
    observer = RecordingObserver()
    engine, _ = engine_for(provider)

    result = await engine.run(
        AgentRunConfig(model="stream/model", messages=(user_message(),)),
        observer=observer,
    )

    assert result.state is RunState.FAILED
    assert result.termination_reason == AgentTerminationReason.PROVIDER_FAILURE
    assert result.error_message == "stream failed"
    assert result.output is None
    assert observer.events[0] == "text:partial"


@pytest.mark.asyncio
async def test_reasoning_content_survives_into_the_next_request() -> None:
    provider = StreamProvider(
        [
            tool_turn(
                call_id="call-reason",
                name="demo.echo",
                argument_parts=['{"text": "hi"}'],
                reasoning_chunks=("think ", "first"),
            ),
            text_turn("done"),
        ]
    )
    observer = RecordingObserver()
    engine, _ = engine_for(provider, echo_registry())

    result = await engine.run(
        AgentRunConfig(
            model="stream/model",
            messages=(user_message(),),
            tool_names=("demo.echo",),
        ),
        observer=observer,
    )

    assert result.state is RunState.COMPLETED
    assert observer.events[:2] == ["reasoning:think ", "reasoning:first"]
    assistant = provider.requests[1].messages[1]
    assert assistant.role is MessageRole.ASSISTANT
    assert assistant.provider_extensions == {"stream.chat": {"reasoning_content": "think first"}}
    assert result.steps[0].response_message.provider_extensions == {
        "stream.chat": {"reasoning_content": "think first"}
    }


@pytest.mark.asyncio
async def test_without_observer_generate_streaming_is_never_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("generate_streaming must not be called without an observer")

    monkeypatch.setattr(ModelGateway, "generate_streaming", forbidden)
    provider = StreamProvider([])
    engine, _ = engine_for(provider)

    result = await engine.run(AgentRunConfig(model="stream/model", messages=(user_message(),)))

    assert result.state is RunState.COMPLETED
    assert result.output == "non-stream"
    assert provider.complete_calls == 1
    assert provider.stream_calls == 0


@pytest.mark.asyncio
async def test_generate_streaming_falls_back_to_complete_for_other_providers() -> None:
    provider = PlainProvider([])
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)
    texts: list[str] = []
    reasonings: list[str] = []

    async def on_text(text: str) -> None:
        texts.append(text)

    async def on_reasoning(text: str) -> None:
        reasonings.append(text)

    result = await gateway.generate_streaming(
        model="plain/model",
        messages=(user_message(),),
        on_text=on_text,
        on_reasoning=on_reasoning,
    )

    content = result.response.message.content
    assert len(content) == 1
    block = content[0]
    assert isinstance(block, TextContent)
    assert block.text == "non-stream"
    assert provider.complete_calls == 1
    assert texts == ["non-stream"]
    assert reasonings == []


@pytest.mark.asyncio
async def test_generate_streaming_uses_complete_without_streaming_capability() -> None:
    provider = NoStreamCapabilityProvider([])
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)
    texts: list[str] = []

    async def on_text(text: str) -> None:
        texts.append(text)

    async def on_reasoning(text: str) -> None:
        raise AssertionError("no reasoning expected")

    result = await gateway.generate_streaming(
        model="stream/model",
        messages=(user_message(),),
        on_text=on_text,
        on_reasoning=on_reasoning,
    )

    content = result.response.message.content
    assert len(content) == 1
    block = content[0]
    assert isinstance(block, TextContent)
    assert block.text == "non-stream"
    assert provider.complete_calls == 1
    assert provider.stream_calls == 0
    assert texts == ["non-stream"]


@pytest.mark.asyncio
async def test_generate_streaming_rejects_invalid_tool_call_json() -> None:
    async def bad_turn(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        yield event(
            ModelStreamEventType.TOOL_CALL_DELTA,
            request,
            tool_call_delta=ToolCallDelta(
                index=0,
                call_id="call-bad",
                name_delta="demo.echo",
                arguments_delta="{not json",
            ),
        )
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            request,
            finish_reason=FinishReason.STOP,
        )

    provider = StreamProvider([bad_turn])
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)

    async def on_text(text: str) -> None:
        raise AssertionError("no text expected")

    async def on_reasoning(text: str) -> None:
        raise AssertionError("no reasoning expected")

    with pytest.raises(ProviderProtocolError):
        await gateway.generate_streaming(
            model="stream/model",
            messages=(user_message(),),
            on_text=on_text,
            on_reasoning=on_reasoning,
        )


@pytest.mark.asyncio
async def test_openai_compatible_stream_round_trips_reasoning_and_tool_call() -> None:
    captured: list[dict[str, object]] = []

    def chunk(payload: dict[str, object]) -> bytes:
        return f"data: {json.dumps(payload)}\n\n".encode()

    tool_stream = b"".join(
        [
            chunk(
                {
                    "id": "chat-1",
                    "model": "chat-model",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"reasoning_content": "plan"},
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            chunk(
                {
                    "id": "chat-1",
                    "model": "chat-model",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call-real",
                                        "type": "function",
                                        "function": {
                                            "name": "demo.echo",
                                            "arguments": '{"text": "hi"}',
                                        },
                                    }
                                ]
                            },
                            "finish_reason": None,
                        }
                    ],
                }
            ),
            chunk(
                {
                    "id": "chat-1",
                    "model": "chat-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                }
            ),
        ]
    )
    text_stream = chunk(
        {
            "id": "chat-2",
            "model": "chat-model",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "done"},
                    "finish_reason": "stop",
                }
            ],
        }
    )

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(json.loads(req.content))
        body = tool_stream if len(captured) == 1 else text_stream
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body + b"data: [DONE]\n\n",
        )

    http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="https://chat.example.test/v1/",
    )
    adapter = OpenAICompatibleAdapter(
        "chat-test",
        "https://chat.example.test/v1/",
        credential_reference=None,
        trusted_hosts=frozenset({"chat.example.test"}),
        client=http,
        capability_overrides={"chat-model": ProviderCapabilities(tool_calling=True)},
    )
    providers = ProviderRegistry()
    providers.register(adapter, is_local=True)
    engine = AgentExecutionEngine(ModelGateway(providers), echo_registry())
    observer = RecordingObserver()
    try:
        result = await engine.run(
            AgentRunConfig(
                model="chat-test/chat-model",
                messages=(user_message(),),
                tool_names=("demo.echo",),
            ),
            observer=observer,
        )
    finally:
        await http.aclose()

    assert result.state is RunState.COMPLETED
    assert result.output == "done"
    assert observer.events[0] == "reasoning:plan"
    assistant = result.steps[0].response_message
    assert assistant.provider_extensions == {"chat-test.chat": {"reasoning_content": "plan"}}
    assert [(call.call_id, call.name, call.arguments) for call in assistant.tool_calls] == [
        ("call-real", "demo.echo", {"text": "hi"})
    ]
    assert len(captured) == 2


@pytest.mark.asyncio
async def test_generate_streaming_rejects_stream_without_completion() -> None:
    async def truncated_turn(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        yield event(ModelStreamEventType.TEXT_DELTA, request, text_delta="partial")

    provider = StreamProvider([truncated_turn])
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)

    async def on_text(text: str) -> None:
        return None

    async def on_reasoning(text: str) -> None:
        return None

    with pytest.raises(ProviderError):
        await gateway.generate_streaming(
            model="stream/model",
            messages=(user_message(),),
            on_text=on_text,
            on_reasoning=on_reasoning,
        )


@pytest.mark.asyncio
async def test_generate_streaming_treats_empty_tool_arguments_as_object() -> None:
    async def no_args_turn(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        yield event(
            ModelStreamEventType.TOOL_CALL_DELTA,
            request,
            tool_call_delta=ToolCallDelta(
                index=0,
                call_id="call-empty",
                name_delta="demo.noargs",
                arguments_delta="",
            ),
        )
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            request,
            finish_reason=FinishReason.TOOL_CALLS,
        )

    provider = StreamProvider([no_args_turn])
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    gateway = ModelGateway(providers)

    async def on_text(text: str) -> None:
        return None

    async def on_reasoning(text: str) -> None:
        return None

    response = await gateway.generate_streaming(
        model="stream/model",
        messages=(user_message(),),
        on_text=on_text,
        on_reasoning=on_reasoning,
    )
    calls = response.response.message.tool_calls
    assert len(calls) == 1
    assert calls[0].name == "demo.noargs"
    assert calls[0].arguments == {}


async def test_usage_between_tool_call_fragments_keeps_arguments_intact() -> None:
    async def interleaved_turn(request: ModelRequest) -> AsyncIterator[ModelStreamEvent]:
        usage = TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2)
        yield event(ModelStreamEventType.RESPONSE_STARTED, request)
        for index, fragment in enumerate(("", '{"path": ', '"a.txt"}')):
            yield event(
                ModelStreamEventType.TOOL_CALL_DELTA,
                request,
                tool_call_delta=ToolCallDelta(
                    index=0,
                    call_id="call-1",
                    name_delta="demo.read" if index == 0 else None,
                    arguments_delta=fragment,
                ),
            )
            yield event(ModelStreamEventType.USAGE, request, usage=usage)
        yield event(
            ModelStreamEventType.RESPONSE_COMPLETED,
            request,
            finish_reason=FinishReason.TOOL_CALLS,
        )

    providers = ProviderRegistry()
    providers.register(StreamProvider([interleaved_turn]), is_local=True)

    async def ignore(text: str) -> None:
        return None

    response = await ModelGateway(providers).generate_streaming(
        model="stream/model",
        messages=(user_message(),),
        on_text=ignore,
        on_reasoning=ignore,
    )
    assert response.response.message.tool_calls[0].arguments == {"path": "a.txt"}
