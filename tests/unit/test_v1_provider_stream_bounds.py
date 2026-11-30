"""Bounded line/frame decoding: byte ceilings hold for unterminated streams (YANTRA 5.4-5.6)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence

import httpx
import pytest

from yantra.core.errors import ProviderProtocolError
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.providers.adapters.common import iter_sse_data
from yantra.providers.adapters.ollama import OllamaAdapter
from yantra.providers.base import GenerationSettings, ModelRequest, ModelStreamEventType


class _ChunkStream(httpx.AsyncByteStream):
    """Replay supplied byte chunks and record how many were actually consumed."""

    def __init__(self, chunks: Sequence[bytes]) -> None:
        self.chunks = tuple(chunks)
        self.consumed = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _streaming_response(chunks: Sequence[bytes]) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_ChunkStream(chunks),
    )


def _fragment(raw: bytes, size: int = 1) -> list[bytes]:
    return [raw[index : index + size] for index in range(0, len(raw), size)]


def _ollama_request() -> ModelRequest:
    return ModelRequest(
        model_id="llama3.2:latest",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
        generation=GenerationSettings(max_output_tokens=8),
    )


@pytest.mark.asyncio
async def test_sse_decoder_accepts_fragmented_delimiters_utf8_and_final_frame() -> None:
    body = (
        b": keep-alive\r\n"
        b'data: {"a":1}\r\n'
        b"\r\n"
        b'data: {"b":"h\xc3\xa9llo"}\n'
        b"data: second\n"
        b"\n"
        b'data: {"tail":true}'
    )
    response = _streaming_response(_fragment(body, 3))

    frames = [frame async for frame in iter_sse_data(response, max_stream_bytes=4096)]

    assert frames == ['{"a":1}', '{"b":"héllo"}\nsecond', '{"tail":true}']


async def test_sse_decoder_preserves_bare_cr_and_mixed_line_endings() -> None:
    body = b"data: one\rdata: two\r\r\ndata: three\r\r"
    response = _streaming_response(_fragment(body))
    assert [frame async for frame in iter_sse_data(response, max_stream_bytes=128)] == [
        "one\ntwo",
        "three",
    ]


@pytest.mark.asyncio
async def test_sse_decoder_rejects_invalid_utf8_without_echoing_content() -> None:
    chunks = [b'data: {"canary":"', b"\xff", b'"}\n\n']
    response = _streaming_response(chunks)

    with pytest.raises(ProviderProtocolError) as caught:
        async for _ in iter_sse_data(response, max_stream_bytes=4096):
            pass

    assert caught.value.message == "provider stream was not valid UTF-8"
    assert "canary" not in str(caught.value)


@pytest.mark.asyncio
async def test_sse_decoder_aborts_unterminated_line_before_consuming_every_chunk() -> None:
    chunks = [b"x" * 64 for _ in range(16)]
    stream = _ChunkStream(chunks)
    response = httpx.Response(200, stream=stream)

    with pytest.raises(ProviderProtocolError, match="exceeded configured size limit") as caught:
        async for _ in iter_sse_data(response, max_stream_bytes=256):
            pass

    assert stream.consumed <= 5
    assert stream.consumed < len(chunks)
    assert "xxxx" not in str(caught.value)


@pytest.mark.asyncio
async def test_sse_decoder_bounds_aggregate_frame_across_data_lines() -> None:
    chunks = _fragment(b"data: " + b"y" * 400 + b"\n\n", 32)
    stream = _ChunkStream(chunks)
    response = httpx.Response(200, stream=stream)

    with pytest.raises(ProviderProtocolError, match="exceeded configured size limit"):
        async for _ in iter_sse_data(response, max_stream_bytes=256):
            pass

    assert stream.consumed < len(chunks)


@pytest.mark.asyncio
async def test_ollama_ndjson_stream_uses_bounded_lines_and_final_partial_line() -> None:
    first = json.dumps({"model": "m", "message": {"content": "héllo"}, "done": False})
    final = json.dumps(
        {
            "model": "m",
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 1,
            "eval_count": 1,
        }
    )
    stream = _ChunkStream(_fragment(f"{first}\n{final}".encode(), 2))
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                headers={"content-type": "application/x-ndjson"},
                stream=stream,
            )
        ),
        base_url="http://127.0.0.1:11434/",
    )
    adapter = OllamaAdapter(client=http, max_response_bytes=4096)
    try:
        events = [event async for event in adapter.stream(_ollama_request())]
    finally:
        await http.aclose()

    assert [event.text_delta for event in events if event.text_delta] == ["héllo"]
    assert events[-1].event_type == ModelStreamEventType.RESPONSE_COMPLETED
    assert stream.consumed == len(stream.chunks)


@pytest.mark.asyncio
async def test_ollama_stream_aborts_unterminated_line_and_closes_response() -> None:
    chunks = [b"z" * 4096 for _ in range(8)]
    stream = _ChunkStream(chunks)
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream)),
        base_url="http://127.0.0.1:11434/",
    )
    adapter = OllamaAdapter(client=http, max_response_bytes=4096)
    try:
        with pytest.raises(ProviderProtocolError, match="exceeded configured size limit") as caught:
            async for _ in adapter.stream(_ollama_request()):
                pass
    finally:
        await http.aclose()

    assert stream.consumed < len(chunks)
    assert stream.closed is True
    assert "zzzz" not in str(caught.value)


@pytest.mark.asyncio
async def test_sse_decoder_keeps_comment_only_frames_out_of_data() -> None:
    body = b": comment\ndata: one\n: another\ndata: two\n\nevent: ping\n\n"
    response = _streaming_response(_fragment(body, 2))

    frames = [frame async for frame in iter_sse_data(response, max_stream_bytes=4096)]

    assert frames == ["one\ntwo"]
