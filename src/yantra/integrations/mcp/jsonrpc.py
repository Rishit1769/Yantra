"""Bounded JSON-RPC 2.0 framing for MCP stdio and Streamable HTTP transports."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Final, cast

from pydantic import JsonValue

from yantra.integrations.mcp.errors import JsonRpcMalformedError

__all__ = [
    "MAX_MESSAGE_BYTES",
    "JsonObject",
    "NdjsonFrameReader",
    "encode_message",
    "make_error",
    "make_notification",
    "make_request",
    "make_result",
    "parse_jsonrpc_message",
]

MAX_MESSAGE_BYTES: Final = 4 * 1024 * 1024

JsonObject = dict[str, JsonValue]

_ID_MAX_LENGTH: Final = 128
_METHOD_MAX_LENGTH: Final = 128


def _reject_constant(token: str) -> JsonValue:
    raise ValueError(f"non-standard JSON constant {token!r} is rejected")


def _valid_id(value: JsonValue) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -2_147_483_648 <= value <= 2_147_483_647
    if isinstance(value, str):
        return 1 <= len(value) <= _ID_MAX_LENGTH
    return False


def parse_jsonrpc_message(raw: bytes) -> JsonObject:
    """Strictly parse one bounded JSON-RPC 2.0 message."""
    if len(raw) > MAX_MESSAGE_BYTES:
        raise JsonRpcMalformedError("JSON-RPC message exceeds the byte bound")
    try:
        text = raw.decode("utf-8")
        decoded = json.loads(text, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise JsonRpcMalformedError("JSON-RPC message is not valid bounded JSON") from exc
    if not isinstance(decoded, dict):
        raise JsonRpcMalformedError("JSON-RPC message must be a JSON object")
    message = cast(JsonObject, decoded)
    if message.get("jsonrpc") != "2.0":
        raise JsonRpcMalformedError("JSON-RPC message must declare version 2.0")

    if "method" in message:
        method = message["method"]
        if not isinstance(method, str) or not 1 <= len(method) <= _METHOD_MAX_LENGTH:
            raise JsonRpcMalformedError("JSON-RPC method is not a bounded string")
        if "params" in message and message["params"] is not None:
            if not isinstance(message["params"], dict):
                raise JsonRpcMalformedError("JSON-RPC params must be an object")
        if "id" in message and message["id"] is not None:
            if not _valid_id(message["id"]):
                raise JsonRpcMalformedError("JSON-RPC request id is not a valid id")
        return message

    if "id" not in message or not _valid_id(message["id"]):
        raise JsonRpcMalformedError("JSON-RPC response requires a valid id")
    has_result = "result" in message
    has_error = "error" in message
    if has_result == has_error:
        raise JsonRpcMalformedError("JSON-RPC response must carry exactly one outcome")
    if has_error:
        error = message["error"]
        if not isinstance(error, dict):
            raise JsonRpcMalformedError("JSON-RPC error must be an object")
        code = error.get("code")
        if isinstance(code, bool) or not isinstance(code, int):
            raise JsonRpcMalformedError("JSON-RPC error code must be an integer")
        if not -32768 <= code <= -32000:
            raise JsonRpcMalformedError("JSON-RPC error code is out of range")
        # Keep only the bounded code; server-supplied error text is not retained.
        message["error"] = {"code": code}
    return message


def encode_message(message: Mapping[str, JsonValue]) -> bytes:
    """Encode one bounded JSON-RPC message as compact UTF-8 bytes."""
    try:
        text = json.dumps(
            dict(message),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        raw = text.encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise JsonRpcMalformedError("JSON-RPC message is not encodable") from exc
    if len(raw) > MAX_MESSAGE_BYTES:
        raise JsonRpcMalformedError("JSON-RPC message exceeds the byte bound")
    return raw


def make_request(request_id: int, method: str, params: JsonObject | None = None) -> JsonObject:
    """Build one client JSON-RPC request object."""
    message: JsonObject = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def make_notification(method: str, params: JsonObject | None = None) -> JsonObject:
    """Build one client JSON-RPC notification object."""
    message: JsonObject = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        message["params"] = params
    return message


def make_result(request_id: JsonValue, result: JsonValue) -> JsonObject:
    """Build one JSON-RPC result response object."""
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def make_error(request_id: JsonValue, code: int, message: str) -> JsonObject:
    """Build one generic JSON-RPC error response object."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message[:128]},
    }


class NdjsonFrameReader:
    """Read newline-delimited bounded JSON-RPC messages from a stream."""

    def __init__(self, reader: asyncio.StreamReader, max_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._reader = reader
        self._max_bytes = max_bytes
        self._buffer = bytearray()

    async def read_message(self) -> JsonObject | None:
        """Return the next message, or None at clean EOF."""
        while True:
            newline = self._buffer.find(b"\n")
            if newline != -1:
                line = bytes(self._buffer[:newline])
                del self._buffer[: newline + 1]
                if len(line) > self._max_bytes:
                    raise JsonRpcMalformedError("JSON-RPC frame exceeds the byte bound")
                if not line.strip():
                    continue
                return parse_jsonrpc_message(line)
            if len(self._buffer) > self._max_bytes:
                raise JsonRpcMalformedError("JSON-RPC frame exceeds the byte bound")
            chunk = await self._reader.read(65_536)
            if not chunk:
                if self._buffer:
                    line = bytes(self._buffer)
                    self._buffer.clear()
                    if len(line) > self._max_bytes:
                        raise JsonRpcMalformedError("JSON-RPC frame exceeds the byte bound")
                    if line.strip():
                        return parse_jsonrpc_message(line)
                return None
            self._buffer.extend(chunk)
