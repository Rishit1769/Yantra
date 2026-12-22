"""Streamable HTTP transport for MCP over an operator-configured endpoint."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.integrations.mcp.errors import (
    ExternalProtocolError,
    ExternalTransportError,
    JsonRpcMalformedError,
    McpSessionClosedError,
)
from yantra.integrations.mcp.jsonrpc import (
    MAX_MESSAGE_BYTES,
    JsonObject,
    encode_message,
    parse_jsonrpc_message,
)

__all__ = [
    "AccessTokenProvider",
    "HttpResponse",
    "HttpTransport",
    "HttpTransportConfig",
]

_MAX_URL_LENGTH = 2048
_MAX_TOKEN_LENGTH = 4096
_MAX_SSE_MESSAGES = 64
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class AccessTokenProvider(Protocol):
    """Host-owned source of an audience-bound bearer token."""

    async def token_for(self, resource: str) -> str | None: ...


def _validate_endpoint(value: str, *, allow_insecure_loopback: bool, subject: str) -> str:
    if not value or len(value) > _MAX_URL_LENGTH:
        raise ValueError(f"{subject} must be a bounded URL")
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{subject} must not embed credentials")
    if parsed.fragment:
        raise ValueError(f"{subject} must not contain a fragment")
    if not parsed.hostname:
        raise ValueError(f"{subject} must name a host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{subject} has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{subject} has an invalid port")
    host = parsed.hostname.lower()
    if parsed.scheme == "https":
        return value
    if (
        parsed.scheme == "http"
        and allow_insecure_loopback
        and (host in _LOOPBACK_HOSTS or host == "::1")
    ):
        return value
    raise ValueError(f"{subject} must use authenticated HTTPS")


class HttpTransportConfig(BaseModel):
    """Operator-configured Streamable HTTP endpoint and audience."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    allow_insecure_loopback: bool = False
    resource: str | None = None
    request_timeout_seconds: float = Field(default=30.0, gt=0, le=300, allow_inf_nan=False)

    @field_validator("resource")
    @classmethod
    def resource_is_valid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or len(value) > _MAX_URL_LENGTH:
            raise ValueError("resource must be a bounded identifier")
        return value

    @model_validator(mode="after")
    def endpoint_and_audience_are_trusted(self) -> HttpTransportConfig:
        # Validate endpoint shape after both flags are available.
        _validate_endpoint(
            self.url,
            allow_insecure_loopback=self.allow_insecure_loopback,
            subject="MCP endpoint URL",
        )
        if self.resource is not None and self.resource.startswith(("http://", "https://")):
            _validate_endpoint(
                self.resource,
                allow_insecure_loopback=self.allow_insecure_loopback,
                subject="MCP token audience resource",
            )
        return self

    @property
    def audience(self) -> str:
        """Exact resource audience bound to provider tokens."""
        return self.resource if self.resource is not None else self.url


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Bounded parsed messages and response headers from one POST."""

    messages: tuple[JsonObject, ...]
    headers: Mapping[str, str]


def _parse_sse(body: bytes) -> tuple[JsonObject, ...]:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonRpcMalformedError("SSE stream is not valid UTF-8") from exc
    messages: list[JsonObject] = []
    data_lines: list[str] = []

    def flush() -> None:
        if not data_lines:
            return
        payload = "\n".join(data_lines).encode("utf-8")
        data_lines.clear()
        messages.append(parse_jsonrpc_message(payload))
        if len(messages) > _MAX_SSE_MESSAGES:
            raise JsonRpcMalformedError("SSE response declares too many messages")

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            data_lines.append(value)
    flush()
    return tuple(messages)


class HttpTransport:
    """Streamable HTTP JSON-RPC POST transport with strict origin pinning."""

    def __init__(
        self,
        config: HttpTransportConfig,
        *,
        token_provider: AccessTokenProvider | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._token_provider = token_provider
        self._http_transport = http_transport
        self._client: httpx.AsyncClient | None = None

    @property
    def config(self) -> HttpTransportConfig:
        """Immutable endpoint configuration."""
        return self._config

    async def start(self) -> None:
        """Create the pinned async HTTP client if needed."""
        if self._client is not None:
            return
        self._client = httpx.AsyncClient(
            transport=self._http_transport,
            follow_redirects=False,
            timeout=httpx.Timeout(self._config.request_timeout_seconds),
            trust_env=False,
        )

    async def stop(self) -> None:
        """Close the HTTP client and release connections."""
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.aclose()
            except httpx.HTTPError:
                pass

    async def _authorization(self) -> dict[str, str]:
        provider = self._token_provider
        if provider is None:
            return {}
        try:
            token = await provider.token_for(self._config.audience)
        except Exception as exc:
            raise ExternalTransportError("token provider failed") from exc
        if token is None:
            return {}
        raw_token = cast(object, token)
        if (
            not isinstance(raw_token, str)
            or not 1 <= len(raw_token) <= _MAX_TOKEN_LENGTH
            or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_token)
        ):
            raise ExternalTransportError("token provider returned an invalid token")
        return {"authorization": f"Bearer {raw_token}"}

    async def _read_bounded(self, response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > MAX_MESSAGE_BYTES:
                raise JsonRpcMalformedError("HTTP response exceeds the byte bound")
            chunks.append(chunk)
        return b"".join(chunks)

    async def post(
        self,
        message: JsonObject,
        *,
        headers: Mapping[str, str],
        timeout: float | None = None,
    ) -> HttpResponse:
        """POST one JSON-RPC message only to the configured endpoint URL."""
        client = self._client
        if client is None:
            raise McpSessionClosedError("HTTP transport is not started")
        body = encode_message(message)
        request_headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        }
        request_headers.update({key.lower(): value for key, value in headers.items()})
        request_headers.update(await self._authorization())
        effective_timeout = (
            self._config.request_timeout_seconds
            if timeout is None
            else min(self._config.request_timeout_seconds, max(timeout, 0.001))
        )
        try:
            async with client.stream(
                "POST",
                self._config.url,
                content=body,
                headers=request_headers,
                timeout=effective_timeout,
            ) as response:
                status = response.status_code
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                if 300 <= status < 400:
                    raise ExternalTransportError("HTTP redirect was refused")
                if status < 200 or status >= 300:
                    raise ExternalProtocolError(f"MCP endpoint returned HTTP status {status}")
                raw = await self._read_bounded(response)
        except (ExternalProtocolError, ExternalTransportError, JsonRpcMalformedError):
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ExternalTransportError("HTTP transport failure") from exc

        if status in (202, 204) or not raw:
            return HttpResponse(messages=(), headers=response_headers)
        content_type = response_headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type == "text/event-stream":
            messages = _parse_sse(raw)
        elif content_type in ("application/json", ""):
            messages = (parse_jsonrpc_message(raw),)
        else:
            raise ExternalProtocolError("MCP endpoint returned an unsupported content type")
        return HttpResponse(messages=messages, headers=response_headers)
