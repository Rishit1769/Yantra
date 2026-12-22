"""Explicitly opened, loopback-by-default HTTP inspector over service reads.

Only the Python standard library is used. Every request requires a bearer token
generated at startup (compared with ``hmac.compare_digest``), endpoints are GET
only, no CORS headers are emitted, and every read re-fetches redacted events
through the runtime service client so the service reauthorizes the read.
Binding a non-loopback host is refused unless TLS certificate and key paths
are supplied.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import html
import ipaddress
import json
import secrets
import ssl
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from yantra.cli_events import render_status
from yantra.cli_runtime import CliServiceError, ServiceClient
from yantra.inspector.export import MAX_EXPORT_BYTES, MAX_EXPORT_EVENTS, export_events
from yantra.inspector.projection import (
    fetch_run_events,
    project_cost,
    project_dag,
    project_failures,
    project_timeline,
    project_tools,
)
from yantra.runtime.service.ipc import RuntimeServiceError, ServiceAuthorizationError

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765
_REQUEST_TIMEOUT_SECONDS = 10.0
_MAX_REQUEST_BYTES = 16 * 1024
_MAX_QUERY_FIELDS = 20
_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)
_VIEWS = ("timeline", "dag", "tools", "cost", "failures", "export")
_REASONS: dict[int, str] = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    500: "Internal Server Error",
    502: "Bad Gateway",
}


class InspectorConfigurationError(ValueError):
    """The inspector server configuration was refused."""


def is_loopback_host(host: str) -> bool:
    """Return whether a bind host is loopback or the localhost name."""
    candidate = host.strip()
    if candidate.lower() == "localhost":
        return True
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _normalize_uuid(value: str, label: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise InspectorConfigurationError(f"{label} must be a UUID") from exc


class InspectorServer:
    """Scoped HTTP server for one run's redacted inspector projections."""

    def __init__(
        self,
        client: ServiceClient,
        *,
        session_id: str,
        run_id: str,
        host: str = _DEFAULT_HOST,
        port: int = _DEFAULT_PORT,
        tls_cert: str | Path | None = None,
        tls_key: str | Path | None = None,
        token: str | None = None,
        max_events: int = MAX_EXPORT_EVENTS,
        max_bytes: int = MAX_EXPORT_BYTES,
        page_limit: int = 256,
    ) -> None:
        self._client = client
        self.session_id = _normalize_uuid(session_id, "session_id")
        self.run_id = _normalize_uuid(run_id, "run_id")
        if not host.strip():
            raise InspectorConfigurationError("host must not be empty")
        if type(port) is not int or not 0 <= port <= 65535:
            raise InspectorConfigurationError("port must be between 0 and 65535")
        if (tls_cert is None) != (tls_key is None):
            raise InspectorConfigurationError("TLS requires both a certificate path and a key path")
        if not is_loopback_host(host) and (tls_cert is None or tls_key is None):
            raise InspectorConfigurationError(
                "refusing non-loopback binding without TLS certificate and key paths"
            )
        if tls_cert is not None and tls_key is not None:
            cert_path = Path(tls_cert)
            key_path = Path(tls_key)
            if not cert_path.is_file() or not key_path.is_file():
                raise InspectorConfigurationError("TLS certificate or key file is not readable")
        self.host = host.strip()
        self.port = port
        self._tls_cert = tls_cert
        self._tls_key = tls_key
        self._token = token if token is not None and token else secrets.token_urlsafe(32)
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._page_limit = page_limit
        self._server: asyncio.AbstractServer | None = None
        self._bound_port: int | None = None

    @property
    def token(self) -> str:
        """Ephemeral bearer token required on every request."""
        return self._token

    @property
    def bound_port(self) -> int:
        """Bound TCP port after ``start()`` (useful with an ephemeral port)."""
        if self._bound_port is None:
            raise RuntimeError("inspector server is not started")
        return self._bound_port

    @property
    def url(self) -> str:
        """Base URL without any token."""
        scheme = "https" if self._tls_cert is not None else "http"
        port = self._bound_port if self._bound_port is not None else self.port
        host = self.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{scheme}://{host}:{port}"

    async def start(self) -> None:
        """Bind and begin serving; must only run when explicitly opened."""
        if self._server is not None:
            raise RuntimeError("inspector server is already started")
        ssl_context: ssl.SSLContext | None = None
        if self._tls_cert is not None and self._tls_key is not None:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
            ssl_context.load_cert_chain(certfile=str(self._tls_cert), keyfile=str(self._tls_key))
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self.host,
            port=self.port,
            ssl=ssl_context,
            limit=_MAX_REQUEST_BYTES,
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])

    async def serve_forever(self) -> None:
        server = self._server
        if server is None:
            raise RuntimeError("inspector server is not started")
        await server.serve_forever()

    async def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await self._serve_request(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception:
            with contextlib.suppress(Exception):
                await self._write_response(
                    writer,
                    500,
                    body=b'{"error":"internal_error"}',
                    content_type="application/json",
                )
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _serve_request(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"), timeout=_REQUEST_TIMEOUT_SECONDS
            )
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            return
        if len(raw) > _MAX_REQUEST_BYTES:
            await self._send_error(writer, 400, "request_too_large")
            return
        try:
            head = raw.decode("latin-1").split("\r\n\r\n", 1)[0]
            lines = head.split("\r\n")
            if not lines:
                await self._send_error(writer, 400, "malformed_request")
                return
            request_parts = lines[0].split(" ")
            if len(request_parts) != 3:
                await self._send_error(writer, 400, "malformed_request")
                return
            method, target, version = request_parts
            if version not in ("HTTP/1.1", "HTTP/1.0"):
                await self._send_error(writer, 400, "unsupported_http_version")
                return
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                if ":" not in line:
                    await self._send_error(writer, 400, "malformed_header")
                    return
                name, value = line.split(":", 1)
                key = name.strip().lower()
                if not key:
                    await self._send_error(writer, 400, "malformed_header")
                    return
                headers[key] = value.strip()
        except (UnicodeDecodeError, ValueError):
            await self._send_error(writer, 400, "malformed_request")
            return

        if not self._authorized(headers.get("authorization")):
            await self._send_error(
                writer,
                401,
                "unauthorized",
                extra_headers={"WWW-Authenticate": 'Bearer realm="yantra-inspector"'},
            )
            return
        if method != "GET":
            await self._send_error(
                writer, 405, "method_not_allowed", extra_headers={"Allow": "GET"}
            )
            return

        try:
            split = urlsplit(target)
            if split.scheme or split.netloc or split.fragment:
                raise ValueError("target must be an origin-form path")
            raw_query = split.query
            if len(raw_query) > 2048:
                raise ValueError("query is too long")
            query = parse_qs(raw_query, keep_blank_values=True, max_num_fields=_MAX_QUERY_FIELDS)
        except ValueError:
            await self._send_error(writer, 400, "malformed_target")
            return

        try:
            await self._route(writer, split.path, query)
        except ValueError as exc:
            await self._send_error(writer, 400, str(exc) or "invalid_request")

    def _authorized(self, header: str | None) -> bool:
        if header is None:
            return False
        parts = header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        supplied = parts[1].strip()
        if not supplied:
            return False
        try:
            return hmac.compare_digest(supplied.encode("utf-8"), self._token.encode("utf-8"))
        except (TypeError, ValueError):
            return False

    def _matches_run(self, session_text: str, run_text: str) -> bool:
        try:
            session_id = str(UUID(session_text))
            run_id = str(UUID(run_text))
        except ValueError:
            return False
        return session_id == self.session_id and run_id == self.run_id

    async def _route(
        self, writer: asyncio.StreamWriter, path: str, query: Mapping[str, list[str]]
    ) -> None:
        stripped = path.strip("/")
        segments = stripped.split("/") if stripped else []
        if not segments:
            await self._send_html(writer, self._landing_html())
            return
        if len(segments) == 3 and segments[0] == "runs":
            if not self._matches_run(segments[1], segments[2]):
                await self._send_error(writer, 404, "not_found")
                return
            await self._serve_html_run(writer)
            return
        if (
            len(segments) == 5
            and segments[0] == "api"
            and segments[1] == "runs"
            and segments[4] in _VIEWS
        ):
            if not self._matches_run(segments[2], segments[3]):
                await self._send_error(writer, 404, "not_found")
                return
            view = segments[4]
            if view == "export":
                await self._serve_export(writer, query)
                return
            await self._serve_view(writer, view)
            return
        await self._send_error(writer, 404, "not_found")

    async def _read_events(self, writer: asyncio.StreamWriter) -> list[dict[str, object]] | None:
        try:
            return await fetch_run_events(
                self._client,
                self.session_id,
                self.run_id,
                page_limit=self._page_limit,
            )
        except ServiceAuthorizationError:
            await self._send_error(writer, 403, "forbidden")
        except RuntimeServiceError:
            await self._send_error(writer, 502, "service_read_failed")
        except OSError:
            await self._send_error(writer, 502, "service_read_failed")
        except ValueError:
            await self._send_error(writer, 502, "malformed_service_response")
        return None

    async def _serve_view(self, writer: asyncio.StreamWriter, view: str) -> None:
        events = await self._read_events(writer)
        if events is None:
            return
        payload: dict[str, object]
        if view == "timeline":
            payload = {
                "session_id": self.session_id,
                "run_id": self.run_id,
                "timeline": project_timeline(events),
            }
        elif view == "dag":
            payload = project_dag(events, run_id=self.run_id, session_id=self.session_id)
        elif view == "tools":
            payload = {
                "session_id": self.session_id,
                "run_id": self.run_id,
                "tools": project_tools(events),
            }
        elif view == "cost":
            payload = {
                "session_id": self.session_id,
                "run_id": self.run_id,
                "cost": project_cost(events),
            }
        else:
            payload = {
                "session_id": self.session_id,
                "run_id": self.run_id,
                "failures": project_failures(events),
            }
        await self._send_json(writer, 200, payload)

    async def _serve_export(
        self, writer: asyncio.StreamWriter, query: Mapping[str, list[str]]
    ) -> None:
        events = await self._read_events(writer)
        if events is None:
            return
        type_values: list[str] = []
        for value in query.get("types", []):
            type_values.extend(part for part in value.split(",") if part.strip())
        since_values = [value for value in query.get("since", []) if value]
        until_values = [value for value in query.get("until", []) if value]
        since = since_values[0] if since_values else None
        until = until_values[0] if until_values else None
        if len(type_values) > 64:
            raise ValueError("too many event type filters")
        try:
            payload = export_events(
                events,
                types=type_values or None,
                since=since,
                until=until,
                session_id=self.session_id,
                run_id=self.run_id,
                max_events=self._max_events,
                max_bytes=self._max_bytes,
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        await self._send_json(writer, 200, payload)

    async def _serve_html_run(self, writer: asyncio.StreamWriter) -> None:
        events = await self._read_events(writer)
        if events is None:
            return
        try:
            snapshot = await self._client.run_status(self.run_id, self.session_id)
        except ServiceAuthorizationError:
            await self._send_error(writer, 403, "forbidden")
            return
        except RuntimeServiceError:
            await self._send_error(writer, 502, "service_read_failed")
            return
        except OSError:
            await self._send_error(writer, 502, "service_read_failed")
            return
        await self._send_html(writer, self._run_html(events, snapshot))

    def _landing_html(self) -> str:
        run_path = html.escape(f"/runs/{self.session_id}/{self.run_id}", quote=True)
        api_root = html.escape(f"/api/runs/{self.session_id}/{self.run_id}", quote=True)
        return (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            "<title>YANTRA Inspector</title></head><body>"
            "<h1>YANTRA Inspector</h1>"
            "<p>Explicitly opened inspector for one authorized run.</p>"
            f'<p><a href="{run_path}">Open run view</a></p>'
            "<p>Authenticated GET endpoints:</p><ul>"
            f"<li>{api_root}/timeline</li>"
            f"<li>{api_root}/dag</li>"
            f"<li>{api_root}/tools</li>"
            f"<li>{api_root}/cost</li>"
            f"<li>{api_root}/failures</li>"
            f"<li>{api_root}/export?types=&amp;since=&amp;until=</li>"
            "</ul></body></html>"
        )

    def _run_html(self, events: list[dict[str, object]], snapshot: Mapping[str, object]) -> str:
        timeline = project_timeline(events)
        dag = project_dag(events, run_id=self.run_id, session_id=self.session_id)
        tools = project_tools(events)
        cost = project_cost(events)
        failures = project_failures(events)
        parts: list[str] = [
            '<!DOCTYPE html><html><head><meta charset="utf-8">',
            f"<title>YANTRA Inspector - {html.escape(self.run_id)}</title></head><body>",
            "<h1>Run Inspector</h1>",
            f"<p><strong>Session:</strong> {html.escape(self.session_id)}</p>",
            f"<p><strong>Run:</strong> {html.escape(self.run_id)}</p>",
            f"<p><strong>Status:</strong> {html.escape(render_status(snapshot))}</p>",
            "<h2>Timeline</h2><ol>",
        ]
        for entry in timeline:
            summary = entry.get("summary")
            text = html.escape(summary if isinstance(summary, str) else "")
            parts.append(f"<li>{text}</li>")
        parts.append("</ol><h2>Task DAG</h2><ul>")
        for edge in cast(list[dict[str, object]], dag.get("edges", [])):
            source = html.escape(str(edge.get("from", "")))
            target = html.escape(str(edge.get("to", "")))
            kind = html.escape(str(edge.get("kind", "")))
            parts.append(f"<li>{source} &rarr; {target} ({kind})</li>")
        parts.append("</ul><h2>Tool Outcomes</h2><ul>")
        for tool in tools:
            name = html.escape(str(tool.get("tool_name") or "unknown"))
            outcome = html.escape(str(tool.get("outcome") or tool.get("status") or "unknown"))
            parts.append(f"<li>{name}: {outcome}</li>")
        parts.append("</ul><h2>Cost Estimate</h2><ul>")
        parts.append(
            f"<li>Total tokens: {html.escape(str(cost.get('total_tokens') or 'unknown'))}</li>"
        )
        cost_usd = cost.get("cost_usd")
        cost_text = "unknown" if cost_usd is None else f"{cost_usd} USD"
        parts.append(f"<li>Reported cost: {html.escape(cost_text)}</li>")
        parts.append("</ul><h2>Failures</h2><ul>")
        for failure in failures:
            kind = html.escape(str(failure.get("event_type") or "event"))
            code = html.escape(str(failure.get("error_code") or "unknown"))
            parts.append(f"<li>{kind}: {code}</li>")
        parts.append("</ul></body></html>")
        return "".join(parts)

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, payload: Mapping[str, object]
    ) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        await self._write_response(writer, status, body=body, content_type="application/json")

    async def _send_html(self, writer: asyncio.StreamWriter, document: str) -> None:
        await self._write_response(
            writer,
            200,
            body=document.encode("utf-8"),
            content_type="text/html; charset=utf-8",
        )

    async def _send_error(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        code: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        body = json.dumps({"error": code}, separators=(",", ":")).encode("utf-8")
        await self._write_response(
            writer,
            status,
            body=body,
            content_type="application/json",
            extra_headers=extra_headers,
        )

    async def _write_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        *,
        body: bytes,
        content_type: str,
        extra_headers: Mapping[str, str] | None = None,
    ) -> None:
        reason = _REASONS.get(status, "Error")
        lines = [
            f"HTTP/1.1 {status} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "X-Content-Type-Options: nosniff",
            f"Content-Security-Policy: {_CSP}",
            "Referrer-Policy: no-referrer",
            "Connection: close",
        ]
        if extra_headers is not None:
            for name, value in extra_headers.items():
                lines.append(f"{name}: {value}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        writer.write(head + body)
        await writer.drain()


def run_inspect_command(
    connect: Callable[[], Awaitable[ServiceClient]],
    *,
    session_id: str,
    run_id: str,
    host: str = _DEFAULT_HOST,
    port: int = _DEFAULT_PORT,
    tls_cert: str | None = None,
    tls_key: str | None = None,
) -> int:
    """CLI entry point: connect, print the one-time token, and serve until stopped."""

    async def _main() -> int:
        try:
            client = await connect()
        except CliServiceError as exc:
            print(f"Error: {exc.message}")
            return 1
        try:
            server = InspectorServer(
                client,
                session_id=session_id,
                run_id=run_id,
                host=host,
                port=port,
                tls_cert=tls_cert,
                tls_key=tls_key,
            )
        except (InspectorConfigurationError, ValueError) as exc:
            await client.aclose()
            print(f"Error: {exc}")
            return 2
        try:
            await server.start()
        except (OSError, ssl.SSLError) as exc:
            await client.aclose()
            print(f"Error: could not start inspector server: {exc}")
            return 1
        print(f"Inspector listening on {server.url}")
        print(f"Authorization token (shown once): {server.token}")
        print("Every request needs 'Authorization: Bearer <token>'. Press Ctrl+C to stop.")
        try:
            await server.serve_forever()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await server.close()
            await client.aclose()
        return 0

    return asyncio.run(_main())
