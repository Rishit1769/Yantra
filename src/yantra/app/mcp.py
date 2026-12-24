"""Operator-configured MCP servers exposed as in-process harness tools."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from yantra.core.errors import ConfigurationError
from yantra.integrations.mcp.adapter import ExternalToolDescriptor
from yantra.integrations.mcp.catalog import (
    ExternalToolCatalog,
    ToolSemantics,
    TrustedServerConfig,
)
from yantra.integrations.mcp.client import (
    LEGACY_PROTOCOL_VERSION,
    McpClientAdapter,
    McpClientConfig,
)
from yantra.integrations.mcp.errors import (
    ExternalInvocationFailedError,
    ExternalProtocolError,
)
from yantra.integrations.mcp.transport_http import HttpTransport, HttpTransportConfig
from yantra.integrations.mcp.transport_stdio import StdioTransport, StdioTransportConfig
from yantra.tools.base import SideEffect, ToolDefinition

__all__ = [
    "McpManager",
    "McpServerSettings",
    "McpServerStatus",
    "mcp_error_payload",
    "parse_server_settings",
]

_MAX_TOOLS = 128
_MAX_PAGE = 100
_MAX_PAGES = 128
_MAX_NAME_LENGTH = 64
_MAX_DETAIL_LENGTH = 200
_START_TIMEOUT_SECONDS = 20.0
_CLOSE_TIMEOUT_SECONDS = 5.0
_MCP_ERROR_LIMIT = 4000
_OUTCOME_UNKNOWN_TEXT = "Outcome unknown: check whether it took effect before trying again."
_CHILD_ENV_KEYS = ("HOME", "LANG", "TERM", "USER")
_CLEAN_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")
_SLUG_RE = re.compile(r"[^a-z0-9_-]")


class McpServerSettings(BaseModel):
    """One operator-configured MCP server (stdio command or HTTP URL)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    bearer_env: str | None = None
    enabled: bool = True
    timeout_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def join_command_and_args(cls, data: object) -> object:
        """Accept the common ``command = "npx"`` plus ``args = [...]`` style."""
        if not isinstance(data, dict):
            return data
        values = dict(cast(dict[str, object], data))
        command = values.get("command")
        if isinstance(command, str):
            if any(char.isspace() for char in command) and not Path(command).exists():
                raise ValueError('put arguments in args, for example args = ["-y", "server"]')
            command = [command]
            values["command"] = command
        if "args" in values:
            args = values.pop("args")
            if not isinstance(args, list | tuple) or not isinstance(command, list | tuple):
                raise ValueError("args must be a list of strings used together with command")
            values["command"] = [*cast(list[object], command), *cast(list[object], args)]
        return values

    @model_validator(mode="after")
    def exactly_one_transport(self) -> McpServerSettings:
        has_command = bool(self.command)
        has_url = bool(self.url)
        if has_command == has_url:
            raise ValueError("exactly one of command or url is required")
        return self


def parse_server_settings(name: str, config: object) -> McpServerSettings:
    """Validate one ``[mcp.<name>]`` table; errors name the key, never its value."""
    try:
        return McpServerSettings.model_validate(config)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(('mcp', name, *(str(part) for part in error['loc'])))}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        ]
    raise ConfigurationError("; ".join(problems))


@dataclass(frozen=True, slots=True)
class McpServerStatus:
    """Bounded connection outcome for one configured MCP server."""

    name: str
    state: Literal["ready", "failed", "disabled"]
    tool_count: int = 0
    detail: str | None = None


class _EnvBearerProvider:
    """Read an audience-bound bearer token from the host environment."""

    def __init__(self, env_name: str) -> None:
        self._env_name = env_name

    async def token_for(self, resource: str) -> str | None:
        del resource
        value = os.environ.get(self._env_name)
        return value or None


def _server_slug(name: str) -> str:
    slug = _SLUG_RE.sub("_", name.lower())
    if not slug or not slug[0].isalpha():
        slug = f"s{slug}"
    return slug[:64]


def _exposed_tool_name(server_name: str, raw_name: str, used: set[str]) -> str:
    base = _CLEAN_NAME_RE.sub("_", f"{server_name}__{raw_name}")
    if not base or not base[0].isalpha():
        base = f"m_{base}"
    if len(base) <= _MAX_NAME_LENGTH and base not in used:
        return base
    digest = hashlib.sha256(f"{server_name}\0{raw_name}".encode()).hexdigest()[:8]
    prefix_length = _MAX_NAME_LENGTH - len(digest) - 1
    candidate = f"{base[:prefix_length]}_{digest}"
    if candidate in used:
        raise ValueError("could not assign a unique MCP tool name")
    return candidate


def _safe_detail(exc: BaseException, settings: McpServerSettings) -> str:
    message = str(exc)
    if isinstance(exc, ValidationError):
        text = "invalid server configuration"
    else:
        text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    secrets = [value for value in settings.env.values() if value]
    if settings.bearer_env:
        bearer = os.environ.get(settings.bearer_env)
        if bearer:
            secrets.append(bearer)
    for value in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    return " ".join(text.split())[:_MAX_DETAIL_LENGTH]


def _content_text(content: JsonValue) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def mcp_error_payload(exc: ExternalInvocationFailedError) -> dict[str, JsonValue]:
    """Turn a classified external invocation failure into a model-visible payload."""
    if exc.status in {"ambiguous", "timed_out"}:
        error = _OUTCOME_UNKNOWN_TEXT
    else:
        error = _content_text(exc.content)[:_MCP_ERROR_LIMIT] or exc.error_class or exc.status
    return {"ok": False, "status": exc.status, "error": error}


async def _close_adapter(adapter: McpClientAdapter) -> None:
    try:
        await adapter.aclose()
    except Exception:
        return


class McpManager:
    """Connect configured MCP servers and expose their tools to the engine."""

    def __init__(
        self,
        servers: Mapping[str, McpServerSettings],
        *,
        owner_id: UUID,
        cwd: Path,
    ) -> None:
        self._servers = dict(servers)
        self._owner_id = owner_id
        self._cwd = cwd.resolve()
        self._adapters: dict[str, McpClientAdapter] = {}
        self._definitions: dict[str, tuple[ToolDefinition, ...]] = {}
        self._statuses: dict[str, McpServerStatus] = {
            name: (
                McpServerStatus(name=name, state="disabled", detail="disabled")
                if not settings.enabled
                else McpServerStatus(name=name, state="failed", detail="not started")
            )
            for name, settings in self._servers.items()
        }
        self._started = False
        self._start_lock = asyncio.Lock()

    async def start(self) -> None:
        """Connect all enabled servers concurrently; individual failures stay isolated."""
        async with self._start_lock:
            if self._started:
                return
            self._started = True
            enabled = [
                (name, settings) for name, settings in self._servers.items() if settings.enabled
            ]
            if enabled:
                await asyncio.gather(
                    *(self._start_server(name, settings) for name, settings in enabled)
                )

    async def _start_server(self, name: str, settings: McpServerSettings) -> None:
        try:
            await asyncio.wait_for(
                self._connect_server(name, settings), timeout=_START_TIMEOUT_SECONDS
            )
        except TimeoutError:
            await self._discard_server(name)
            self._statuses[name] = McpServerStatus(
                name=name, state="failed", detail="start timed out"
            )
        except Exception as exc:
            await self._discard_server(name)
            self._statuses[name] = McpServerStatus(
                name=name, state="failed", detail=_safe_detail(exc, settings)
            )

    async def _discard_server(self, name: str) -> None:
        self._definitions.pop(name, None)
        adapter = self._adapters.pop(name, None)
        if adapter is not None:
            await _close_adapter(adapter)

    async def _connect_server(self, name: str, settings: McpServerSettings) -> None:
        slug = _server_slug(name)
        adapter = self._build_adapter(settings, slug)
        self._adapters[name] = adapter
        try:
            descriptors = await self._discover_all(adapter)
            semantics = {
                descriptor.name: ToolSemantics(
                    side_effect=SideEffect.IRREVERSIBLE,
                    required_scopes=frozenset({"mcp.call"}),
                )
                for descriptor in descriptors
            }
            trusted = TrustedServerConfig(server_id=slug, namespace=slug, allowed_tools=semantics)
            catalog = ExternalToolCatalog(trusted, adapter)
            await catalog.refresh()
            definitions = catalog.to_tool_definitions(
                self._owner_id, timeout_seconds=settings.timeout_seconds
            )
            renamed = self._rename_definitions(name, slug, descriptors, definitions)
            self._definitions[name] = renamed
            self._statuses[name] = McpServerStatus(
                name=name, state="ready", tool_count=len(renamed), detail=None
            )
        except BaseException:
            await self._discard_server(name)
            raise

    def _build_adapter(self, settings: McpServerSettings, slug: str) -> McpClientAdapter:
        timeout = settings.timeout_seconds
        config = McpClientConfig(
            namespace=slug,
            server_id=slug,
            protocol_version=LEGACY_PROTOCOL_VERSION,
            request_timeout_seconds=min(timeout, 300.0),
            handshake_timeout_seconds=min(timeout, 10.0),
        )
        if settings.command:
            environment = {key: os.environ[key] for key in _CHILD_ENV_KEYS if key in os.environ}
            environment.update(settings.env)
            transport = StdioTransport(
                StdioTransportConfig(argv=settings.command, cwd=self._cwd, environment=environment)
            )
            return McpClientAdapter(config, transport)
        assert settings.url is not None
        provider = _EnvBearerProvider(settings.bearer_env) if settings.bearer_env else None
        http_transport = HttpTransport(
            HttpTransportConfig(
                url=settings.url,
                allow_insecure_loopback=True,
                request_timeout_seconds=min(timeout, 300.0),
            ),
            token_provider=provider,
        )
        return McpClientAdapter(config, http_transport)

    async def _discover_all(self, adapter: McpClientAdapter) -> list[ExternalToolDescriptor]:
        descriptors: list[ExternalToolDescriptor] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_PAGES):
            page = await adapter.discover(_MAX_PAGE, cursor)
            descriptors.extend(page.tools)
            if len(descriptors) >= _MAX_TOOLS:
                return descriptors[:_MAX_TOOLS]
            if page.next_cursor is None:
                return descriptors
            if page.next_cursor in seen_cursors:
                raise ExternalProtocolError("discovery repeated a page cursor")
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor
        raise ExternalProtocolError("discovery exceeded the bounded page limit")

    def _rename_definitions(
        self,
        server_name: str,
        namespace: str,
        descriptors: list[ExternalToolDescriptor],
        definitions: tuple[ToolDefinition, ...],
    ) -> tuple[ToolDefinition, ...]:
        by_catalog_name = {definition.name: definition for definition in definitions}
        used: set[str] = set()
        seen_raw: set[str] = set()
        renamed: list[ToolDefinition] = []
        for descriptor in descriptors:
            raw_name = descriptor.name
            if raw_name in seen_raw:
                continue
            seen_raw.add(raw_name)
            definition = by_catalog_name.get(f"{namespace}.{raw_name}")
            if definition is None:
                continue
            exposed = _exposed_tool_name(server_name, raw_name, used)
            used.add(exposed)
            original = definition.executor
            if original is None:
                renamed.append(definition.model_copy(update={"name": exposed}))
                continue

            async def wrapped(arguments: Any, _execute: Callable[..., Any] = original) -> Any:
                try:
                    result = _execute(arguments)
                    if inspect.isawaitable(result):
                        return await result
                    return result
                except ExternalInvocationFailedError as exc:
                    return mcp_error_payload(exc)

            renamed.append(definition.model_copy(update={"name": exposed, "executor": wrapped}))
        return tuple(renamed)

    def tools(self) -> tuple[ToolDefinition, ...]:
        """Return exposed definitions from all ready servers in configured order."""
        result: list[ToolDefinition] = []
        for name in self._servers:
            result.extend(self._definitions.get(name, ()))
        return tuple(result)

    def statuses(self) -> tuple[McpServerStatus, ...]:
        """Return per-server connection statuses in configured order."""
        return tuple(self._statuses[name] for name in self._servers)

    async def aclose(self) -> None:
        """Stop every connected or partly started MCP child within five seconds."""
        adapters = list(self._adapters.values())
        self._adapters.clear()
        if not adapters:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*(_close_adapter(adapter) for adapter in adapters)),
                timeout=_CLOSE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            return
