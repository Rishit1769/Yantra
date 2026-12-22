"""Red-first tests for the optional stdlib inspector server and CLI command."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

import yantra.cli as cli
from yantra.inspector.server import (
    InspectorConfigurationError,
    InspectorServer,
    is_loopback_host,
)
from yantra.runtime.service.ipc import ServiceAuthorizationError

SECRET = "server-secret-canary-9b2c"
SESSION_ID = str(uuid4())
RUN_ID = str(uuid4())


def _events() -> list[dict[str, object]]:
    return [
        {
            "sequence": 1,
            "event_type": "run.created",
            "occurred_at": "2026-01-01T00:00:00+00:00",
            "session_id": SESSION_ID,
            "run_id": RUN_ID,
            "agent_id": "agent-1",
            "metadata": {"parent_run_id": str(uuid4()), "api_key": SECRET},
            "payload": {"api_key": SECRET},
        },
        {
            "sequence": 2,
            "event_type": "run.started",
            "occurred_at": "2026-01-01T00:00:01+00:00",
            "session_id": SESSION_ID,
            "run_id": RUN_ID,
            "state": "running",
        },
        {
            "sequence": 3,
            "event_type": "tool.call_requested",
            "occurred_at": "2026-01-01T00:00:02+00:00",
            "session_id": SESSION_ID,
            "run_id": RUN_ID,
            "call_id": "call-1",
            "tool_name": "<script>alert(1)</script>",
            "payload": {"arguments": {"token": SECRET}},
        },
        {
            "sequence": 4,
            "event_type": "tool.execution_completed",
            "occurred_at": "2026-01-01T00:00:03+00:00",
            "session_id": SESSION_ID,
            "run_id": RUN_ID,
            "execution_id": "exec-1",
            "result": {
                "call_id": "call-1",
                "name": "<script>alert(1)</script>",
                "result": SECRET,
                "is_error": False,
            },
        },
        {
            "sequence": 5,
            "event_type": "run.failed",
            "occurred_at": "2026-01-01T00:00:04+00:00",
            "session_id": SESSION_ID,
            "run_id": RUN_ID,
            "state": "failed",
            "error_code": "provider_error",
            "termination_reason": "error",
            "message": f"failed with api_key={SECRET}",
        },
    ]


class FakeInspectorClient:
    def __init__(self) -> None:
        self.events = _events()
        self.status: dict[str, object] = {
            "run_id": RUN_ID,
            "state": "running",
            "done": False,
            "cursor": 5,
        }
        self.page_calls = 0
        self.status_calls = 0
        self.error: Exception | None = None

    async def events_page(
        self,
        run_id: object,
        session_id: object,
        *,
        after_sequence: int = 0,
        limit: int = 256,
    ) -> dict[str, object]:
        self.page_calls += 1
        if self.error is not None:
            raise self.error
        remaining = [
            event
            for event in self.events
            if type(event.get("sequence")) is int and int(event["sequence"]) > after_sequence  # type: ignore[arg-type]
        ]
        batch = remaining[:limit]
        cursor = after_sequence
        if batch:
            last = batch[-1].get("sequence")
            if type(last) is int:
                cursor = last
        return {"events": batch, "cursor": cursor, "has_more": len(remaining) > len(batch)}

    async def run_status(self, run_id: object, session_id: object) -> dict[str, object]:
        self.status_calls += 1
        if self.error is not None:
            raise self.error
        return self.status

    async def aclose(self) -> None:
        return None


async def _request(
    port: int,
    path: str,
    *,
    token: str | None = None,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1"]
    if token is not None:
        lines.append(f"Authorization: Bearer {token}")
    if headers:
        for name, value in headers.items():
            lines.append(f"{name}: {value}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    await writer.drain()
    data = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, _, body = data.partition(b"\r\n\r\n")
    head_lines = head.decode("latin-1").split("\r\n")
    status_code = int(head_lines[0].split(" ")[1])
    parsed_headers: dict[str, str] = {}
    for line in head_lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            parsed_headers[name.strip().lower()] = value.strip()
    return status_code, parsed_headers, body


async def _start_server(client: FakeInspectorClient, **kwargs: object) -> InspectorServer:
    options: dict[str, object] = {
        "session_id": SESSION_ID,
        "run_id": RUN_ID,
        "port": 0,
    }
    options.update(kwargs)
    server = InspectorServer(client, **options)  # type: ignore[arg-type]
    await server.start()
    return server


def test_server_rejects_missing_and_wrong_token() -> None:
    async def _main() -> None:
        client = FakeInspectorClient()
        server = await _start_server(client)
        try:
            port = server.bound_port
            status, headers, _ = await _request(port, "/")
            assert status == 401
            assert "bearer" in headers.get("www-authenticate", "").lower()
            assert headers.get("cache-control") == "no-store"
            assert headers.get("x-content-type-options") == "nosniff"
            assert "default-src 'none'" in headers.get("content-security-policy", "")
            assert not any(name.startswith("access-control-") for name in headers)

            status, _, _ = await _request(port, "/", token="wrong-token")
            assert status == 401
            status, _, _ = await _request(
                port,
                f"/api/runs/{SESSION_ID}/{RUN_ID}/timeline",
                headers={"Authorization": f"Basic {server.token}"},
            )
            assert status == 401
            assert client.page_calls == 0
        finally:
            await server.close()

    asyncio.run(_main())


def test_server_endpoints_are_authenticated_get_only_and_redacted() -> None:
    async def _main() -> None:
        client = FakeInspectorClient()
        server = await _start_server(client)
        try:
            port = server.bound_port
            token = server.token
            assert len(token) >= 32
            base = f"/api/runs/{SESSION_ID}/{RUN_ID}"

            timeline_status, timeline_headers, timeline_body = await _request(
                port, f"{base}/timeline", token=token
            )
            assert timeline_status == 200
            assert timeline_headers["content-type"].startswith("application/json")
            assert timeline_headers["cache-control"] == "no-store"
            assert timeline_headers["x-content-type-options"] == "nosniff"
            assert "default-src 'none'" in timeline_headers["content-security-policy"]
            assert not any(name.startswith("access-control-") for name in timeline_headers)
            timeline = json.loads(timeline_body)
            assert len(timeline["timeline"]) == 5
            assert SECRET not in timeline_body.decode("utf-8")
            assert client.page_calls == 1

            for view in ("dag", "tools", "cost", "failures"):
                status, _, body = await _request(port, f"{base}/{view}", token=token)
                assert status == 200
                assert SECRET not in body.decode("utf-8")
            assert client.page_calls == 5

            cost = json.loads((await _request(port, f"{base}/cost", token=token))[2])
            assert cost["cost"]["cost_usd"] is None
            assert cost["cost"]["usage_available"] is False

            export_query = (
                f"{base}/export?types=run.started,run.failed"
                "&since=2026-01-01T00:00:01%2B00:00"
                "&until=2026-01-01T00:00:04%2B00:00"
            )
            status, _, body = await _request(port, export_query, token=token)
            assert status == 200
            exported = json.loads(body)
            assert exported["count"] == 2
            assert [entry["event_type"] for entry in exported["events"]] == [
                "run.started",
                "run.failed",
            ]
            assert SECRET not in body.decode("utf-8")

            bad_type, _, _ = await _request(port, f"{base}/export?types=Bad!", token=token)
            assert bad_type == 400
            bad_time, _, _ = await _request(port, f"{base}/export?since=not-a-time", token=token)
            assert bad_time == 400

            post_status, post_headers, _ = await _request(
                port, f"{base}/timeline", token=token, method="POST"
            )
            assert post_status == 405
            assert post_headers["allow"] == "GET"

            wrong_run = str(uuid4())
            missing, _, _ = await _request(
                port, f"/api/runs/{SESSION_ID}/{wrong_run}/timeline", token=token
            )
            assert missing == 404
        finally:
            await server.close()

    asyncio.run(_main())


def test_server_html_page_escapes_output_and_excludes_secrets() -> None:
    async def _main() -> None:
        client = FakeInspectorClient()
        server = await _start_server(client)
        try:
            port = server.bound_port
            token = server.token
            status, headers, landing = await _request(port, "/", token=token)
            assert status == 200
            assert headers["content-type"].startswith("text/html")
            assert headers["x-content-type-options"] == "nosniff"
            run_path = f"/runs/{SESSION_ID}/{RUN_ID}"
            assert run_path in landing.decode("utf-8")

            status, headers, body = await _request(port, run_path, token=token)
            assert status == 200
            assert "default-src 'none'" in headers["content-security-policy"]
            text = body.decode("utf-8")
            assert SECRET not in text
            assert "<script>alert(1)</script>" not in text
            assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
            assert client.page_calls == 1
            assert client.status_calls == 1
        finally:
            await server.close()

    asyncio.run(_main())


def test_server_maps_authorization_failures_to_403() -> None:
    async def _main() -> None:
        client = FakeInspectorClient()
        client.error = ServiceAuthorizationError("session is not available for this principal")
        server = await _start_server(client)
        try:
            status, _, body = await _request(
                server.bound_port,
                f"/api/runs/{SESSION_ID}/{RUN_ID}/timeline",
                token=server.token,
            )
            assert status == 403
            assert SECRET not in body.decode("utf-8")
        finally:
            await server.close()

    asyncio.run(_main())


def test_non_loopback_binding_requires_tls(tmp_path) -> None:
    client = FakeInspectorClient()
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("192.168.1.20") is False

    with pytest.raises(InspectorConfigurationError):
        InspectorServer(
            client,
            session_id=SESSION_ID,
            run_id=RUN_ID,
            host="0.0.0.0",
            port=0,
        )
    with pytest.raises(InspectorConfigurationError):
        InspectorServer(
            client,
            session_id=SESSION_ID,
            run_id=RUN_ID,
            host="192.168.1.20",
            port=0,
            tls_cert=tmp_path / "missing.crt",
            tls_key=tmp_path / "missing.key",
        )
    with pytest.raises(InspectorConfigurationError):
        InspectorServer(
            client,
            session_id=SESSION_ID,
            run_id=RUN_ID,
            host="127.0.0.1",
            port=0,
            tls_cert=tmp_path / "missing.crt",
        )
    with pytest.raises(InspectorConfigurationError):
        InspectorServer(client, session_id="not-a-uuid", run_id=RUN_ID, port=0)


def test_cli_registers_inspect_and_dispatches_arguments(monkeypatch) -> None:
    with pytest.raises(SystemExit) as help_exit:
        cli.run_cli(["--help"])
    assert help_exit.value.code == 0

    captured: dict[str, object] = {}

    def fake_run(connect: object, **kwargs: object) -> int:
        captured["connect"] = connect
        captured.update(kwargs)
        return 0

    monkeypatch.setattr("yantra.inspector.server.run_inspect_command", fake_run)
    session_id = str(uuid4())
    run_id = str(uuid4())
    result = cli.run_cli(
        [
            "inspect",
            session_id,
            run_id,
            "--host",
            "127.0.0.1",
            "--port",
            "9001",
        ]
    )
    assert result == 0
    assert captured["session_id"] == session_id
    assert captured["run_id"] == run_id
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 9001
    assert captured["tls_cert"] is None
    assert captured["tls_key"] is None
    assert callable(captured["connect"])

    with pytest.raises(SystemExit) as invalid:
        cli.run_cli(["inspect", "not-a-uuid", run_id])
    assert invalid.value.code == 2
