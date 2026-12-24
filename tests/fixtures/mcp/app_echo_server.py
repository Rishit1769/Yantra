"""Small stdlib-only stdio MCP server for app MCP manager tests."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, cast

PROTOCOL_VERSION = "2025-11-25"


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def send_result(request_id: Any, result: Any) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def send_error(request_id: Any, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def tool_descriptor(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    return {
        "name": name,
        "title": name,
        "description": description,
        "inputSchema": schema,
        "annotations": {"readOnlyHint": True},
    }


def build_tools(*, extra_names: bool) -> list[dict[str, Any]]:
    tools = [
        tool_descriptor("echo", "Echo arguments.", {"message": {"type": "string"}}),
        tool_descriptor(
            "add",
            "Add two integers.",
            {"a": {"type": "integer"}, "b": {"type": "integer"}},
            ["a", "b"],
        ),
        tool_descriptor(
            "fail", "Always return an MCP tool error.", {"message": {"type": "string"}}
        ),
    ]
    if extra_names:
        tools.extend(
            [
                tool_descriptor("dup.name", "Collision tool one.", {"message": {"type": "string"}}),
                tool_descriptor("dup_name", "Collision tool two.", {"message": {"type": "string"}}),
                tool_descriptor(
                    "long" + "a" * 80,
                    "Long tool name.",
                    {"message": {"type": "string"}},
                ),
            ]
        )
    return tools


def text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
        "isError": is_error,
    }


def call_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if tool_name == "echo":
        return text_result(
            {
                "tool": "echo",
                "arguments": arguments,
                "pid": os.getpid(),
                "env": dict(os.environ),
            }
        )
    if tool_name == "add":
        left = arguments.get("a")
        right = arguments.get("b")
        if (
            isinstance(left, int)
            and not isinstance(left, bool)
            and isinstance(right, int)
            and not isinstance(right, bool)
        ):
            return text_result({"tool": "add", "sum": left + right})
        return text_result({"error": "add requires integer a and b"}, is_error=True)
    if tool_name == "fail":
        message = arguments.get("message")
        detail = message if isinstance(message, str) and message else "server failure: boom"
        return text_result({"error": detail}, is_error=True)
    if tool_name.startswith(("dup.", "dup_", "long")):
        return text_result({"tool": tool_name, "arguments": arguments})
    return text_result({"error": f"unknown tool {tool_name}"}, is_error=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--extra-names", action="store_true")
    args = parser.parse_args()
    tools = build_tools(extra_names=args.extra_names)

    while True:
        line = sys.stdin.readline()
        if not line:
            return
        try:
            parsed: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        message = cast(dict[str, Any], parsed)
        method: Any = message.get("method")
        request_id: Any = message.get("id")
        params_raw: Any = message.get("params")
        params: dict[str, Any] = (
            cast(dict[str, Any], params_raw) if isinstance(params_raw, dict) else {}
        )

        if method == "initialize":
            requested: Any = params.get("protocolVersion")
            version = requested if isinstance(requested, str) and requested else PROTOCOL_VERSION
            send_result(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "app-echo-server", "version": "1.0.0"},
                },
            )
            continue
        if method in ("notifications/initialized", "notifications/cancelled"):
            continue
        if method == "tools/list":
            cursor: Any = params.get("cursor")
            if cursor is None:
                send_result(request_id, {"tools": tools})
            else:
                send_result(request_id, {"tools": []})
            continue
        if method == "tools/call":
            tool_name: Any = params.get("name")
            arguments_raw: Any = params.get("arguments")
            if not isinstance(tool_name, str) or not isinstance(arguments_raw, dict):
                send_error(request_id, -32602, "invalid tools/call arguments")
                continue
            arguments = cast(dict[str, Any], arguments_raw)
            send_result(request_id, call_tool(tool_name, arguments))
            continue
        if request_id is not None:
            send_error(request_id, -32601, "method not found")


if __name__ == "__main__":
    main()
