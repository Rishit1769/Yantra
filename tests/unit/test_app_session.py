"""Headless HarnessSession behavior with a scripted provider."""

from __future__ import annotations

import asyncio
import json
import platform
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, JsonValue

import yantra.app.session as session_module
from yantra.app.approvals import AppApprovalProvider
from yantra.app.events import (
    AppEvent,
    ApprovalClosed,
    ApprovalNeeded,
    Notice,
    ToolFinished,
    ToolStarted,
)
from yantra.app.session import HarnessSession, SessionComponents
from yantra.app.settings import Mode, Settings
from yantra.app.transcript import (
    OUTCOME_UNKNOWN_TEXT,
    create_transcript,
    load_transcript,
    open_transcript,
    sessions_directory,
)
from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.messages import (
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
)
from yantra.core.states import RunState
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime.models import AgentRunConfig, AgentRunResult, AgentTerminationReason
from yantra.tools.approvals import ApprovalRequest, ApprovalStatus
from yantra.tools.base import ExecutionMode, SideEffect, ToolDefinition
from yantra.tools.execution import canonical_json_digest
from yantra.tools.policy import PolicyEffect, PolicyReason, ToolRiskLevel
from yantra.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
def isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_home = tmp_path / "data-home"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    return data_home


class ReadInput(BaseModel):
    path: str = "."


class WriteInput(BaseModel):
    path: str
    content: str


class EditInput(BaseModel):
    path: str
    old_text: str
    new_text: str
    replace_all: bool = False


class ShellInput(BaseModel):
    command: str
    timeout_seconds: float | None = None


class EchoInput(BaseModel):
    text: str = ""


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, JsonValue]]] = []
        self.registry = ToolRegistry()
        specs: tuple[tuple[str, type[BaseModel], str, ToolRiskLevel, SideEffect], ...] = (
            ("read", ReadInput, "filesystem.read", ToolRiskLevel.LOW, SideEffect.READ_ONLY),
            ("glob", ReadInput, "filesystem.read", ToolRiskLevel.LOW, SideEffect.READ_ONLY),
            ("grep", ReadInput, "filesystem.read", ToolRiskLevel.LOW, SideEffect.READ_ONLY),
            ("write", WriteInput, "filesystem.write", ToolRiskLevel.MEDIUM, SideEffect.REVERSIBLE),
            ("edit", EditInput, "filesystem.write", ToolRiskLevel.MEDIUM, SideEffect.REVERSIBLE),
            (
                "shell",
                ShellInput,
                "workspace.execute",
                ToolRiskLevel.HIGH,
                SideEffect.REVERSIBLE,
            ),
            ("srv__echo", EchoInput, "mcp.call", ToolRiskLevel.HIGH, SideEffect.REVERSIBLE),
        )
        for name, model, scope, risk, side_effect in specs:
            self.registry.register(
                ToolDefinition(
                    name=name,
                    description=f"fake {name}",
                    input_model=model,
                    executor=self._executor(name),
                    execution_mode=ExecutionMode.SYNC,
                    permission_scopes=frozenset({scope}),
                    risk_level=risk,
                    side_effect=side_effect,
                )
            )

    def _executor(self, name: str) -> Callable[[Any], dict[str, JsonValue]]:
        def execute(arguments: BaseModel) -> dict[str, JsonValue]:
            payload: dict[str, JsonValue] = arguments.model_dump(mode="json")
            self.calls.append((name, payload))
            if name == "shell":
                command = payload.get("command")
                return {"ok": True, "exit_code": 0, "output": command}
            return {"ok": True, "tool": name}

        return execute

    def preview(self, tool_name: str, arguments: dict[str, JsonValue]) -> str | None:
        if tool_name in {"write", "edit"}:
            return f"--- a/{arguments.get('path', '')}\n+++ b/{arguments.get('path', '')}"
        return None


class ScriptedProvider:
    provider_id = "scripted"
    capabilities = ProviderCapabilities(text=True, tool_calling=True, token_usage=True)

    def __init__(self, responder: Callable[[ModelRequest], ModelResponse]) -> None:
        self._responder = responder
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return self._responder(request)


def _message_text(message: Message) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def _usage(input_tokens: int = 10, output_tokens: int = 5) -> TokenUsage:
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


def _text_response(request: ModelRequest, text: str, *, input_tokens: int = 10) -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="scripted",
        model_id=request.model_id,
        message=Message(role=MessageRole.ASSISTANT, content=(TextContent(text=text),)),
        finish_reason=FinishReason.STOP,
        usage=_usage(input_tokens=input_tokens),
    )


def _tool_response(
    request: ModelRequest,
    call_id: str,
    name: str,
    arguments: dict[str, JsonValue],
    *,
    input_tokens: int = 10,
) -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="scripted",
        model_id=request.model_id,
        message=Message(
            role=MessageRole.ASSISTANT,
            content=(),
            tool_calls=(ToolCall(call_id=call_id, name=name, arguments=arguments),),
        ),
        finish_reason=FinishReason.TOOL_CALLS,
        usage=_usage(input_tokens=input_tokens),
    )


def _gateway(provider: ScriptedProvider) -> ModelGateway:
    registry = ProviderRegistry()
    registry.register(provider, is_local=True)
    return ModelGateway(registry, default_model="scripted/model")


def _settings(mode: Mode = Mode.ASK, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "model": "scripted/model",
        "mode": mode,
        "max_steps": 8,
        "max_tool_calls": 20,
        "turn_timeout_seconds": 10.0,
    }
    values.update(overrides)
    return Settings(**values)


async def _open(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    provider: ScriptedProvider,
    *,
    mode: Mode = Mode.ASK,
    resume: UUID | None = None,
    tools: FakeTools | None = None,
    **settings_overrides: Any,
) -> tuple[HarnessSession, FakeTools, list[AppEvent]]:
    fake_tools = tools if tools is not None else FakeTools()

    async def loader(settings: Settings, workspace_path: Path, principal: Any) -> SessionComponents:
        return SessionComponents(registry=fake_tools.registry, preview=fake_tools.preview)

    monkeypatch.setattr(session_module, "_load_components", loader)
    events: list[AppEvent] = []

    async def emit(event: AppEvent) -> None:
        events.append(event)

    session = await HarnessSession.open(
        _settings(mode=mode, **settings_overrides),
        workspace,
        emit=emit,
        resume=resume,
        gateway=_gateway(provider),
    )
    return session, fake_tools, events


async def _wait_event(
    events: list[AppEvent],
    event_type: type[AppEvent],
    *,
    count: int = 1,
    timeout: float = 5.0,
) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        matches = [event for event in events if isinstance(event, event_type)]
        if len(matches) >= count:
            return matches[count - 1]
        await asyncio.sleep(0.005)
    raise AssertionError(f"timed out waiting for {event_type.__name__}")


def test_two_turns_share_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            last_user = next(
                message
                for message in reversed(request.messages)
                if message.role is MessageRole.USER
            )
            return _text_response(request, f"answer to {_message_text(last_user)}")

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(monkeypatch, workspace, provider)
        try:
            first = await session.send("hello")
            second = await session.send("again")
            history = session.history
        finally:
            await session.aclose()

        assert first.ok is True
        assert second.ok is True
        assert first.reason == "final_response"
        assert len(provider.requests) == 2
        first_messages = provider.requests[0].messages
        assert first_messages[0].role is MessageRole.SYSTEM
        assert len(first_messages) == 2
        assert _message_text(first_messages[1]) == "hello"
        second_messages = provider.requests[1].messages
        assert second_messages[0].role is MessageRole.SYSTEM
        texts = [(message.role, _message_text(message)) for message in second_messages[1:]]
        assert (MessageRole.USER, "hello") in texts
        assert (MessageRole.ASSISTANT, "answer to hello") in texts
        assert texts[-1] == (MessageRole.USER, "again")
        assert [message.role for message in history] == [
            MessageRole.USER,
            MessageRole.ASSISTANT,
            MessageRole.USER,
            MessageRole.ASSISTANT,
        ]

    asyncio.run(scenario())


def test_system_prompt_has_context_tools_and_project_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        provider = ScriptedProvider(lambda request: _text_response(request, "ok"))
        workspace = tmp_path / "repo"
        workspace.mkdir()
        (workspace / "AGENTS.md").write_text(
            "START_MARKER\n" + "x" * 40000 + "\nTAIL_MARKER\n", encoding="utf-8"
        )
        session, _, _ = await _open(monkeypatch, workspace, provider, mode=Mode.PLAN)
        try:
            await session.send("hi")
        finally:
            await session.aclose()
        system = provider.requests[0].messages[0]
        assert system.role is MessageRole.SYSTEM
        prompt = _message_text(system)
        assert str(workspace.resolve()) in prompt
        assert datetime.now().astimezone().date().isoformat() in prompt
        assert platform.system() in prompt
        assert "Mode: plan" in prompt
        assert "AGENTS.md" in prompt
        assert "START_MARKER" in prompt
        assert "TAIL_MARKER" not in prompt
        assert "honest" in prompt.lower()
        offered = [tool.name for tool in provider.requests[0].tools]
        assert set(offered) == {"read", "glob", "grep"}

        second_provider = ScriptedProvider(lambda request: _text_response(request, "ok"))
        second_workspace = tmp_path / "repo2"
        second_workspace.mkdir()
        (second_workspace / "YANTRA.md").write_text("YANTRA RULE", encoding="utf-8")
        second, _, _ = await _open(monkeypatch, second_workspace, second_provider)
        try:
            await second.send("hi")
        finally:
            await second.aclose()
        second_prompt = _message_text(second_provider.requests[0].messages[0])
        assert "YANTRA.md" in second_prompt
        assert "YANTRA RULE" in second_prompt

    asyncio.run(scenario())


_APPROVAL_MODES: tuple[tuple[Mode, str, bool, bool], ...] = (
    (Mode.ASK, "write", True, True),
    (Mode.AUTO_EDIT, "write", False, True),
    (Mode.FULL, "write", False, True),
    (Mode.PLAN, "write", False, False),
    (Mode.ASK, "shell", True, True),
    (Mode.AUTO_EDIT, "shell", True, True),
    (Mode.FULL, "shell", False, True),
    (Mode.PLAN, "shell", False, False),
    (Mode.ASK, "srv__echo", True, True),
    (Mode.AUTO_EDIT, "srv__echo", True, True),
    (Mode.FULL, "srv__echo", False, True),
    (Mode.PLAN, "srv__echo", False, False),
)


@pytest.mark.parametrize(
    ("mode", "tool_name", "needs_approval", "should_execute"),
    _APPROVAL_MODES,
    ids=[f"{mode.value}-{tool}" for mode, tool, _, _ in _APPROVAL_MODES],
)
def test_every_mode_enforces_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: Mode,
    tool_name: str,
    needs_approval: bool,
    should_execute: bool,
) -> None:
    async def scenario() -> None:
        arguments: dict[str, JsonValue]
        if tool_name == "write":
            arguments = {"path": "a.txt", "content": "hi"}
        elif tool_name == "shell":
            arguments = {"command": "echo hi"}
        else:
            arguments = {"text": "hi"}

        def responder(request: ModelRequest) -> ModelResponse:
            if any(message.role is MessageRole.TOOL for message in request.messages):
                return _text_response(request, "done")
            return _tool_response(request, "call-1", tool_name, arguments)

        provider = ScriptedProvider(responder)
        workspace = tmp_path / f"repo-{mode.value}-{tool_name}"
        workspace.mkdir()
        session, tools, events = await _open(monkeypatch, workspace, provider, mode=mode)
        try:
            task = asyncio.create_task(session.send("use tool"))
            for _ in range(1000):
                approvals = [event for event in events if isinstance(event, ApprovalNeeded)]
                if approvals:
                    assert session.answer(approvals[0].request_id, "once") is True
                    break
                if task.done():
                    break
                await asyncio.sleep(0.002)
            finish = await asyncio.wait_for(task, timeout=5)
            approvals = [event for event in events if isinstance(event, ApprovalNeeded)]
            offered = [tool.name for tool in provider.requests[0].tools]
            denied = any(isinstance(event, ToolFinished) and event.is_error for event in events)
        finally:
            await session.aclose()

        assert finish.ok is True
        assert (len(approvals) == 1) is needs_approval
        assert (len(tools.calls) == 1) is should_execute
        if mode is Mode.PLAN:
            assert tool_name not in offered
            assert denied is True
        else:
            assert tool_name in offered

    asyncio.run(scenario())


def test_session_approval_for_shell_only_covers_exact_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            last = request.messages[-1]
            if last.role is MessageRole.TOOL:
                return _text_response(request, "done")
            last_user = next(
                message
                for message in reversed(request.messages)
                if message.role is MessageRole.USER
            )
            command = "echo one" if "one" in _message_text(last_user) else "echo two"
            return _tool_response(request, f"call-{command[-3:]}", "shell", {"command": command})

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, tools, events = await _open(monkeypatch, workspace, provider)
        try:
            first_task = asyncio.create_task(session.send("run one"))
            first_needed = await _wait_event(events, ApprovalNeeded)
            assert first_needed.tool_name == "shell"
            assert first_needed.arguments["command"] == "echo one"
            assert session.busy is True
            with pytest.raises(RuntimeError):
                await session.send("blocked while busy")
            assert session.answer(first_needed.request_id, "session") is True
            first_finish = await asyncio.wait_for(first_task, timeout=5)
            assert first_finish.ok is True

            second_task = asyncio.create_task(session.send("run two"))
            second_needed = await _wait_event(events, ApprovalNeeded, count=2)
            assert second_needed.arguments["command"] == "echo two"
            assert session.answer(second_needed.request_id, "deny") is True
            second_finish = await asyncio.wait_for(second_task, timeout=5)
            approvals = [event for event in events if isinstance(event, ApprovalNeeded)]
            closed = [event for event in events if isinstance(event, ApprovalClosed)]
            finished = [event for event in events if isinstance(event, ToolFinished)]
        finally:
            await session.aclose()

        assert second_finish.ok is True
        assert len(approvals) == 2
        assert [event.outcome for event in closed] == ["approved", "denied"]
        assert [payload["command"] for _, payload in tools.calls] == ["echo one"]
        assert len(finished) == 2
        assert finished[1].is_error is True

    asyncio.run(scenario())


def test_session_approval_for_write_remembers_tool_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            if request.messages[-1].role is MessageRole.TOOL:
                return _text_response(request, "done")
            count = sum(1 for message in request.messages if message.role is MessageRole.USER)
            return _tool_response(
                request,
                f"write-{count}",
                "write",
                {"path": f"file{count}.txt", "content": "data"},
            )

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, tools, events = await _open(monkeypatch, workspace, provider)
        try:
            first_task = asyncio.create_task(session.send("first"))
            needed = await _wait_event(events, ApprovalNeeded)
            assert needed.tool_name == "write"
            assert needed.diff is not None
            assert "--- a/file1.txt" in needed.diff
            assert session.answer(needed.request_id, "session") is True
            await asyncio.wait_for(first_task, timeout=5)
            second_finish = await asyncio.wait_for(session.send("second"), timeout=5)
            approvals = [event for event in events if isinstance(event, ApprovalNeeded)]
        finally:
            await session.aclose()
        assert second_finish.ok is True
        assert len(approvals) == 1
        assert len(tools.calls) == 2

    asyncio.run(scenario())


def test_crash_after_tool_started_resume_does_not_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        writer = create_transcript(workspace, "scripted/model")
        session_id = writer.id
        call = ToolCall(
            call_id="crash-1",
            name="write",
            arguments={"path": "a.txt", "content": "hi"},
        )
        writer.write_user("write a file")
        writer.write_message(Message(role=MessageRole.ASSISTANT, content=(), tool_calls=(call,)))
        writer.write_tool_started(call)
        writer.close()

        provider = ScriptedProvider(lambda request: _text_response(request, "continued"))
        tools = FakeTools()
        session, opened_tools, _ = await _open(
            monkeypatch,
            workspace,
            provider,
            resume=session_id,
            tools=tools,
        )
        try:
            assert tools.calls == []
            repaired = session.history[-1]
            assert repaired.role is MessageRole.TOOL
            assert repaired.tool_result is not None
            assert isinstance(repaired.tool_result.result, dict)
            assert repaired.tool_result.result["message"] == OUTCOME_UNKNOWN_TEXT
            finish = await session.send("continue")
            request_messages = provider.requests[0].messages
        finally:
            await session.aclose()
        assert finish.ok is True
        assert tools.calls == []
        assert opened_tools is tools
        assert any(
            message.role is MessageRole.TOOL
            and message.tool_result is not None
            and isinstance(message.tool_result.result, dict)
            and message.tool_result.result["message"] == OUTCOME_UNKNOWN_TEXT
            for message in request_messages
        )
        state = load_transcript(session_id)
        assert state.pending_synthetic == ()
        assert any(
            message.role is MessageRole.TOOL
            and message.tool_result is not None
            and message.tool_result.call_id == "crash-1"
            for message in state.history
        )

    asyncio.run(scenario())


def test_cancel_then_new_turn_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            last = request.messages[-1]
            if last.role is MessageRole.TOOL:
                return _text_response(request, "tool finished")
            if last.role is MessageRole.USER and "start" in _message_text(last):
                return _tool_response(request, "call-start", "shell", {"command": "sleep 1"})
            return _text_response(request, "fresh answer")

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        try:
            task = asyncio.create_task(session.send("start"))
            await _wait_event(events, ApprovalNeeded)
            session.cancel()
            cancelled = await asyncio.wait_for(task, timeout=5)
            assert session.busy is False
            assert cancelled.ok is False
            assert cancelled.reason == "cancelled"
            for message in session.history:
                if message.role is MessageRole.ASSISTANT:
                    for call in message.tool_calls:
                        assert any(
                            other.role is MessageRole.TOOL
                            and other.tool_result is not None
                            and other.tool_result.call_id == call.call_id
                            for other in session.history
                        )
            fresh = await asyncio.wait_for(session.send("after cancel"), timeout=5)
        finally:
            await session.aclose()
        assert fresh.ok is True
        assert "fresh answer" in fresh.output

    asyncio.run(scenario())


def test_compaction_keeps_last_two_user_turns_and_tool_pairs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class CompactionProvider(ScriptedProvider):
            def __init__(self) -> None:
                super().__init__(self.respond)
                self.summary_calls = 0

            def respond(self, request: ModelRequest) -> ModelResponse:
                last = request.messages[-1]
                if last.role is MessageRole.USER and _message_text(last).startswith(
                    "Summarize this conversation"
                ):
                    self.summary_calls += 1
                    return _text_response(request, "SUMMARY TEXT")
                if last.role is MessageRole.TOOL:
                    return _text_response(request, "final after tool")
                count = sum(1 for message in request.messages if message.role is MessageRole.USER)
                return _tool_response(
                    request,
                    f"call-{count}",
                    "shell",
                    {"command": f"echo turn{count}"},
                )

        compactor = CompactionProvider()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, compactor, mode=Mode.FULL)
        try:
            for text in ("one", "two", "three"):
                finish = await session.send(text)
                assert finish.ok is True
            compacted = await session.compact()
            history = session.history
            state = load_transcript(session.id)
        finally:
            await session.aclose()

        assert compactor.summary_calls == 1
        assert compacted is True
        assert history[0].role is MessageRole.USER
        assert "Summary of earlier conversation:\nSUMMARY TEXT" in _message_text(history[0])
        assert [message.role for message in history[1:]] == [
            MessageRole.USER,
            MessageRole.ASSISTANT,
            MessageRole.TOOL,
            MessageRole.ASSISTANT,
            MessageRole.USER,
            MessageRole.ASSISTANT,
            MessageRole.TOOL,
            MessageRole.ASSISTANT,
        ]
        call_ids = {
            call.call_id
            for message in history
            if message.role is MessageRole.ASSISTANT
            for call in message.tool_calls
        }
        result_ids = {
            message.tool_result.call_id
            for message in history
            if message.role is MessageRole.TOOL and message.tool_result is not None
        }
        assert call_ids
        assert call_ids == result_ids
        assert not any(
            message.role is MessageRole.USER and _message_text(message) == "one"
            for message in history
        )
        assert len(state.history) == len(history)
        assert [message.role for message in state.history] == [message.role for message in history]
        records = [
            json.loads(line)
            for line in (sessions_directory() / f"{session.id}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert any(record.get("type") == "compaction" for record in records)
        assert not any(isinstance(event, Notice) and event.level == "warning" for event in events)

    asyncio.run(scenario())


def test_auto_compaction_triggers_above_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class AutoCompactionProvider(ScriptedProvider):
            def __init__(self) -> None:
                super().__init__(self.respond)
                self.summary_calls = 0

            def respond(self, request: ModelRequest) -> ModelResponse:
                last = request.messages[-1]
                if last.role is MessageRole.USER and _message_text(last).startswith(
                    "Summarize this conversation"
                ):
                    self.summary_calls += 1
                    return _text_response(request, "AUTO SUMMARY", input_tokens=50)
                return _text_response(request, "reply", input_tokens=800)

        provider = AutoCompactionProvider()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(
            monkeypatch,
            workspace,
            provider,
            mode=Mode.FULL,
            context_window=1000,
        )
        try:
            for index in range(4):
                finish = await session.send(f"message {index}")
                assert finish.ok is True
            history = session.history
        finally:
            await session.aclose()
        assert provider.summary_calls == 1
        assert "AUTO SUMMARY" in _message_text(history[0])
        assert (
            any(
                message.role is MessageRole.USER and _message_text(message) == "message 0"
                for message in history
            )
            is False
        )
        assert any(
            message.role is MessageRole.USER and _message_text(message) == "message 3"
            for message in history
        )

    asyncio.run(scenario())


def test_compaction_failure_warns_and_keeps_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class FailingSummaryProvider(ScriptedProvider):
            def __init__(self) -> None:
                super().__init__(self.respond)
                self.summary_calls = 0

            def respond(self, request: ModelRequest) -> ModelResponse:
                last = request.messages[-1]
                if last.role is MessageRole.USER and _message_text(last).startswith(
                    "Summarize this conversation"
                ):
                    self.summary_calls += 1
                    raise ValueError("summary failed")
                return _text_response(request, "reply")

        provider = FailingSummaryProvider()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        try:
            for text in ("first", "second", "third"):
                await session.send(text)
            before = session.history
            compacted = await session.compact()
            after = session.history
        finally:
            await session.aclose()
        assert provider.summary_calls == 1
        assert compacted is False
        assert after == before
        notices = [event for event in events if isinstance(event, Notice)]
        assert any(
            notice.level == "warning" and "Could not compact" in notice.text for notice in notices
        )

    asyncio.run(scenario())


def test_tool_started_is_written_before_tool_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class OrderingEngine:
            def __init__(self) -> None:
                self.record_seen = False

            async def run(
                self,
                config: AgentRunConfig,
                *,
                observer: Any = None,
                cancellation: Any = None,
            ) -> AgentRunResult:
                assert observer is not None
                call = ToolCall(
                    call_id="order-1",
                    name="write",
                    arguments={"path": "a.txt", "content": "hi"},
                )
                assistant = Message(
                    role=MessageRole.ASSISTANT,
                    content=(TextContent(text="calling"),),
                    tool_calls=(call,),
                )
                await observer.on_message(assistant)
                await observer.on_tool_started(call)
                self.record_seen = _transcript_has_record("tool_started")
                result = ToolResult(
                    call_id="order-1", name="write", result={"ok": True}, is_error=False
                )
                await observer.on_tool_finished(call, result)
                final = Message(role=MessageRole.ASSISTANT, content=(TextContent(text="done"),))
                await observer.on_message(final)
                return AgentRunResult(
                    run_id=config.run_id,
                    session_id=config.session_id,
                    state=RunState.COMPLETED,
                    termination_reason=AgentTerminationReason.FINAL_RESPONSE,
                    final_message=final,
                    steps=(),
                    tool_results=(result,),
                    usage=_usage(),
                )

        engine = OrderingEngine()

        def fake_factory(
            gateway: Any, registry: Any, approvals: Any, principal: Any
        ) -> OrderingEngine:
            return engine

        monkeypatch.setattr(session_module, "_create_engine", fake_factory)
        provider = ScriptedProvider(lambda request: _text_response(request, "unused"))
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        try:
            finish = await session.send("write it")
            records = [
                json.loads(line)
                for line in (sessions_directory() / f"{session.id}.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
        finally:
            await session.aclose()

        assert finish.ok is True
        assert engine.record_seen is True
        types = [record.get("type") for record in records]
        assert types.index("tool_started") < types.index("message", types.index("tool_started"))
        started = [event for event in events if isinstance(event, ToolStarted)]
        finished = [event for event in events if isinstance(event, ToolFinished)]
        assert started[0].call_id == "order-1"
        assert started[0].name == "write"
        assert finished[0].call_id == "order-1"
        assert finished[0].seconds >= 0.0

    asyncio.run(scenario())


def _transcript_has_record(kind: str) -> bool:
    directory = sessions_directory()
    if not directory.is_dir():
        return False
    for path in directory.glob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                decoded: object = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                record = cast(dict[str, JsonValue], decoded)
                if record.get("type") == kind:
                    return True
    return False


def test_set_mode_set_model_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        provider = ScriptedProvider(lambda request: _text_response(request, "ok"))
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(monkeypatch, workspace, provider)
        session_id = session.id
        assert session.mode is Mode.ASK
        session.set_mode("auto-edit")
        assert session.mode is Mode.AUTO_EDIT
        with pytest.raises(ValueError):
            session.set_mode("invalid")
        session.set_model("scripted/other")
        assert session.model == "scripted/other"
        finish = await session.send("hello")
        assert finish.ok is True
        await session.aclose()
        await session.aclose()
        state = load_transcript(session_id)
        assert state.history

    asyncio.run(scenario())


def test_long_commands_differing_at_end_need_separate_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        prefix = "echo " + "a" * 2990
        first_command = prefix + " first"
        second_command = prefix + " second"

        def responder(request: ModelRequest) -> ModelResponse:
            if request.messages[-1].role is MessageRole.TOOL:
                return _text_response(request, "done")
            last_user = next(
                message
                for message in reversed(request.messages)
                if message.role is MessageRole.USER
            )
            command = first_command if "one" in _message_text(last_user) else second_command
            return _tool_response(request, f"call-{command[-6:]}", "shell", {"command": command})

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, tools, events = await _open(monkeypatch, workspace, provider)
        try:
            first_task = asyncio.create_task(session.send("run one"))
            first_needed = await _wait_event(events, ApprovalNeeded)
            assert first_needed.arguments["command"] == first_command
            assert session.answer(first_needed.request_id, "session") is True
            await asyncio.wait_for(first_task, timeout=5)

            second_task = asyncio.create_task(session.send("run two"))
            second_needed = await _wait_event(events, ApprovalNeeded, count=2)
            assert second_needed.arguments["command"] == second_command
            assert session.answer(second_needed.request_id, "deny") is True
            await asyncio.wait_for(second_task, timeout=5)
            approvals = [event for event in events if isinstance(event, ApprovalNeeded)]
        finally:
            await session.aclose()

        assert len(approvals) == 2
        assert len(first_command) > 3000
        assert len(second_command) > 3000
        assert [payload["command"] for _, payload in tools.calls] == [first_command]

    asyncio.run(scenario())


def test_unmatched_approval_call_is_denied_with_error_notice() -> None:
    async def scenario() -> None:
        events: list[AppEvent] = []

        async def emit(event: AppEvent) -> None:
            events.append(event)

        provider = AppApprovalProvider(emit=emit, find_call=lambda tool, digest: None)
        request = ApprovalRequest(
            request_id=uuid4(),
            run_id=uuid4(),
            session_id=uuid4(),
            invocation_id=uuid4(),
            tool_name="shell",
            definition_identity=1,
            required_scopes=frozenset(),
            risk_level=ToolRiskLevel.LOW,
            policy_effect=PolicyEffect.APPROVAL_REQUIRED,
            policy_reason=PolicyReason.APPROVAL_REQUIRED,
            arguments_sha256=canonical_json_digest({"command": "true"}),
            authorization_sha256="a" * 64,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        decision = await provider.request_approval(request)
        assert decision.status is ApprovalStatus.DENIED
        assert not any(isinstance(event, ApprovalNeeded) for event in events)
        assert any(isinstance(event, Notice) and event.level == "error" for event in events)

    asyncio.run(scenario())


def test_approval_summaries_are_specific(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases: list[tuple[str, str, dict[str, JsonValue], str]] = [
        ("run", "shell", {"command": "echo hi"}, "Run a command"),
        ("write", "write", {"path": "out.txt", "content": "x"}, "Write out.txt"),
        (
            "edit",
            "edit",
            {"path": "out.txt", "old_text": "x", "new_text": "y"},
            "Change out.txt",
        ),
        ("mcp", "srv__echo", {"text": "hi"}, "Call echo on MCP server srv"),
    ]

    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            if request.messages[-1].role is MessageRole.TOOL:
                return _text_response(request, "done")
            last_user = next(
                message
                for message in reversed(request.messages)
                if message.role is MessageRole.USER
            )
            key = _message_text(last_user)
            for label, tool_name, arguments, _summary in cases:
                if key == label:
                    return _tool_response(request, f"call-{label}", tool_name, arguments)
            raise AssertionError(f"unexpected prompt {key}")

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        try:
            for index, (label, _tool, _arguments, expected_summary) in enumerate(cases, start=1):
                task = asyncio.create_task(session.send(label))
                needed = await _wait_event(events, ApprovalNeeded, count=index)
                assert needed.summary == expected_summary
                assert session.answer(needed.request_id, "once") is True
                finish = await asyncio.wait_for(task, timeout=5)
                assert finish.ok is True
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_aclose_waits_for_running_turn_to_record_before_closing_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            if request.messages[-1].role is MessageRole.TOOL:
                return _text_response(request, "done")
            return _tool_response(request, "call-close", "shell", {"command": "echo hi"})

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        task = asyncio.create_task(session.send("run"))
        await _wait_event(events, ApprovalNeeded)
        session_id = session.id
        await session.aclose()
        finish = await asyncio.wait_for(task, timeout=5)
        records = [
            json.loads(line)
            for line in (sessions_directory() / f"{session_id}.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert finish.reason == "cancelled"
        assert finish.ok is False
        assert any(
            record.get("type") == "turn_finished" and record.get("reason") == "cancelled"
            for record in records
        )

    asyncio.run(scenario())


def test_cancelled_send_repairs_history_before_turn_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        def responder(request: ModelRequest) -> ModelResponse:
            if request.messages[-1].role is MessageRole.TOOL:
                return _text_response(request, "done")
            return _tool_response(request, "call-cancel", "shell", {"command": "echo hi"})

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, events = await _open(monkeypatch, workspace, provider)
        try:
            task = asyncio.create_task(session.send("run"))
            await _wait_event(events, ApprovalNeeded)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            history = session.history
            assert any(
                message.role is MessageRole.TOOL
                and message.tool_result is not None
                and message.tool_result.call_id == "call-cancel"
                for message in history
            )
            records = [
                json.loads(line)
                for line in (sessions_directory() / f"{session.id}.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
            ]
            types = [record.get("type") for record in records]
            assert types.index("turn_finished") > max(
                index for index, kind in enumerate(types) if kind == "message"
            )
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_compaction_keeps_one_or_zero_long_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class SummaryProvider(ScriptedProvider):
            def __init__(self) -> None:
                super().__init__(self.respond)
                self.summary_calls = 0

            def respond(self, request: ModelRequest) -> ModelResponse:
                last = request.messages[-1]
                if last.role is MessageRole.USER and _message_text(last).startswith(
                    "Summarize this conversation"
                ):
                    self.summary_calls += 1
                    return _text_response(request, "SUMMARY")
                return _text_response(request, "ok")

        # Two long turns: kept estimate is above 50% for both two and one turn, so keep 0.
        provider = SummaryProvider()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(
            monkeypatch, workspace, provider, mode=Mode.FULL, context_window=1000
        )
        try:
            assert (await session.send("a" * 2100)).ok is True
            assert (await session.send("b" * 2100)).ok is True
            assert await session.compact() is True
            history = session.history
        finally:
            await session.aclose()
        assert provider.summary_calls > 1
        assert len(history) == 1
        assert "SUMMARY" in _message_text(history[0])

        # Long first turn plus short second: keep only the last turn.
        provider2 = SummaryProvider()
        workspace2 = tmp_path / "repo2"
        workspace2.mkdir()
        session2, _, _ = await _open(
            monkeypatch, workspace2, provider2, mode=Mode.FULL, context_window=1000
        )
        try:
            assert (await session2.send("a" * 2100)).ok is True
            assert (await session2.send("last")).ok is True
            assert await session2.compact() is True
            history2 = session2.history
        finally:
            await session2.aclose()
        assert provider2.summary_calls == 1
        assert "Summary of earlier conversation:\nSUMMARY" in _message_text(history2[0])
        assert not any(
            message.role is MessageRole.USER and _message_text(message) == "a" * 2100
            for message in history2
        )
        assert any(
            message.role is MessageRole.USER and _message_text(message) == "last"
            for message in history2
        )

    asyncio.run(scenario())


def test_compaction_summary_truncates_tool_results_and_argument_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        summary_inputs: list[str] = []
        huge = "x" * 5000

        def responder(request: ModelRequest) -> ModelResponse:
            last = request.messages[-1]
            if last.role is MessageRole.USER and _message_text(last).startswith(
                "Summarize this conversation"
            ):
                summary_inputs.append(_message_text(last))
                return _text_response(request, "SUMMARY")
            if last.role is MessageRole.TOOL:
                return _text_response(request, "done")
            last_user = next(
                message
                for message in reversed(request.messages)
                if message.role is MessageRole.USER
            )
            if _message_text(last_user) == "first":
                return _tool_response(request, "call-huge", "shell", {"command": "echo " + huge})
            return _text_response(request, "ok")

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(monkeypatch, workspace, provider, mode=Mode.FULL)
        try:
            assert (await session.send("first")).ok is True
            assert (await session.send("second")).ok is True
            assert (await session.send("third")).ok is True
            assert await session.compact() is True
        finally:
            await session.aclose()

        assert len(summary_inputs) == 1
        rendered = summary_inputs[0]
        assert "x" * 2001 not in rendered
        assert "x" * 1500 in rendered

    asyncio.run(scenario())


def test_compaction_summary_timeout_is_300_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        timeouts: list[float] = []

        def responder(request: ModelRequest) -> ModelResponse:
            last = request.messages[-1]
            if last.role is MessageRole.USER and _message_text(last).startswith(
                "Summarize this conversation"
            ):
                timeouts.append(request.timeout_seconds)
                return _text_response(request, "SUMMARY")
            return _text_response(request, "ok")

        provider = ScriptedProvider(responder)
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(
            monkeypatch,
            workspace,
            provider,
            mode=Mode.FULL,
            context_window=1000,
            turn_timeout_seconds=1000.0,
        )
        try:
            assert (await session.send("a" * 2100)).ok is True
            assert await session.compact() is True
        finally:
            await session.aclose()
        assert len(timeouts) == 1
        assert 299.0 < timeouts[0] <= 300.0

    asyncio.run(scenario())


def test_compaction_chunks_long_transcript_and_joins_summaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        class ChunkProvider(ScriptedProvider):
            def __init__(self) -> None:
                super().__init__(self.respond)
                self.summary_calls = 0

            def respond(self, request: ModelRequest) -> ModelResponse:
                last = request.messages[-1]
                if last.role is MessageRole.USER and _message_text(last).startswith(
                    "Summarize this conversation"
                ):
                    self.summary_calls += 1
                    return _text_response(request, f"PART {self.summary_calls}")
                return _text_response(request, "ok")

        provider = ChunkProvider()
        workspace = tmp_path / "repo"
        workspace.mkdir()
        session, _, _ = await _open(
            monkeypatch, workspace, provider, mode=Mode.FULL, context_window=1000
        )
        try:
            assert (await session.send("y" * 10000)).ok is True
            assert await session.compact() is True
            history = session.history
        finally:
            await session.aclose()
        assert provider.summary_calls > 1
        summary_text = _message_text(history[0])
        assert "PART 1" in summary_text
        assert f"PART {provider.summary_calls}" in summary_text

    asyncio.run(scenario())


def test_open_failure_closes_transcript_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        fake_tools = FakeTools()

        async def loader(
            settings: Settings, workspace_path: Path, principal: Any
        ) -> SessionComponents:
            return SessionComponents(registry=fake_tools.registry)

        monkeypatch.setattr(session_module, "_load_components", loader)

        def fail_gateway(settings: Settings, model: str, session_id: UUID | None = None) -> Any:
            raise RuntimeError("gateway setup failed")

        monkeypatch.setattr(session_module, "_default_gateway", fail_gateway)
        workspace = tmp_path / "repo"
        workspace.mkdir()

        async def emit(event: AppEvent) -> None:
            return None

        with pytest.raises(RuntimeError):
            await HarnessSession.open(_settings(), workspace, emit=emit)
        files = list(sessions_directory().glob("*.jsonl"))
        assert len(files) == 1
        reopened = open_transcript(UUID(files[0].stem))
        reopened.close()

    asyncio.run(scenario())
