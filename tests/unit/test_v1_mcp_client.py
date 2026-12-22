"""MCP client tests: legacy/modern eras, transports, server requests and limits."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest

from yantra.integrations.mcp.adapter import (
    AdapterState,
    AuthorizedExternalCall,
    ExternalToolResult,
    ExternalToolStatus,
)
from yantra.integrations.mcp.client import (
    LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSION,
    ElicitationDecision,
    ElicitationRequest,
    McpClientAdapter,
    McpClientConfig,
    SamplingRequest,
    ServerRequest,
    ServerRequestDecision,
)
from yantra.integrations.mcp.errors import (
    ExternalProtocolError,
    ExternalTransportError,
    JsonRpcMalformedError,
    McpRoundTripLimitError,
    McpSessionClosedError,
)
from yantra.integrations.mcp.jsonrpc import parse_jsonrpc_message
from yantra.integrations.mcp.transport_http import HttpTransport, HttpTransportConfig
from yantra.integrations.mcp.transport_stdio import StdioTransport, StdioTransportConfig

OWNER = UUID("00000000-0000-0000-0000-000000000001")
DIGEST = "a" * 64
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mcp" / "fake_stdio_server.py"


def make_config(**overrides: Any) -> McpClientConfig:
    defaults: dict[str, Any] = {
        "namespace": "srv",
        "server_id": "fake",
        "allowed_versions": (LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION),
        "protocol_version": LEGACY_PROTOCOL_VERSION,
    }
    defaults.update(overrides)
    return McpClientConfig(**defaults)


def make_transport(
    tmp_path: Path,
    *,
    mode: str = "legacy",
    version: str | None = None,
    oversized: bool = False,
) -> StdioTransport:
    argv: list[str] = [sys.executable, str(FIXTURE), "--mode", mode]
    if version is not None:
        argv.extend(["--version", version])
    if oversized:
        argv.append("--oversized")
    return StdioTransport(StdioTransportConfig(argv=tuple(argv), cwd=tmp_path))


def make_call(
    tool: str = "srv.echo",
    arguments: dict[str, Any] | None = None,
    execution_id: str = "exec-1",
) -> AuthorizedExternalCall:
    return AuthorizedExternalCall(
        execution_id=execution_id,
        tool=tool,
        pinned_digest=DIGEST,
        arguments=arguments if arguments is not None else {"q": "hi"},
        owner_id=OWNER,
        tenant_id=OWNER,
    )


def deadline(seconds: float = 10.0) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def text_payload(result: ExternalToolResult) -> Any:
    assert isinstance(result.content, list)
    first = result.content[0]
    assert isinstance(first, dict)
    text = first["text"]
    assert isinstance(text, str)
    return json.loads(text)


class FakeTokenProvider:
    def __init__(self, token: str | None = "tok-123") -> None:
        self.token = token
        self.audiences: list[str] = []

    async def token_for(self, resource: str) -> str | None:
        self.audiences.append(resource)
        return self.token


class AllowElicitationPolicy:
    async def authorize(self, request: ServerRequest) -> ServerRequestDecision:
        return ServerRequestDecision(allow=request.method == "elicitation/create")


class AllowRootsPolicy:
    async def authorize(self, request: ServerRequest) -> ServerRequestDecision:
        return ServerRequestDecision(allow=request.method == "roots/list", result=[])


class FakeElicitation:
    def __init__(self) -> None:
        self.requests: list[ElicitationRequest] = []

    async def request_input(self, request: ElicitationRequest) -> ElicitationDecision:
        self.requests.append(request)
        return ElicitationDecision(accepted=True, content={"confirmed": True})


class RecordingSampling:
    def __init__(self) -> None:
        self.requests: list[SamplingRequest] = []

    async def create_message(self, request: SamplingRequest) -> Any:
        self.requests.append(request)
        return {"role": "assistant", "content": {"type": "text", "text": "ok"}}


async def test_stdio_legacy_handshake_pagination_and_call(tmp_path: Path) -> None:
    adapter = McpClientAdapter(make_config(), make_transport(tmp_path))
    try:
        page_one = await adapter.discover(limit=10, cursor=None)
        assert [tool.name for tool in page_one.tools] == ["echo"]
        assert page_one.next_cursor == "1"

        page_two = await adapter.discover(limit=10, cursor="1")
        assert [tool.name for tool in page_two.tools] == [
            "fail",
            "sample",
            "elicit_twice",
            "roundtrip",
            "exit",
        ]
        assert page_two.next_cursor is None

        result = await adapter.invoke(make_call(), deadline())
        assert result.status is ExternalToolStatus.SUCCEEDED
        payload = text_payload(result)
        assert payload == {"name": "echo", "arguments": {"q": "hi"}}

        failed = await adapter.invoke(make_call("srv.fail", execution_id="exec-2"), deadline())
        assert failed.status is ExternalToolStatus.FAILED
        assert failed.error_class == "tool_error"
        assert adapter.server_identity is not None
        assert adapter.server_identity.protocol_version == LEGACY_PROTOCOL_VERSION
    finally:
        await adapter.aclose()


async def test_stdio_modern_era_uses_server_discover(tmp_path: Path) -> None:
    config = make_config(protocol_version=MODERN_PROTOCOL_VERSION)
    adapter = McpClientAdapter(config, make_transport(tmp_path, mode="modern"))
    try:
        page = await adapter.discover(limit=5, cursor=None)
        assert [tool.name for tool in page.tools] == ["echo"]
        assert adapter.server_identity is not None
        assert adapter.server_identity.protocol_version == MODERN_PROTOCOL_VERSION
    finally:
        await adapter.aclose()


async def test_modern_http_never_sends_initialize_and_sets_version_header() -> None:
    requests: list[httpx.Request] = []
    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = json.loads(request.content)
        bodies.append(body)
        method = body.get("method")
        if method == "server/discover":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": MODERN_PROTOCOL_VERSION,
                        "serverInfo": {"name": "http-fake", "version": "1"},
                    },
                },
            )
        if method == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "tools": [
                            {
                                "name": "echo",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    },
                },
            )
        if method == "tools/call":
            assert body["params"]["name"] == "echo"
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [{"type": "text", "text": "ok"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(500, json={"error": "unexpected"})

    resource = "https://mcp.example.test/mcp"
    provider = FakeTokenProvider()
    config = HttpTransportConfig(url=resource, resource=resource)
    transport = HttpTransport(
        config, token_provider=provider, http_transport=httpx.MockTransport(handler)
    )
    adapter = McpClientAdapter(make_config(protocol_version=MODERN_PROTOCOL_VERSION), transport)
    try:
        page = await adapter.discover(limit=10, cursor=None)
        assert [tool.name for tool in page.tools] == ["echo"]
        result = await adapter.invoke(make_call(), deadline())
        assert result.status is ExternalToolStatus.SUCCEEDED
    finally:
        await adapter.aclose()

    methods = [body.get("method") for body in bodies]
    assert methods == ["server/discover", "tools/list", "tools/call"]
    assert "initialize" not in methods
    assert all(
        request.headers.get("mcp-protocol-version") == MODERN_PROTOCOL_VERSION
        for request in requests
    )
    assert all(request.headers.get("authorization") == "Bearer tok-123" for request in requests)
    assert all(request.url == httpx.URL(resource) for request in requests)
    assert provider.audiences == [resource, resource, resource]


async def test_legacy_http_keeps_session_id_header() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"mcp-session-id": "sess-123"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "protocolVersion": LEGACY_PROTOCOL_VERSION,
                        "serverInfo": {"name": "http-fake", "version": "1"},
                    },
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}},
            )
        return httpx.Response(500)

    transport = HttpTransport(
        HttpTransportConfig(url="https://mcp.example.test/mcp"),
        http_transport=httpx.MockTransport(handler),
    )
    adapter = McpClientAdapter(make_config(), transport)
    try:
        await adapter.discover(limit=1, cursor=None)
    finally:
        await adapter.aclose()
    methods = [json.loads(request.content).get("method") for request in requests]
    assert methods == ["initialize", "notifications/initialized", "tools/list"]
    assert requests[0].headers.get("mcp-session-id") is None
    assert requests[1].headers.get("mcp-session-id") == "sess-123"
    assert requests[2].headers.get("mcp-session-id") == "sess-123"
    assert all(
        request.headers.get("mcp-protocol-version") == LEGACY_PROTOCOL_VERSION
        for request in requests
    )


async def test_http_redirect_not_followed_and_token_not_sent_elsewhere() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    resource = "https://mcp.example.test/mcp"
    provider = FakeTokenProvider()
    transport = HttpTransport(
        HttpTransportConfig(url=resource, resource=resource),
        token_provider=provider,
        http_transport=httpx.MockTransport(handler),
    )
    adapter = McpClientAdapter(make_config(protocol_version=MODERN_PROTOCOL_VERSION), transport)
    with pytest.raises(ExternalTransportError):
        await adapter.discover(limit=5, cursor=None)
    await adapter.aclose()

    assert len(requests) == 1
    assert requests[0].url == httpx.URL(resource)
    assert provider.audiences == [resource]


async def test_server_choosing_unsupported_version_is_rejected(tmp_path: Path) -> None:
    adapter = McpClientAdapter(make_config(), make_transport(tmp_path, version="1999-01-01"))
    try:
        with pytest.raises(ExternalProtocolError):
            await adapter.discover(limit=5, cursor=None)
        status = await adapter.health()
        assert status.state is AdapterState.UNAVAILABLE
    finally:
        await adapter.aclose()


async def test_oversized_message_is_rejected(tmp_path: Path) -> None:
    adapter = McpClientAdapter(make_config(), make_transport(tmp_path, oversized=True))
    try:
        with pytest.raises(JsonRpcMalformedError):
            await adapter.discover(limit=5, cursor=None)
    finally:
        await adapter.aclose()

    with pytest.raises(JsonRpcMalformedError):
        parse_jsonrpc_message(b"{" + b"x" * (4 * 1024 * 1024 + 1) + b"}")


async def test_sampling_request_denied_by_default(tmp_path: Path) -> None:
    sampling = RecordingSampling()
    adapter = McpClientAdapter(
        make_config(),
        make_transport(tmp_path),
        sampling_host=sampling,
    )
    try:
        result = await adapter.invoke(make_call("srv.sample"), deadline())
    finally:
        await adapter.aclose()
    assert result.status is ExternalToolStatus.SUCCEEDED
    payload = text_payload(result)
    assert payload["sampling_error_code"] == -32601
    assert payload["has_result"] is False
    assert sampling.requests == []


async def test_elicitation_duplicate_continuation_rejected(tmp_path: Path) -> None:
    elicitation = FakeElicitation()
    adapter = McpClientAdapter(
        make_config(),
        make_transport(tmp_path),
        policy=AllowElicitationPolicy(),
        elicitation=elicitation,
    )
    try:
        result = await adapter.invoke(make_call("srv.elicit_twice"), deadline())
    finally:
        await adapter.aclose()
    assert result.status is ExternalToolStatus.SUCCEEDED
    payload = text_payload(result)
    assert payload["first_result"] == {
        "action": "accept",
        "content": {"confirmed": True},
    }
    assert payload["second_error_code"] == -32603
    assert len(elicitation.requests) == 1
    assert elicitation.requests[0].continuation_token == "tok-1"


async def test_round_trip_cap_cancels_and_closes_session(tmp_path: Path) -> None:
    config = make_config(max_round_trips_per_request=2)
    adapter = McpClientAdapter(
        config,
        make_transport(tmp_path),
        policy=AllowRootsPolicy(),
    )
    try:
        with pytest.raises(McpRoundTripLimitError):
            await adapter.invoke(make_call("srv.roundtrip"), deadline())
        status = await adapter.health()
        assert status.state is AdapterState.UNAVAILABLE
    finally:
        await adapter.aclose()


async def test_disconnect_marks_unavailable_and_invoke_raises_transport_error(
    tmp_path: Path,
) -> None:
    adapter = McpClientAdapter(make_config(), make_transport(tmp_path), auto_reconnect=False)
    try:
        with pytest.raises(ExternalTransportError):
            await adapter.invoke(make_call("srv.exit"), deadline())
        status = await adapter.health()
        assert status.state is AdapterState.UNAVAILABLE
        with pytest.raises(McpSessionClosedError):
            await adapter.invoke(make_call("srv.echo"), deadline())
    finally:
        await adapter.aclose()
