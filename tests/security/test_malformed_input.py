"""Malformed input is rejected by each external-facing validation boundary."""

from __future__ import annotations

import asyncio
import hashlib
import struct
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from yantra.config import (
    ConfigError,
    ConfigLayer,
    ConfigRegistry,
    RawSecretRejectedError,
    UnknownConfigKeyError,
    parse_config_document,
)
from yantra.inspector.server import InspectorServer
from yantra.integrations.mcp.errors import JsonRpcMalformedError
from yantra.integrations.mcp.jsonrpc import parse_jsonrpc_message
from yantra.remote.contracts import (
    BindingState,
    DecisionOutcome,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteScope,
)
from yantra.remote.ingress import RemoteIngress, RemoteScopePolicy, ReplayLedger
from yantra.runtime.service.ipc import (
    IpcProtocolError,
    RequestValidationError,
    parse_protocol_version,
    read_frame,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Service IPC framing
# ---------------------------------------------------------------------------


def _reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


@pytest.mark.parametrize(
    "raw",
    [
        struct.pack(">I", 0),
        struct.pack(">I", 1024 * 1024 + 1),
        struct.pack(">I", 2) + b"[]",
    ],
)
async def test_ipc_read_frame_rejects_invalid_lengths(raw: bytes) -> None:
    with pytest.raises(IpcProtocolError):
        await read_frame(_reader(raw))


@pytest.mark.parametrize(
    "body",
    [
        b"{not json",
        b"[1, 2, 3]",
        b'"a string"',
        b"\xff\xfe",
    ],
)
async def test_ipc_read_frame_rejects_malformed_payloads(body: bytes) -> None:
    raw = struct.pack(">I", len(body)) + body
    with pytest.raises(IpcProtocolError):
        await read_frame(_reader(raw))


@pytest.mark.parametrize("version", [None, 1, "", "1", "1.0.0", "v1.0", "1.x"])
def test_ipc_protocol_version_rejects_malformed_version(version: object) -> None:
    with pytest.raises(RequestValidationError):
        parse_protocol_version(version)


# ---------------------------------------------------------------------------
# Remote relay ingress
# ---------------------------------------------------------------------------


def _binding() -> RelayBinding:
    return RelayBinding(
        binding_id="binding-1",
        instance_id="instance-1",
        owner_ref="owner-1",
        channel=RemoteChannel.TELEGRAM,
        user_id="user-1",
        allowed_chat_id="chat-1",
        granted_remote_scopes=frozenset(RemoteScope),
        state=BindingState.ACTIVE,
        created_at=NOW,
        revoked_at=None,
    )


def _ingress() -> RemoteIngress:
    binding = _binding()
    return RemoteIngress(
        "instance-1",
        {binding.binding_id: binding},
        RemoteScopePolicy(),
        ReplayLedger(lambda: NOW),
        lambda: NOW,
    )


def test_relay_ingress_rejects_tampered_body_digest() -> None:
    body = b"summarize inbox"
    envelope = RemoteEnvelope(
        schema_version=1,
        envelope_id="env-1",
        channel=RemoteChannel.TELEGRAM,
        platform_event_id="event-1",
        platform_user_id="user-1",
        chat_id="chat-1",
        binding_id="binding-1",
        instance_id="instance-1",
        command=RemoteCommand.START,
        issued_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        correlation_id="corr-1",
        nonce="nonce-1",
        sequence=1,
        body_digest=hashlib.sha256(body).hexdigest(),
    )
    decision = _ingress().accept(envelope, b"tampered body")
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "body_digest_mismatch"


def test_relay_ingress_rejects_unsupported_schema_before_dispatch() -> None:
    body = b"summarize inbox"
    envelope = RemoteEnvelope(
        schema_version=99,
        envelope_id="env-1",
        channel=RemoteChannel.TELEGRAM,
        platform_event_id="event-1",
        platform_user_id="user-1",
        chat_id="chat-1",
        binding_id="binding-1",
        instance_id="instance-1",
        command=RemoteCommand.START,
        issued_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        correlation_id="corr-1",
        nonce="nonce-1",
        sequence=1,
        body_digest=hashlib.sha256(body).hexdigest(),
    )
    decision = _ingress().accept(envelope, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "unsupported_schema_version"


# ---------------------------------------------------------------------------
# MCP JSON-RPC
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[]",
        b'{"jsonrpc": "1.0", "method": "tools/list"}',
        b'{"jsonrpc": "2.0", "method": ""}',
        b'{"jsonrpc": "2.0", "method": "tools/list", "params": []}',
        b'{"jsonrpc": "2.0", "method": "x", "id": true}',
        b'{"jsonrpc": "2.0", "method": "x", "id": 99999999999999999999}',
        b'{"jsonrpc": "2.0", "id": 1, "result": {}, "error": {"code": -32000}}',
        b'{"jsonrpc": "2.0", "id": 1, "error": {"code": 1}}',
        b"NaN",
    ],
)
def test_mcp_jsonrpc_parser_rejects_malformed_messages(raw: bytes) -> None:
    with pytest.raises(JsonRpcMalformedError):
        parse_jsonrpc_message(raw)


def test_mcp_jsonrpc_parser_drops_unbounded_error_text() -> None:
    parsed = parse_jsonrpc_message(
        b'{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "secret"}}'
    )
    assert parsed["error"] == {"code": -32000}


# ---------------------------------------------------------------------------
# Inspector HTTP
# ---------------------------------------------------------------------------


class _NoReadInspectorClient:
    async def events_page(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("malformed requests must not read events")

    async def run_status(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise AssertionError("malformed requests must not read status")


async def _raw_status(port: int, raw: bytes) -> int:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await reader.read()
    writer.close()
    await writer.wait_closed()
    head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    if not lines or not lines[0].startswith("HTTP/"):
        return 0
    return int(lines[0].split(" ")[1])


async def test_inspector_rejects_malformed_http_requests() -> None:
    server = InspectorServer(
        _NoReadInspectorClient(),  # type: ignore[arg-type]
        session_id=str(uuid4()),
        run_id=str(uuid4()),
        port=0,
    )
    await server.start()
    try:
        token = server.token
        port = server.bound_port
        malformed = [
            b"BAD\r\n\r\n",
            b"GET / HTTP/1.1\r\nBrokenHeader\r\n\r\n",
            b"GET / HTTP/2.0\r\nHost: 127.0.0.1\r\n\r\n",
            (f"GET http://evil.example/x HTTP/1.1\r\nAuthorization: Bearer {token}\r\n\r\n").encode(
                "ascii"
            ),
            (
                f"GET /api/runs/x/y/timeline#frag HTTP/1.1\r\nAuthorization: Bearer {token}\r\n\r\n"
            ).encode("ascii"),
        ]
        for raw in malformed:
            assert await _raw_status(port, raw) == 400
        assert await _raw_status(port, b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n") == 401
    finally:
        await server.close()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document",
    [
        "{not valid json",
        '{"runtime": "not-an-object"}',
        '{"runtime": {"max_parallel_tasks": -1}}',
    ],
)
def test_config_document_rejects_malformed_documents(document: str) -> None:
    with pytest.raises(ConfigError):
        parsed = parse_config_document(document)
        ConfigRegistry(
            layers={ConfigLayer.OWNER: parsed},
            host_detector=lambda: {},
        )


def test_config_rejects_unknown_keys_and_smuggled_raw_secrets() -> None:
    with pytest.raises(UnknownConfigKeyError):
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"runtime": {"unknown_key": 1}}},
            host_detector=lambda: {},
        )
    secret = "sk-MALFORMED-CONFIG-CANARY-1234567890"
    with pytest.raises(RawSecretRejectedError) as excinfo:
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"providers": [{"id": "chosen", "credential_ref": secret}]}},
            host_detector=lambda: {},
        )
    assert secret not in str(excinfo.value)
