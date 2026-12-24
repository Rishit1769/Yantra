"""App MCP manager tests against a real stdio fixture process."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from yantra.app.mcp import McpManager, McpServerSettings, mcp_error_payload
from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.integrations.mcp.errors import ExternalInvocationFailedError
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, AgentTerminationReason
from yantra.tools import ToolDefinition, ToolRegistry
from yantra.tools.policy import PolicyContext, ToolRiskLevel

OWNER = UUID("00000000-0000-0000-0000-000000000001")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "mcp" / "app_echo_server.py"


def command(*extra: str) -> tuple[str, ...]:
    return (sys.executable, str(FIXTURE), *extra)


def parse_payload(value: Any) -> dict[str, Any]:
    assert isinstance(value, list)
    blocks = cast(list[Any], value)
    first = blocks[0]
    assert isinstance(first, dict)
    block = cast(dict[str, Any], first)
    text = block["text"]
    assert isinstance(text, str)
    parsed: Any = json.loads(text)
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed)


async def call_definition(definition: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    executor = definition.executor
    assert executor is not None
    return parse_payload(await executor(arguments))


def by_name(tools: tuple[ToolDefinition, ...], name: str) -> ToolDefinition:
    for tool in tools:
        if tool.name == name:
            return tool
    raise AssertionError(f"missing tool {name}")


def pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


async def wait_pid_gone(pid: int) -> bool:
    for _ in range(60):
        if pid_gone(pid):
            return True
        await asyncio.sleep(0.05)
    return pid_gone(pid)


def test_mcp_server_settings_validates_shape() -> None:
    with pytest.raises(ValidationError):
        McpServerSettings()
    with pytest.raises(ValidationError):
        McpServerSettings(command=("x",), url="https://example.com/mcp")
    with pytest.raises(ValidationError):
        McpServerSettings(command=("x",), unexpected=True)  # type: ignore[call-arg]
    settings = McpServerSettings(command=("x",))
    with pytest.raises(ValidationError):
        settings.enabled = False


async def test_start_discovers_tools_and_exposes_sanitized_names(tmp_path: Path) -> None:
    manager = McpManager(
        {"my.server": McpServerSettings(command=command())},
        owner_id=OWNER,
        cwd=tmp_path,
    )
    try:
        await manager.start()
        statuses = manager.statuses()
        assert len(statuses) == 1
        status = statuses[0]
        assert status.name == "my.server"
        assert status.state == "ready"
        assert status.tool_count == 3
        assert status.detail is None

        tools = manager.tools()
        assert sorted(tool.name for tool in tools) == [
            "my_server__add",
            "my_server__echo",
            "my_server__fail",
        ]
        for tool in tools:
            assert tool.owner_id == OWNER
            assert tool.risk_level is ToolRiskLevel.HIGH
            assert tool.side_effect.value == "irreversible"
            assert tool.permission_scopes == frozenset({"mcp.call"})
            assert tool.timeout_seconds == 60

        add = by_name(tools, "my_server__add")
        payload = await call_definition(add, {"a": 12, "b": 30})
        assert payload == {"tool": "add", "sum": 42}
    finally:
        await manager.aclose()


async def test_bad_server_fails_isolated_and_aclose_stops_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "parent-secret-value-7c1e"
    monkeypatch.setenv("YANTRA_MCP_PARENT_SECRET", secret)
    servers = {
        "good": McpServerSettings(command=command(), env={"APP_ECHO_MARKER": "configured-value"}),
        "bad": McpServerSettings(command=("/nonexistent/yantra-mcp-binary",)),
        "off": McpServerSettings(command=("/nonexistent/disabled-binary",), enabled=False),
    }
    manager = McpManager(servers, owner_id=OWNER, cwd=tmp_path)
    pid: int | None = None
    try:
        await manager.start()
        statuses = {status.name: status for status in manager.statuses()}
        assert statuses["good"].state == "ready"
        assert statuses["good"].tool_count == 3
        assert statuses["bad"].state == "failed"
        assert statuses["bad"].detail
        assert secret not in statuses["bad"].detail
        assert statuses["off"].state == "disabled"
        assert statuses["off"].tool_count == 0
        assert all(tool.name.startswith("good__") for tool in manager.tools())

        echo = by_name(manager.tools(), "good__echo")
        payload = await call_definition(echo, {"message": "hello"})
        assert payload["arguments"] == {"message": "hello"}
        child_env = payload["env"]
        assert isinstance(child_env, dict)
        assert child_env["APP_ECHO_MARKER"] == "configured-value"
        assert "YANTRA_MCP_PARENT_SECRET" not in child_env
        assert secret not in json.dumps(child_env)
        assert "PATH" in child_env
        pid_value = payload["pid"]
        assert isinstance(pid_value, int)
        pid = pid_value
        assert not pid_gone(pid)
    finally:
        await manager.aclose()

    assert pid is not None
    assert await wait_pid_gone(pid)
    await manager.aclose()


async def test_error_result_message_reaches_engine_without_crashing(tmp_path: Path) -> None:
    manager = McpManager(
        {"demo": McpServerSettings(command=command())},
        owner_id=OWNER,
        cwd=tmp_path,
    )
    await manager.start()
    try:
        registry = ToolRegistry()
        for definition in manager.tools():
            registry.register(definition)
        provider = ScriptedFailProvider()
        providers = ProviderRegistry()
        providers.register(provider, display_name="Scripted provider", is_local=True)
        gateway = ModelGateway(providers, default_model="scripted/test")
        engine = AgentExecutionEngine(gateway, registry)
        principal = Principal(
            owner_id=OWNER,
            tenant_id=OWNER,
            instance_id=OWNER,
            channel="local",
            policy_ref="local:none",
            trust_level=TrustLevel.STANDARD,
        )
        result = await engine.run(
            AgentRunConfig(
                model="scripted/test",
                messages=(
                    Message(
                        role=MessageRole.USER,
                        content=(TextContent(text="Call the failing MCP tool."),),
                    ),
                ),
                max_steps=3,
                max_tool_calls=1,
                timeout_seconds=10,
                tool_names=("demo__fail",),
                permission_context=PolicyContext(granted_scopes=frozenset({"mcp.call"})),
                allow_legacy_unscoped_tools=False,
            ),
            principal=principal,
        )
    finally:
        await manager.aclose()

    assert result.termination_reason is AgentTerminationReason.FINAL_RESPONSE
    assert result.output == "The tool failed and I recovered."
    assert len(result.tool_results) == 1
    tool_result = result.tool_results[0]
    assert isinstance(tool_result.result, dict)
    assert tool_result.result["ok"] is False
    assert tool_result.result["status"] == "failed"
    assert "server failure: boom" in str(tool_result.result["error"])
    assert len(provider.requests) == 2
    second_messages = provider.requests[1].messages
    observations = [
        message.tool_result
        for message in second_messages
        if message.role is MessageRole.TOOL and message.tool_result is not None
    ]
    assert len(observations) == 1
    assert observations[0].result == tool_result.result


async def test_name_cleaning_collisions_and_execution_mapping(tmp_path: Path) -> None:
    manager = McpManager(
        {"svc": McpServerSettings(command=command("--extra-names"))},
        owner_id=OWNER,
        cwd=tmp_path,
    )
    try:
        await manager.start()
        tools = manager.tools()
        names = [tool.name for tool in tools]
        assert len(names) == 6
        assert len(set(names)) == len(names)
        for name in names:
            assert len(name) <= 64
            assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name)
        extras = [tool for tool in tools if tool.name not in {"svc__add", "svc__echo", "svc__fail"}]
        assert len(extras) == 3
        payloads: list[dict[str, Any]] = []
        for tool in extras:
            payloads.append(await call_definition(tool, {"message": "x"}))
        values = {payload["tool"] for payload in payloads}
        assert values == {"dup.name", "dup_name", "long" + "a" * 80}
        assert any(len(tool.name) == 64 for tool in extras)
    finally:
        await manager.aclose()


class ScriptedFailProvider:
    provider_id = "scripted"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        observations = [
            message.tool_result
            for message in request.messages
            if message.role is MessageRole.TOOL and message.tool_result is not None
        ]
        if not observations:
            return ModelResponse(
                request_id=request.request_id,
                provider_id=self.provider_id,
                model_id=request.model_id,
                message=Message(
                    role=MessageRole.ASSISTANT,
                    tool_calls=(
                        ToolCall(
                            call_id="fail-call-1",
                            name="demo__fail",
                            arguments={"message": "server failure: boom"},
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
                usage=TokenUsage(input_tokens=8, output_tokens=3, total_tokens=11),
            )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="The tool failed and I recovered."),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=12, output_tokens=9, total_tokens=21),
        )


async def test_fail_tool_returns_error_message_payload(tmp_path: Path) -> None:
    manager = McpManager(
        {"demo": McpServerSettings(command=command())},
        owner_id=OWNER,
        cwd=tmp_path,
    )
    try:
        await manager.start()
        fail_tool = by_name(manager.tools(), "demo__fail")
        executor = fail_tool.executor
        assert executor is not None
        payload = await executor({"message": "server failure: boom"})
    finally:
        await manager.aclose()
    assert isinstance(payload, dict)
    assert payload["ok"] is False
    assert payload["status"] == "failed"
    assert "server failure: boom" in payload["error"]


def test_mcp_error_payload_unknown_outcome_and_hidden_content() -> None:
    unknown = "Outcome unknown: check whether it took effect before trying again."
    for status in ("ambiguous", "timed_out"):
        payload = mcp_error_payload(
            ExternalInvocationFailedError(
                status,
                "transport_error",
                content=[{"type": "text", "text": "hidden"}],
            )
        )
        assert payload["ok"] is False
        assert payload["status"] == status
        assert payload["error"] == unknown
    error = ExternalInvocationFailedError(
        "failed",
        "tool_error",
        content=[{"type": "text", "text": "secret server text"}],
    )
    assert "secret server text" not in str(error)
    payload = mcp_error_payload(error)
    assert payload["error"] == "secret server text"
    fallback = mcp_error_payload(ExternalInvocationFailedError("failed", None))
    assert fallback["error"] == "failed"


def test_command_string_with_args_matches_the_common_style() -> None:
    settings = McpServerSettings.model_validate({"command": "npx", "args": ["-y", "server"]})
    assert settings.command == ("npx", "-y", "server")
    assert McpServerSettings.model_validate({"command": ["npx", "-y"]}).command == ("npx", "-y")
    assert McpServerSettings.model_validate({"command": ["npx"], "args": ["-y"]}).command == (
        "npx",
        "-y",
    )
    for bad in ({"command": "npx", "args": "-y"}, {"url": "https://x.test/mcp", "args": ["-y"]}):
        with pytest.raises(ValidationError):
            McpServerSettings.model_validate(bad)


def test_command_string_with_spaces_is_not_split_silently() -> None:
    with pytest.raises(ValidationError, match="args"):
        McpServerSettings.model_validate({"command": "npx -y server"})


def test_invalid_server_config_names_the_key_without_leaking_values() -> None:
    from yantra.app.mcp import parse_server_settings
    from yantra.core.errors import ConfigurationError

    with pytest.raises(ConfigurationError) as caught:
        parse_server_settings("demo", {"command": ["x"], "envv": {"TOKEN": "s3cret"}})
    assert "mcp.demo.envv" in str(caught.value)
    assert "s3cret" not in str(caught.value)
