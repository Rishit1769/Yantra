"""Red-first tests for the registered scoped HTTPS read tool.

No external traffic is generated. DNS is synthetic and the network transport is
a scripted in-memory ``httpcore`` backend, so these tests exercise the tool
integration, owner/scope binding, bounded observations, denials, and the
"no transport for an unapproved target" property without any socket or TLS
handshake.
"""

from __future__ import annotations

import hashlib
import json
import socket
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import httpcore
import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.errors import ToolValidationError
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.tools import PolicyContext, SideEffect, ToolDefinition, ToolExecutor, ToolRegistry
from yantra.tools.http_read import (
    HttpEndpoint,
    HttpReadClient,
    HttpReadLimits,
    HttpReadResult,
    ResolvedAddress,
)
from yantra.tools.http_read_tool import (
    HTTP_READ_SCOPE,
    HTTP_READ_TOOL_NAME,
    HttpReadDenialCode,
    HttpReadObservationStatus,
    HttpReadToolConfigurationError,
    HttpReadToolLimits,
    build_http_read_tool,
    register_http_read_tool,
)

HOST = "public.example"
PUBLIC_IP = "8.8.8.8"
DEFAULT_TARGETS = ("/doc", "/other")
OWNER = uuid4()
_READ_SCOPES = frozenset({HTTP_READ_SCOPE})
_TEXT = b"first line\nsecond line\n"


# ---------------------------------------------------------------------------
# Synthetic transport.
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeStream(httpcore.NetworkStream):
    """Serves scripted response chunks; raises if the client reads past them."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        raise httpcore.ReadError("unexpected end of scripted stream")

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> FakeStream:
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class FakeBackend(httpcore.NetworkBackend):
    def __init__(self, stream: FakeStream) -> None:
        self.stream = stream

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        return self.stream

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore.NetworkStream:
        raise NotImplementedError


@dataclass
class ScriptedTransport:
    responses: list[list[bytes]]
    calls: list[tuple[ResolvedAddress, str, float]] = field(default_factory=list)

    def __call__(
        self, address: ResolvedAddress, host: str, deadline: float
    ) -> httpcore.NetworkBackend:
        self.calls.append((address, host, deadline))
        if not self.responses:
            raise AssertionError("unexpected additional request")
        return FakeBackend(FakeStream(self.responses.pop(0)))


class RecordingResolver:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> tuple[ResolvedAddress, ...]:
        self.calls.append((host, port))
        value = self.answers.get(host)
        if value is None:
            raise OSError("no synthetic record")
        return tuple(value)  # type: ignore[arg-type]


def _resolved(*ips: str) -> tuple[ResolvedAddress, ...]:
    return tuple(ResolvedAddress(socket.AF_INET, ip, 443) for ip in ips)


def _response(
    status: int = 200,
    *,
    headers: list[tuple[str, str]] | None = None,
    body: bytes = b"",
) -> list[bytes]:
    reasons = {200: "OK", 204: "No Content", 500: "Internal Server Error"}
    lines = [f"HTTP/1.1 {status} {reasons.get(status, 'OK')}"]
    for name, value in headers or []:
        lines.append(f"{name}: {value}")
    lines.append(f"Content-Length: {len(body)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    return [head, body] if body else [head]


def _client(
    transport: ScriptedTransport,
    resolver: RecordingResolver,
    *,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    **limit_overrides: object,
) -> HttpReadClient:
    return HttpReadClient(
        [HttpEndpoint(HOST, targets=targets)],
        limits=HttpReadLimits(**limit_overrides),  # type: ignore[arg-type]
        resolver=resolver,
        backend_factory=transport,
        clock=FakeClock(),
    )


def _text_client(body: bytes = _TEXT, **limit_overrides: object) -> HttpReadClient:
    transport = ScriptedTransport(
        [
            _response(
                200,
                headers=[("Content-Type", "text/plain; charset=utf-8")],
                body=body,
            )
        ]
    )
    return _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}), **limit_overrides)


# ---------------------------------------------------------------------------
# Engine harness.
# ---------------------------------------------------------------------------


class SequenceProvider:
    """Return one scripted tool call once, then a final text answer."""

    provider_id = "http-read-tool-test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self, calls: Sequence[ToolCall]) -> None:
        self.calls = calls
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        observed = any(message.role == MessageRole.TOOL for message in request.messages)
        message = (
            Message(role=MessageRole.ASSISTANT, content=(TextContent(text="done"),))
            if observed
            else Message(role=MessageRole.ASSISTANT, tool_calls=tuple(self.calls))
        )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=message,
            finish_reason=FinishReason.STOP if observed else FinishReason.TOOL_CALLS,
        )


def principal(owner: object = OWNER) -> Principal:
    return Principal(
        owner_id=owner,  # type: ignore[arg-type]
        tenant_id=uuid4(),
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def config(
    names: tuple[str, ...],
    *,
    context: PolicyContext | None = None,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="http-read-tool-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=5,
        tool_names=names,
        permission_context=context,
        allow_legacy_unscoped_tools=False,
    )


def make_engine(provider: SequenceProvider, registry: ToolRegistry) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(ModelGateway(providers), registry, principal=principal())


def call(url: str, *, name: str = HTTP_READ_TOOL_NAME) -> ToolCall:
    return ToolCall(call_id="call-1", name=name, arguments={"url": url})


def invoke(tool: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    assert tool.executor is not None
    validated = tool.validate_input(arguments)
    output = tool.validate_output(tool.executor(validated))
    assert hasattr(output, "model_dump")
    payload = output.model_dump(mode="json")
    assert isinstance(payload, dict)
    return payload


def _url(path: str = "/doc") -> str:
    return f"https://{HOST}{path}"


# ---------------------------------------------------------------------------
# Normal mock model-tool-model dispatch.
# ---------------------------------------------------------------------------


async def test_engine_delivers_bounded_text_observation() -> None:
    client = _text_client()
    registry = ToolRegistry()
    register_http_read_tool(registry, client, owner_id=OWNER)
    provider = SequenceProvider((call(_url()),))

    result = await make_engine(provider, registry).run(
        config((HTTP_READ_TOOL_NAME,), context=PolicyContext(granted_scopes=_READ_SCOPES))
    )

    assert result.tool_results
    observation = result.tool_results[0]
    assert observation.is_error is False
    payload = observation.result
    assert isinstance(payload, dict)
    assert payload["status"] == HttpReadObservationStatus.OK.value
    assert payload["status_code"] == 200
    assert payload["content_type"] == "text/plain"
    assert payload["text"] == _TEXT.decode("utf-8")
    assert payload["sha256"] == hashlib.sha256(_TEXT).hexdigest()
    assert payload["byte_count"] == len(_TEXT)
    assert payload["denial"] is None
    # No transport internals, URL echo, headers or owner leave the handler.
    rendered = json.dumps(payload)
    assert HOST not in rendered
    assert PUBLIC_IP not in rendered
    assert str(OWNER) not in rendered
    assert "headers" not in payload
    assert "pinned_address" not in rendered
    assert "tls_server_name" not in rendered
    assert [schema.name for schema in provider.requests[0].tools] == [HTTP_READ_TOOL_NAME]


async def test_owner_mismatch_hides_schema_and_denies_dispatch() -> None:
    client = _text_client()
    registry = ToolRegistry()
    register_http_read_tool(registry, client, owner_id=OWNER)
    provider = SequenceProvider((call(_url()),))
    foreign = principal(owner=uuid4())

    result = await make_engine(provider, registry).run(
        config((HTTP_READ_TOOL_NAME,), context=PolicyContext(granted_scopes=_READ_SCOPES)),
        principal=foreign,
    )

    assert provider.requests[0].tools == ()
    assert result.tool_results[0].is_error is True
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"


async def test_missing_scope_hides_schema_and_denies_dispatch() -> None:
    client = _text_client()
    registry = ToolRegistry()
    register_http_read_tool(registry, client, owner_id=OWNER)
    provider = SequenceProvider((call(_url()),))

    result = await make_engine(provider, registry).run(
        config((HTTP_READ_TOOL_NAME,), context=PolicyContext())
    )

    assert provider.requests[0].tools == ()
    assert result.tool_results[0].is_error is True
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"


async def test_direct_executor_denies_without_existing_claim() -> None:
    registry = ToolRegistry()
    register_http_read_tool(registry, _text_client(), owner_id=OWNER)

    result = await ToolExecutor(registry).execute(call(_url()))

    assert result.is_error is True
    assert result.result["error_code"] == "tool_not_permitted"


# ---------------------------------------------------------------------------
# Exact URL policy before transport.
# ---------------------------------------------------------------------------


def test_unapproved_path_does_not_reach_resolver_or_transport() -> None:
    transport = ScriptedTransport([])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    tool = build_http_read_tool(_client(transport, resolver, targets=("/doc",)), owner_id=OWNER)

    payload = invoke(tool, {"url": _url("/private")})

    assert payload["status"] == HttpReadObservationStatus.DENIED.value
    assert payload["denial"]["code"] == HttpReadDenialCode.URL_REJECTED.value
    assert payload["status_code"] is None
    assert payload["text"] is None
    assert resolver.calls == []
    assert transport.calls == []


def test_unapproved_host_does_not_reach_resolver_or_transport() -> None:
    transport = ScriptedTransport([])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    tool = build_http_read_tool(_client(transport, resolver), owner_id=OWNER)

    payload = invoke(tool, {"url": "https://other.example/doc"})

    assert payload["denial"]["code"] == HttpReadDenialCode.URL_REJECTED.value
    assert resolver.calls == []
    assert transport.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://public.example/doc",
        "https://user:secret@public.example/doc",
        "https://public.example/doc#fragment",
        f"https://{HOST}/doc?",
        f"https://{HOST}/doc/../private",
    ],
)
def test_unsafe_url_forms_are_denied_without_transport(url: str) -> None:
    transport = ScriptedTransport([])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    tool = build_http_read_tool(_client(transport, resolver), owner_id=OWNER)

    payload = invoke(tool, {"url": url})

    assert payload["status"] == HttpReadObservationStatus.DENIED.value
    expected = (
        HttpReadDenialCode.UNSUPPORTED
        if url.startswith("http://")
        else HttpReadDenialCode.URL_REJECTED
    )
    assert payload["denial"]["code"] == expected.value
    assert transport.calls == []


# ---------------------------------------------------------------------------
# Unexpected response material is not forwarded.
# ---------------------------------------------------------------------------


def test_response_headers_and_cookies_are_not_forwarded() -> None:
    body = b"public text\n"
    transport = ScriptedTransport(
        [
            _response(
                200,
                headers=[
                    ("Content-Type", "text/plain"),
                    ("Set-Cookie", "session=COOKIE-SECRET"),
                    ("X-Api-Key", "KEY-SECRET"),
                    ("Server", "internal-host"),
                    ("X-Internal-Path", "/srv/private"),
                ],
                body=body,
            )
        ]
    )
    tool = build_http_read_tool(
        _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)})),
        owner_id=OWNER,
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["status"] == HttpReadObservationStatus.OK.value
    rendered = json.dumps(payload)
    for leaked in (
        "COOKIE-SECRET",
        "KEY-SECRET",
        "internal-host",
        "/srv/private",
        "set-cookie",
        "x-api-key",
        "headers",
    ):
        assert leaked not in rendered


def test_empty_url_is_refused_by_the_declared_schema() -> None:
    tool = build_http_read_tool(_text_client(), owner_id=OWNER)

    with pytest.raises(ToolValidationError):
        tool.validate_input({"url": ""})


@pytest.mark.parametrize("media_type", ["application/octet-stream", "text/html"])
def test_non_plain_text_content_type_is_denied_without_body(media_type: str) -> None:
    transport = ScriptedTransport(
        [
            _response(
                200,
                headers=[("Content-Type", media_type)],
                body=b"BINARY-SECRET",
            )
        ]
    )
    tool = build_http_read_tool(
        _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)})),
        owner_id=OWNER,
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["status"] == HttpReadObservationStatus.DENIED.value
    assert payload["denial"]["code"] == HttpReadDenialCode.RESPONSE_REJECTED.value
    assert payload["text"] is None
    assert "BINARY-SECRET" not in json.dumps(payload)


def test_missing_content_type_is_denied() -> None:
    transport = ScriptedTransport([_response(200, body=b"hello\n")])
    tool = build_http_read_tool(
        _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)})),
        owner_id=OWNER,
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["denial"]["code"] == HttpReadDenialCode.RESPONSE_REJECTED.value
    assert "hello" not in json.dumps(payload)


def test_oversized_content_type_is_denied_without_body() -> None:
    body = b"BODY-SECRET"

    class FixedResultClient(HttpReadClient):
        def __init__(self) -> None:
            self.result = HttpReadResult(
                requested_url=_url(),
                final_url=_url(),
                status_code=200,
                headers=(("content-type", "text/" + "a" * 200),),
                content_type="text/" + "a" * 200,
                body=body,
                sha256=hashlib.sha256(body).hexdigest(),
                byte_count=len(body),
                redirect_count=0,
                pinned_address=PUBLIC_IP,
                tls_server_name=HOST,
            )

        def read(self, url: str) -> HttpReadResult:
            del url
            return self.result

    tool = build_http_read_tool(FixedResultClient(), owner_id=OWNER)

    payload = invoke(tool, {"url": _url()})

    assert payload["denial"]["code"] == HttpReadDenialCode.RESPONSE_REJECTED.value
    assert payload["text"] is None
    assert "BODY-SECRET" not in json.dumps(payload)


def test_non_success_status_is_denied_without_body() -> None:
    transport = ScriptedTransport(
        [
            _response(
                500,
                headers=[("Content-Type", "text/plain")],
                body=b"INTERNAL-STACK-TRACE",
            )
        ]
    )
    tool = build_http_read_tool(
        _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)})),
        owner_id=OWNER,
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["denial"]["code"] == HttpReadDenialCode.RESPONSE_REJECTED.value
    assert "INTERNAL-STACK-TRACE" not in json.dumps(payload)


def test_non_utf8_or_control_content_is_denied_without_body() -> None:
    transport = ScriptedTransport(
        [
            _response(200, headers=[("Content-Type", "text/plain")], body=b"\xff\xfeBINARY"),
            _response(200, headers=[("Content-Type", "text/plain")], body=b"nul\x00byte"),
        ]
    )
    tool = build_http_read_tool(
        _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)})),
        owner_id=OWNER,
    )

    for _ in range(2):
        payload = invoke(tool, {"url": _url()})
        assert payload["denial"]["code"] == HttpReadDenialCode.RESPONSE_REJECTED.value
        assert payload["text"] is None
        assert "BINARY" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# Bounds.
# ---------------------------------------------------------------------------


def test_oversized_text_is_denied_by_the_tool_limit() -> None:
    transport = ScriptedTransport(
        [
            _response(
                200,
                headers=[("Content-Type", "text/plain")],
                body=b"x" * 4096,
            )
        ]
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    tool = build_http_read_tool(
        client,
        owner_id=OWNER,
        limits=HttpReadToolLimits(max_text_bytes=1024, max_output_bytes=8192),
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["denial"]["code"] == HttpReadDenialCode.LIMIT_EXCEEDED.value
    assert payload["text"] is None
    assert "xxxx" not in json.dumps(payload)


def test_output_ceiling_denies_text_that_would_exceed_it() -> None:
    transport = ScriptedTransport(
        [
            _response(
                200,
                headers=[("Content-Type", "text/plain")],
                body=b'"' * 60,
            )
        ]
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    tool = build_http_read_tool(
        client,
        owner_id=OWNER,
        limits=HttpReadToolLimits(max_text_bytes=64, max_output_bytes=128),
    )

    payload = invoke(tool, {"url": _url()})

    assert payload["denial"]["code"] == HttpReadDenialCode.LIMIT_EXCEEDED.value


# ---------------------------------------------------------------------------
# Construction and declared surface.
# ---------------------------------------------------------------------------


def test_building_does_not_register_and_registration_adds_exactly_one_tool() -> None:
    registry = ToolRegistry()
    client = _text_client()

    build_http_read_tool(client, owner_id=OWNER)
    assert registry.list() == ()

    register_http_read_tool(registry, client, owner_id=OWNER)
    tools = registry.list()
    assert [tool.name for tool in tools] == [HTTP_READ_TOOL_NAME]
    tool = tools[0]
    assert tool.side_effect is SideEffect.READ_ONLY
    assert tool.permission_scopes == _READ_SCOPES
    assert tool.owner_id == OWNER
    assert tool.max_output_bytes == HttpReadToolLimits().max_output_bytes
    schema = tool.input_model.model_json_schema()
    assert set(schema["properties"]) == {"url"}
    rendered = json.dumps(schema)
    assert HOST not in rendered
    assert str(OWNER) not in rendered


def test_limits_are_validated() -> None:
    with pytest.raises(HttpReadToolConfigurationError):
        HttpReadToolLimits(max_text_bytes=0)
    with pytest.raises(HttpReadToolConfigurationError):
        HttpReadToolLimits(max_text_bytes=2048, max_output_bytes=1024)


def test_builder_rejects_a_non_client_object() -> None:
    with pytest.raises(TypeError):
        build_http_read_tool("not-a-client", owner_id=OWNER)  # type: ignore[arg-type]


def test_builder_rejects_a_non_uuid_owner() -> None:
    with pytest.raises(TypeError):
        build_http_read_tool(_text_client(), owner_id="owner")  # type: ignore[arg-type]
