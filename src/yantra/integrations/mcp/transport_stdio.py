"""Operator-configured stdio transport for a trusted local MCP subprocess."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.integrations.mcp.errors import (
    ExternalTransportError,
    JsonRpcMalformedError,
    McpSessionClosedError,
)
from yantra.integrations.mcp.jsonrpc import (
    MAX_MESSAGE_BYTES,
    JsonObject,
    NdjsonFrameReader,
    encode_message,
)

__all__ = [
    "StdioTransport",
    "StdioTransportConfig",
]

_MAX_ARGV_ITEMS = 64
_MAX_ARG_LENGTH = 4096
_MAX_ENV_ITEMS = 32
_MAX_STDERR_TAIL_BYTES = 2048
_TERMINATION_GRACE_SECONDS = 1.0

_PASSTHROUGH_ENV_KEYS = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
_RESERVED_ENV_KEYS = frozenset({"PATH", "PYTHONIOENCODING", "PYTHONUTF8", *_PASSTHROUGH_ENV_KEYS})


class StdioTransportConfig(BaseModel):
    """Explicit local process configuration; never model- or server-supplied."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    argv: tuple[str, ...] = Field(min_length=1, max_length=_MAX_ARGV_ITEMS)
    cwd: Path
    environment: Mapping[str, str] = Field(default_factory=dict)

    @field_validator("argv")
    @classmethod
    def argv_is_bounded(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            if not item or len(item) > _MAX_ARG_LENGTH or "\x00" in item:
                raise ValueError("stdio argv entries must be bounded non-empty strings")
        return value

    @field_validator("cwd")
    @classmethod
    def cwd_is_absolute(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("stdio cwd must be an absolute path")
        return value

    @field_validator("environment")
    @classmethod
    def environment_is_bounded(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        if len(value) > _MAX_ENV_ITEMS:
            raise ValueError("stdio environment declares too many entries")
        bounded: dict[str, str] = {}
        for key, item in value.items():
            if not key or len(key) > 128 or "=" in key or "\x00" in key:
                raise ValueError("stdio environment key is invalid")
            if len(item) > _MAX_ARG_LENGTH or "\x00" in item:
                raise ValueError("stdio environment value is invalid")
            if key.upper() in _RESERVED_ENV_KEYS or key.upper().startswith("PYTHON"):
                raise ValueError("stdio environment may not override reserved variables")
            bounded[key] = item
        return bounded


class StdioTransport:
    """Newline-delimited JSON-RPC over a local subprocess with no shell."""

    def __init__(self, config: StdioTransportConfig) -> None:
        self._config = config
        self._process: asyncio.subprocess.Process | None = None
        self._frames: NdjsonFrameReader | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail = bytearray()

    @property
    def is_alive(self) -> bool:
        """Whether the subprocess is currently running."""
        return self._process is not None and self._process.returncode is None

    @property
    def stderr_tail_size(self) -> int:
        """Bounded retained stderr byte count (diagnostics only, never exposed raw)."""
        return len(self._stderr_tail)

    def _safe_environment(self) -> dict[str, str]:
        env: dict[str, str] = {
            key: os.environ[key] for key in _PASSTHROUGH_ENV_KEYS if key in os.environ
        }
        env["PATH"] = os.defpath
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env.update(self._config.environment)
        return env

    async def start(self) -> None:
        """Start the configured subprocess if it is not already running."""
        if self.is_alive:
            return
        try:
            process = await asyncio.create_subprocess_exec(
                *self._config.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._config.cwd),
                env=self._safe_environment(),
                close_fds=True,
                limit=MAX_MESSAGE_BYTES + 1,
            )
        except (OSError, ValueError) as exc:
            raise ExternalTransportError("could not start the configured stdio process") from exc
        self._process = process
        assert process.stdout is not None
        self._frames = NdjsonFrameReader(process.stdout, MAX_MESSAGE_BYTES)
        self._stderr_tail = bytearray()
        self._stderr_task = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        try:
            while True:
                chunk = await process.stderr.read(4096)
                if not chunk:
                    return
                space = _MAX_STDERR_TAIL_BYTES - len(self._stderr_tail)
                if space > 0:
                    self._stderr_tail.extend(chunk[:space])
        except (asyncio.CancelledError, OSError):
            return

    async def send(self, message: JsonObject) -> None:
        """Write one bounded JSON-RPC message as a newline-delimited frame."""
        process = self._process
        if process is None or process.stdin is None or process.returncode is not None:
            raise McpSessionClosedError("stdio session is closed")
        raw = encode_message(message) + b"\n"
        try:
            process.stdin.write(raw)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise McpSessionClosedError("stdio session write failed") from exc

    async def receive(self) -> JsonObject | None:
        """Read the next message, or None when the subprocess closes stdout."""
        frames = self._frames
        if frames is None or self._process is None:
            raise McpSessionClosedError("stdio session is not started")
        try:
            return await frames.read_message()
        except JsonRpcMalformedError:
            raise
        except (ConnectionResetError, OSError) as exc:
            raise McpSessionClosedError("stdio session read failed") from exc

    async def stop(self) -> None:
        """Close stdin and terminate the subprocess with a bounded grace period."""
        process = self._process
        self._process = None
        self._frames = None
        if process is not None:
            if process.stdin is not None and not process.stdin.is_closing():
                try:
                    process.stdin.close()
                except OSError:
                    pass
            if process.returncode is None:
                try:
                    process.terminate()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=_TERMINATION_GRACE_SECONDS)
                except TimeoutError:
                    try:
                        process.kill()
                    except (ProcessLookupError, OSError):
                        pass
                    try:
                        await process.wait()
                    except OSError:
                        pass
        task = self._stderr_task
        self._stderr_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
