"""Scripted fake MCP stdio server for tests (legacy and modern eras)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("legacy", "modern"), default="legacy")
    parser.add_argument("--version", default=None)
    parser.add_argument("--oversized", action="store_true")
    return parser.parse_args()


def send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def send_result(request_id: Any, result: Any) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "result": result})


def send_error(request_id: Any, code: int, message: str) -> None:
    send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


def read_response(expected_id: Any) -> dict[str, Any] | None:
    while True:
        line = sys.stdin.readline()
        if not line:
            return None
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("id") == expected_id and "method" not in message:
            return message


def text_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
        "isError": is_error,
    }


def tool_descriptor(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "title": name,
        "description": f"fake tool {name}",
        "inputSchema": {
            "type": "object",
            "properties": {"q": {"type": "string"}},
            "required": ["q"],
        },
        "annotations": {"readOnlyHint": True},
    }


def main() -> None:
    args = parse_args()
    while True:
        line = sys.stdin.readline()
        if not line:
            return
        try:
            message: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        method = message.get("method")
        request_id = message.get("id")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}

        if method == "initialize":
            if args.mode == "modern":
                send_error(request_id, -32601, "initialize is not supported")
                continue
            selected = args.version or params.get("protocolVersion", "2025-11-25")
            send_result(
                request_id,
                {
                    "protocolVersion": selected,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fake-server", "version": "1.0.0"},
                },
            )
            continue
        if method == "server/discover":
            if args.mode == "legacy":
                send_error(request_id, -32601, "server/discover is not supported")
                continue
            send_result(
                request_id,
                {
                    "protocolVersion": "2026-07-28",
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "fake-server", "version": "1.0.0"},
                },
            )
            continue
        if method in ("notifications/initialized", "notifications/cancelled"):
            continue
        if method == "tools/list":
            if args.oversized:
                sys.stdout.buffer.write(b"{" + b"x" * (4 * 1024 * 1024 + 16) + b"\n")
                sys.stdout.buffer.flush()
                continue
            cursor = params.get("cursor")
            if cursor is None:
                send_result(
                    request_id,
                    {"tools": [tool_descriptor("echo")], "nextCursor": "1"},
                )
            elif cursor == "1":
                send_result(
                    request_id,
                    {
                        "tools": [
                            tool_descriptor("fail"),
                            tool_descriptor("sample"),
                            tool_descriptor("elicit_twice"),
                            tool_descriptor("roundtrip"),
                            tool_descriptor("exit"),
                        ]
                    },
                )
            else:
                send_result(request_id, {"tools": []})
            continue
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if name == "echo":
                send_result(
                    request_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"name": name, "arguments": arguments},
                                    separators=(",", ":"),
                                ),
                            }
                        ],
                        "isError": False,
                    },
                )
            elif name == "fail":
                send_result(request_id, text_result({"reason": "failed"}, is_error=True))
            elif name == "sample":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": "samp-1",
                        "method": "sampling/createMessage",
                        "params": {
                            "messages": [{"role": "user", "content": "hi"}],
                            "maxTokens": 10,
                        },
                    }
                )
                response = read_response("samp-1")
                if response is None:
                    return
                error = response.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                send_result(
                    request_id,
                    text_result(
                        {
                            "sampling_error_code": code,
                            "has_result": "result" in response,
                        }
                    ),
                )
            elif name == "elicit_twice":
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": "el-1",
                        "method": "elicitation/create",
                        "params": {
                            "message": "confirm?",
                            "continuationToken": "tok-1",
                        },
                    }
                )
                first = read_response("el-1")
                if first is None:
                    return
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": "el-2",
                        "method": "elicitation/create",
                        "params": {
                            "message": "confirm again?",
                            "continuationToken": "tok-1",
                        },
                    }
                )
                second = read_response("el-2")
                if second is None:
                    return
                second_error = second.get("error")
                second_code = second_error.get("code") if isinstance(second_error, dict) else None
                send_result(
                    request_id,
                    text_result(
                        {
                            "first_result": first.get("result"),
                            "second_error_code": second_code,
                        }
                    ),
                )
            elif name == "roundtrip":
                counter = 0
                while True:
                    counter += 1
                    request_key = f"rt-{counter}"
                    send(
                        {
                            "jsonrpc": "2.0",
                            "id": request_key,
                            "method": "roots/list",
                            "params": {},
                        }
                    )
                    response = read_response(request_key)
                    if response is None:
                        return
            elif name == "exit":
                sys.exit(0)
            else:
                send_error(request_id, -32602, "unknown tool")
            continue
        if request_id is not None:
            send_error(request_id, -32601, "method not found")


if __name__ == "__main__":
    main()
