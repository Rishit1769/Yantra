"""Headless multi-turn harness session driving the in-process engine."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import platform
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, cast
from uuid import UUID, uuid4

from pydantic import JsonValue

from yantra.app.approvals import AppApprovalProvider
from yantra.app.events import (
    AppEvent,
    ApprovalAnswer,
    Notice,
    ReasoningDelta,
    TextDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from yantra.app.settings import Mode, Settings
from yantra.app.transcript import (
    OUTCOME_UNKNOWN_TEXT,
    TranscriptWriter,
    create_transcript,
    load_transcript,
    open_transcript,
)
from yantra.core.errors import ConfigurationError
from yantra.core.identity import Principal
from yantra.core.messages import (
    Message,
    MessageRole,
    TextContent,
    ToolCall,
    ToolResult,
    text_message,
)
from yantra.providers.identifiers import ModelIdentifier
from yantra.runtime.engine import CancellationToken
from yantra.runtime.models import AgentRunConfig, AgentRunResult, AgentTerminationReason
from yantra.runtime.observer import RunObserver
from yantra.tools.execution import canonical_json_digest
from yantra.tools.policy import PolicyContext
from yantra.tools.registry import ToolRegistry

EmitCallback = Callable[[AppEvent], Awaitable[None]]
PreviewCallback = Callable[[str, dict[str, JsonValue]], str | None]

_READ_SCOPE: Final = "filesystem.read"
_WRITE_SCOPE: Final = "filesystem.write"
_EXEC_SCOPE: Final = "workspace.execute"
_MCP_SCOPE: Final = "mcp.call"
_MAX_PROJECT_INSTRUCTIONS_BYTES: Final = 32 * 1024
_APPROVAL_TTL_SECONDS: Final = 600.0
_COMPACTION_FRACTION: Final = 0.75
_KEEP_FRACTION: Final = 0.5
_CHARS_PER_TOKEN: Final = 4
_SUMMARY_CHUNK_FRACTION: Final = 0.6
_SUMMARY_VALUE_LIMIT: Final = 2000
_SUMMARY_TIMEOUT_SECONDS: Final = 300.0
_TURN_CLOSE_TIMEOUT_SECONDS: Final = 10.0


@dataclass
class SessionComponents:
    """Working directory tools, optional MCP manager cleanup and preview hook."""

    registry: ToolRegistry
    preview: PreviewCallback | None = None
    close: Callable[[], Awaitable[None]] | None = None
    mcp_statuses: tuple[object, ...] = ()


async def _load_components(
    settings: Settings, workspace: Path, principal: Principal
) -> SessionComponents:
    """Lazily import and construct the real coding tools and MCP manager."""
    from yantra.tools.base import ToolDefinition
    from yantra.tools.workspace import WorkspaceRoot

    root = WorkspaceRoot.open(workspace, owner_id=principal.owner_id)
    coding_module: Any = importlib.import_module("yantra.tools.coding_tools")
    sandbox_module: Any = importlib.import_module("yantra.tools.local_sandbox")
    sandbox: Any = sandbox_module.LocalSandbox(
        workspace,
        enabled=settings.sandbox.enabled,
        network=settings.sandbox.network,
    )
    raw_definitions: Any = coding_module.build_coding_tools(
        root, sandbox=sandbox, shell_timeout_seconds=120.0
    )
    definitions = cast(tuple[ToolDefinition, ...], raw_definitions)
    registry = ToolRegistry()
    for definition in definitions:
        registry.register(definition)
    preview_change: Any = coding_module.preview_change

    def safe_preview(tool_name: str, arguments: dict[str, JsonValue]) -> str | None:
        try:
            return cast(str | None, preview_change(root, tool_name, arguments))
        except Exception:
            return None

    close: Callable[[], Awaitable[None]] | None = None
    statuses: tuple[object, ...] = ()
    if settings.mcp:
        mcp_module: Any = importlib.import_module("yantra.app.mcp")
        parse_server: Any = mcp_module.parse_server_settings
        manager_class: Any = mcp_module.McpManager
        servers: dict[str, Any] = {
            name: parse_server(name, config) for name, config in settings.mcp.items()
        }
        manager: Any = manager_class(servers, owner_id=principal.owner_id, cwd=workspace)
        await manager.start()
        mcp_tools: Any = manager.tools()
        for definition in cast(tuple[Any, ...], mcp_tools):
            registry.register(definition)
        raw_statuses: Any = manager.statuses()
        statuses = tuple(cast(tuple[object, ...], raw_statuses))

        async def close_manager() -> None:
            await manager.aclose()

        close = close_manager
    return SessionComponents(
        registry=registry,
        preview=safe_preview,
        close=close,
        mcp_statuses=statuses,
    )


def _default_gateway(settings: Settings, model: str, session_id: UUID | None = None) -> Any:
    from yantra.app.providers import build_registry
    from yantra.core.contracts import ModelCapability
    from yantra.providers.gateway import ModelGateway
    from yantra.providers.retries import RetryPolicy
    from yantra.routing.policy import ModelRoutingPolicy

    return ModelGateway(
        build_registry(settings),
        default_model=model,
        session_id=str(session_id) if session_id is not None else None,
        routing_policy=ModelRoutingPolicy(max_attempts_per_provider=4).approve(),
        retry_policy=RetryPolicy(max_attempts=4, retry_accepted=True),
        assume_unknown_capabilities=frozenset(
            {ModelCapability.TOOL_CALLING, ModelCapability.STREAMING}
        ),
    )


def _create_engine(
    gateway: Any,
    registry: ToolRegistry,
    approvals: AppApprovalProvider,
    principal: Principal,
) -> Any:
    from yantra.runtime.engine import AgentExecutionEngine

    return AgentExecutionEngine(
        gateway,
        registry,
        approval_provider=approvals,
        approval_ttl_seconds=_APPROVAL_TTL_SECONDS,
        principal=principal,
    )


def _message_text(message: Message) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def _policy_context(mode: Mode) -> PolicyContext:
    all_scopes = frozenset({_READ_SCOPE, _WRITE_SCOPE, _EXEC_SCOPE, _MCP_SCOPE})
    if mode is Mode.ASK:
        return PolicyContext(
            granted_scopes=all_scopes,
            approval_required_scopes=frozenset({_WRITE_SCOPE, _EXEC_SCOPE, _MCP_SCOPE}),
        )
    if mode is Mode.AUTO_EDIT:
        return PolicyContext(
            granted_scopes=all_scopes,
            approval_required_scopes=frozenset({_EXEC_SCOPE, _MCP_SCOPE}),
        )
    if mode is Mode.PLAN:
        return PolicyContext(
            granted_scopes=frozenset({_READ_SCOPE}),
            denied_scopes=frozenset({_WRITE_SCOPE, _EXEC_SCOPE, _MCP_SCOPE}),
        )
    return PolicyContext(granted_scopes=all_scopes)


def _safe_error(exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    text = message if isinstance(message, str) and message else str(exc)
    if not text:
        text = type(exc).__name__
    return text[:500]


def _bounded_json(value: JsonValue) -> str:
    return json.dumps(value, sort_keys=True)[:_SUMMARY_VALUE_LIMIT]


def _render_for_summary(message: Message) -> str:
    parts: list[str] = [message.role.value]
    text = _message_text(message)
    if text:
        parts.append(text)
    for call in message.tool_calls:
        rendered_arguments = ", ".join(
            f"{name}={_bounded_json(value)}" for name, value in sorted(call.arguments.items())
        )
        parts.append(f"tool call {call.name}({rendered_arguments})")
    if message.tool_result is not None:
        result = message.tool_result
        rendered = _bounded_json(result.result)
        parts.append(f"tool result {result.name}: {rendered}")
    return " | ".join(parts)


def _estimated_tokens(messages: Sequence[Message]) -> int:
    characters = sum(len(_render_for_summary(message)) for message in messages)
    return max(1, characters // 4)


class _SessionObserver:
    """RunObserver that records transcript messages before/after tool execution."""

    def __init__(self, session: HarnessSession) -> None:
        self._session = session

    async def on_text_delta(self, text: str) -> None:
        await self._session.emit_event(TextDelta(text))

    async def on_reasoning_delta(self, text: str) -> None:
        await self._session.emit_event(ReasoningDelta(text))

    async def on_message(self, message: Message) -> None:
        self._session.record_message(message)

    async def on_tool_started(self, call: ToolCall) -> None:
        self._session.record_tool_started(call)
        await self._session.emit_event(
            ToolStarted(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
            )
        )

    async def on_tool_finished(self, call: ToolCall, result: ToolResult) -> None:
        seconds = self._session.record_tool_finished(call, result)
        await self._session.emit_event(
            ToolFinished(
                call_id=call.call_id,
                name=call.name,
                arguments=call.arguments,
                result=result.result,
                is_error=result.is_error,
                seconds=seconds,
            )
        )


class HarnessSession:
    """One interactive session: settings, tools, approvals, history and transcript."""

    def __init__(
        self,
        *,
        settings: Settings,
        workspace: Path,
        emit: EmitCallback,
        session_id: UUID,
        model: str,
        gateway: Any,
        engine: Any,
        writer: TranscriptWriter,
        components: SessionComponents,
        principal: Principal,
        history: Sequence[Message],
    ) -> None:
        self._settings = settings
        self._workspace = workspace
        self._emit_callback = emit
        self._id = session_id
        self._model = model
        self._mode = settings.mode
        self._gateway = gateway
        self._engine = engine
        self._writer = writer
        self._components = components
        self._principal = principal
        self._latest_tool_calls: tuple[ToolCall, ...] = ()
        self._turn_task: asyncio.Task[Any] | None = None
        self._approvals = AppApprovalProvider(
            emit=emit,
            preview=components.preview,
            find_call=self._find_call,
        )
        self._history: list[Message] = list(history)
        self._busy = False
        self._closed = False
        self._context_used = 0
        self._cancellation: CancellationToken | None = None
        self._recorded_tool_results: set[str] = set()
        self._tool_starts: dict[str, float] = {}

    @classmethod
    async def open(
        cls,
        settings: Settings,
        workspace: str | Path,
        *,
        emit: EmitCallback,
        resume: UUID | None = None,
        gateway: Any = None,
    ) -> HarnessSession:
        """Open a new session or resume an existing transcript."""
        workspace_path = Path(workspace).expanduser().resolve()
        if not workspace_path.is_dir():
            raise ConfigurationError("workspace path must be an existing directory")
        principal = Principal.local_instance()
        components = await _load_components(settings, workspace_path, principal)
        writer: TranscriptWriter | None = None
        try:
            session_id: UUID
            history: list[Message] = []
            context_used = 0
            model: str | None
            if resume is None:
                model = settings.model
                if model is None and gateway is not None:
                    default_model = getattr(gateway, "default_model", None)
                    if isinstance(default_model, str) and default_model:
                        model = default_model
                if model is None:
                    raise ConfigurationError(
                        "no model configured; set model in config.toml or pass --model"
                    )
                writer = create_transcript(workspace_path, model)
                session_id = writer.id
            else:
                session_id = resume
                writer = open_transcript(session_id)
                state = load_transcript(session_id)
                stored_workspace = Path(state.workspace).expanduser()
                try:
                    stored_resolved = stored_workspace.resolve()
                except OSError:
                    stored_resolved = stored_workspace
                if stored_resolved != workspace_path:
                    raise ConfigurationError("session belongs to a different workspace")
                history = list(state.history)
                context_used = state.last_input_tokens or 0
                model = settings.model or (state.model or None)
                for synthetic in state.pending_synthetic:
                    writer.write_message(synthetic)
            if model is None:
                raise ConfigurationError(
                    "no model configured; set model in config.toml or pass --model"
                )
            gateway_obj = (
                gateway if gateway is not None else _default_gateway(settings, model, session_id)
            )
            session_ref: list[HarnessSession] = []

            def find_call(tool_name: str, arguments_sha256: str) -> ToolCall | None:
                if not session_ref:
                    return None
                return session_ref[0]._find_call(tool_name, arguments_sha256)

            approvals = AppApprovalProvider(
                emit=emit,
                preview=components.preview,
                find_call=find_call,
            )
            engine = _create_engine(gateway_obj, components.registry, approvals, principal)
        except BaseException:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            if components.close is not None:
                try:
                    await components.close()
                except Exception:
                    pass
            raise
        assert writer is not None
        session = cls(
            settings=settings,
            workspace=workspace_path,
            emit=emit,
            session_id=session_id,
            model=model,
            gateway=gateway_obj,
            engine=engine,
            writer=writer,
            components=components,
            principal=principal,
            history=history,
        )
        session._approvals = approvals
        session_ref.append(session)
        session._context_used = context_used
        for status in components.mcp_statuses:
            name = getattr(status, "name", "?")
            state = getattr(status, "state", "")
            detail = getattr(status, "detail", "")
            if state == "failed":
                await emit(Notice(level="warning", text=f"MCP server {name} failed: {detail}"))
        return session

    @property
    def id(self) -> UUID:
        return self._id

    @property
    def model(self) -> str:
        return self._model

    @property
    def mode(self) -> Mode:
        return self._mode

    @property
    def busy(self) -> bool:
        return self._busy

    @property
    def history(self) -> tuple[Message, ...]:
        return tuple(self._history)

    @property
    def context_used(self) -> int:
        return self._context_used

    def set_mode(self, mode: Mode | str) -> None:
        """Set the mode used by subsequent turns."""
        self._mode = mode if isinstance(mode, Mode) else Mode(mode)

    def set_model(self, ref: str) -> None:
        """Set the provider/model reference used by subsequent turns."""
        parsed = ModelIdentifier.parse(ref)
        self._model = parsed.reference

    def answer(self, request_id: UUID | str, answer: ApprovalAnswer) -> bool:
        """Answer a pending approval request."""
        identifier = request_id if isinstance(request_id, UUID) else UUID(str(request_id))
        return self._approvals.answer(identifier, answer)

    def cancel(self) -> None:
        """Cancel the running turn, if any."""
        if not self._busy:
            return
        if self._cancellation is not None:
            self._cancellation.cancel()
        self._approvals.cancel_pending()

    async def send(self, text: str) -> TurnFinished:
        """Run one complete turn, returning its final outcome."""
        if self._closed:
            raise ConfigurationError("session is closed")
        if self._busy:
            raise RuntimeError("a turn is already running")
        self._busy = True
        self._turn_task = asyncio.current_task()
        token = CancellationToken()
        self._cancellation = token
        self._recorded_tool_results = set()
        self._tool_starts = {}
        try:
            await self._maybe_compact()
            self._writer.write_user(text)
            self._history.append(text_message(MessageRole.USER, text))
            config = AgentRunConfig(
                model=self._model,
                messages=(self._system_message(), *self._history),
                max_steps=self._settings.max_steps,
                max_tool_calls=self._settings.max_tool_calls,
                timeout_seconds=self._settings.turn_timeout_seconds,
                token_budget=self._settings.token_budget,
                cost_budget_usd=self._settings.cost_budget_usd,
                tool_names=self._offered_tool_names(),
                permission_context=_policy_context(self._mode),
                allow_legacy_unscoped_tools=False,
                run_id=uuid4(),
                session_id=self._id,
            )
            observer = _SessionObserver(self)
            result, observed = await self._run_engine(config, observer, token)
            if not observed:
                await self._absorb_unobserved_result(result, observer)
            await self._repair_history()
            self._update_usage(result)
            finish = self._turn_finished_from_result(result)
            self._writer.write_turn_finished(
                ok=finish.ok,
                reason=finish.reason,
                output=finish.output,
                input_tokens=finish.input_tokens,
                output_tokens=finish.output_tokens,
                cost_usd=finish.cost_usd,
                error=finish.error,
            )
            await self._emit(finish)
            return finish
        except asyncio.CancelledError:
            finish = TurnFinished(
                ok=False,
                reason="cancelled",
                output="",
                input_tokens=None,
                output_tokens=None,
                cost_usd=None,
                error="cancelled",
            )
            try:
                await self._repair_history()
            except Exception:
                pass
            try:
                self._writer.write_turn_finished(
                    ok=False,
                    reason="cancelled",
                    output="",
                    input_tokens=None,
                    output_tokens=None,
                    cost_usd=None,
                    error="cancelled",
                )
            except Exception:
                pass
            raise
        except Exception as exc:
            error = _safe_error(exc)
            finish = TurnFinished(
                ok=False,
                reason="error",
                output="",
                input_tokens=None,
                output_tokens=None,
                cost_usd=None,
                error=error,
            )
            try:
                self._writer.write_turn_finished(
                    ok=False,
                    reason="error",
                    output="",
                    input_tokens=None,
                    output_tokens=None,
                    cost_usd=None,
                    error=error,
                )
            except Exception:
                pass
            try:
                await self._repair_history()
            except Exception:
                pass
            try:
                await self._emit(Notice(level="error", text=error))
                await self._emit(finish)
            except Exception:
                pass
            return finish
        finally:
            self._busy = False
            self._turn_task = None
            self._cancellation = None
            self._approvals.cancel_pending()

    async def compact(self) -> bool:
        """Compact older history into a summary; return whether it changed history."""
        if self._closed:
            raise ConfigurationError("session is closed")
        if self._busy:
            raise RuntimeError("a turn is already running")
        self._busy = True
        try:
            return await self._compact(force=True)
        finally:
            self._busy = False

    async def aclose(self) -> None:
        """Cancel work, release the transcript lock and close tool resources."""
        if self._closed:
            return
        self._closed = True
        task = self._turn_task
        if self._busy:
            self.cancel()
        self._approvals.cancel_pending()
        if task is not None and not task.done() and task is not asyncio.current_task():
            await asyncio.wait({task}, timeout=_TURN_CLOSE_TIMEOUT_SECONDS)
        self._writer.close()
        if self._components.close is not None:
            await self._components.close()

    async def _emit(self, event: AppEvent) -> None:
        await self._emit_callback(event)

    async def emit_event(self, event: AppEvent) -> None:
        """Emit one app event to the front end."""
        await self._emit_callback(event)

    def record_message(self, message: Message) -> None:
        """Append one engine message to history and the transcript once."""
        if message.role is MessageRole.ASSISTANT:
            self._latest_tool_calls = message.tool_calls
        if (
            message.role is MessageRole.TOOL
            and message.tool_result is not None
            and message.tool_result.call_id in self._recorded_tool_results
        ):
            return
        self._history.append(message)
        self._writer.write_message(message)
        if message.role is MessageRole.TOOL and message.tool_result is not None:
            self._recorded_tool_results.add(message.tool_result.call_id)

    def _find_call(self, tool_name: str, arguments_sha256: str) -> ToolCall | None:
        for call in self._latest_tool_calls:
            if call.name != tool_name:
                continue
            try:
                if canonical_json_digest(call.arguments) == arguments_sha256:
                    return call
            except (TypeError, ValueError):
                continue
        return None

    def record_tool_started(self, call: ToolCall) -> None:
        """Persist tool_started before the tool executes."""
        self._tool_starts[call.call_id] = time.monotonic()
        self._writer.write_tool_started(call)

    def record_tool_finished(self, call: ToolCall, result: ToolResult) -> float:
        """Persist the tool result once and return elapsed seconds."""
        started = self._tool_starts.pop(call.call_id, None)
        seconds = 0.0 if started is None else max(0.0, time.monotonic() - started)
        if result.call_id not in self._recorded_tool_results:
            message = Message(role=MessageRole.TOOL, content=(), tool_result=result)
            self._history.append(message)
            self._writer.write_message(message)
            self._recorded_tool_results.add(result.call_id)
        return seconds

    async def _run_engine(
        self,
        config: AgentRunConfig,
        observer: RunObserver,
        cancellation: CancellationToken,
    ) -> tuple[AgentRunResult, bool]:
        parameters = inspect.signature(self._engine.run).parameters
        kwargs: dict[str, Any] = {}
        if "cancellation" in parameters:
            kwargs["cancellation"] = cancellation
        observed = "observer" in parameters
        if observed:
            kwargs["observer"] = observer
        result = await self._engine.run(config, **kwargs)
        return cast(AgentRunResult, result), observed

    async def _absorb_unobserved_result(
        self, result: AgentRunResult, observer: _SessionObserver
    ) -> None:
        messages: list[Message] = [step.response_message for step in result.steps]
        if result.final_message is not None:
            final = result.final_message
            if all(item.message_id != final.message_id for item in messages):
                messages.append(final)
        results = {item.call_id: item for item in result.tool_results}
        for message in messages:
            await observer.on_message(message)
            text = _message_text(message)
            if text:
                await self._emit(TextDelta(text))
            for call in message.tool_calls:
                tool_result = results.get(call.call_id)
                if tool_result is None:
                    tool_result = ToolResult(
                        call_id=call.call_id,
                        name=call.name,
                        result={
                            "error_code": "tool_result_missing",
                            "message": "The tool returned no recorded result.",
                        },
                        is_error=True,
                    )
                await observer.on_tool_started(call)
                await observer.on_tool_finished(call, tool_result)

    async def _repair_history(self) -> None:
        """Give every unanswered tool call a synthetic error result."""
        result_ids = {
            message.tool_result.call_id
            for message in self._history
            if message.role is MessageRole.TOOL and message.tool_result is not None
        }
        missing: list[ToolCall] = []
        for message in self._history:
            if message.role is not MessageRole.ASSISTANT:
                continue
            for call in message.tool_calls:
                if call.call_id not in result_ids:
                    missing.append(call)
                    result_ids.add(call.call_id)
        for call in missing:
            started = call.call_id in self._tool_starts
            text = (
                OUTCOME_UNKNOWN_TEXT
                if started
                else "This tool did not run because the turn stopped."
            )
            code = "tool_outcome_unknown" if started else "tool_not_run"
            result = ToolResult(
                call_id=call.call_id,
                name=call.name,
                result={"error_code": code, "message": text},
                is_error=True,
            )
            self.record_tool_finished(call, result)
            await self._emit(
                ToolFinished(
                    call_id=call.call_id,
                    name=call.name,
                    arguments=call.arguments,
                    result=result.result,
                    is_error=True,
                    seconds=0.0,
                )
            )

    def _update_usage(self, result: AgentRunResult) -> None:
        if result.steps:
            usage = result.steps[-1].usage
            if usage is not None:
                self._context_used = usage.input_tokens
        elif result.usage is not None:
            self._context_used = result.usage.input_tokens

    @staticmethod
    def _turn_finished_from_result(result: AgentRunResult) -> TurnFinished:
        ok = (
            result.error_code is None
            and result.termination_reason is AgentTerminationReason.FINAL_RESPONSE
        )
        error = None if ok else (result.error_message or result.error_code)
        usage = result.usage
        return TurnFinished(
            ok=ok,
            reason=result.termination_reason.value,
            output=result.output or "",
            input_tokens=None if usage is None else usage.input_tokens,
            output_tokens=None if usage is None else usage.output_tokens,
            cost_usd=result.total_cost_usd,
            error=error,
        )

    def _offered_tool_names(self) -> tuple[str, ...]:
        definitions = self._components.registry.list()
        if self._mode is Mode.PLAN:
            denied = frozenset({_WRITE_SCOPE, _EXEC_SCOPE, _MCP_SCOPE})
            return tuple(
                definition.name
                for definition in definitions
                if not (definition.permission_scopes & denied)
            )
        return tuple(definition.name for definition in definitions)

    def _system_message(self) -> Message:
        lines = [
            "You are Yantra, a coding agent working inside a user's workspace.",
            f"Workspace: {self._workspace}",
            f"Date: {datetime.now().astimezone().date().isoformat()}",
            f"OS: {platform.system()} {platform.release()}",
            f"Mode: {self._mode.value}",
            "",
            "How to work:",
            "- Use read, glob and grep to inspect files before changing them.",
            "- Use write and edit for small, exact file changes; respect existing style.",
            "- Use shell to run commands and tests inside the workspace sandbox.",
            "- MCP tools are named <server>__<tool>.",
            "- Verify your work when useful and be honest about failures: report errors",
            "  and what you did not verify; never claim success you did not observe.",
        ]
        if self._mode is Mode.PLAN:
            lines.append(
                "- Plan mode is active: only read, glob and grep are available; "
                "write, shell and MCP tools are disabled."
            )
        elif self._mode is Mode.ASK:
            lines.append("- File edits, shell commands and MCP calls require user approval.")
        elif self._mode is Mode.AUTO_EDIT:
            lines.append("- File edits are automatic; shell commands and MCP calls need approval.")
        else:
            lines.append("- Full mode: approved tools run without interactive approval.")
        prompt = "\n".join(lines)
        project = self._project_instructions()
        if project is not None:
            name, text = project
            prompt += (
                f"\n\nProject instructions from {name} "
                "(repository-provided project guidance):\n"
                "----- BEGIN PROJECT INSTRUCTIONS -----\n"
                f"{text}\n"
                "----- END PROJECT INSTRUCTIONS -----"
            )
        return Message(role=MessageRole.SYSTEM, content=(TextContent(text=prompt),))

    def _project_instructions(self) -> tuple[str, str] | None:
        for name in ("AGENTS.md", "YANTRA.md"):
            path = self._workspace / name
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()[:_MAX_PROJECT_INSTRUCTIONS_BYTES]
            except OSError:
                continue
            text = data.decode("utf-8", errors="replace")
            return name, text
        return None

    async def _maybe_compact(self) -> bool:
        threshold = _COMPACTION_FRACTION * self._settings.context_window
        if self._context_used <= threshold:
            return False
        return await self._compact(force=False)

    def _safe_cut(self, cut: int) -> int:
        while cut > 0:
            prefix = self._history[:cut]
            call_ids = {
                call.call_id
                for message in prefix
                if message.role is MessageRole.ASSISTANT
                for call in message.tool_calls
            }
            result_ids = {
                message.tool_result.call_id
                for message in prefix
                if message.role is MessageRole.TOOL and message.tool_result is not None
            }
            split = call_ids - result_ids
            if not split:
                break
            first = min(
                index
                for index, message in enumerate(prefix)
                if message.role is MessageRole.ASSISTANT
                and any(call.call_id in split for call in message.tool_calls)
            )
            cut = first
        return cut

    def _kept_cut(self) -> int:
        user_indices = [
            index for index, message in enumerate(self._history) if message.role is MessageRole.USER
        ]
        if not user_indices:
            return 0
        threshold = _KEEP_FRACTION * self._settings.context_window
        for keep in (2, 1):
            if len(user_indices) < keep:
                continue
            cut = self._safe_cut(user_indices[-keep])
            if _estimated_tokens(self._history[cut:]) < threshold:
                return cut
        return self._safe_cut(len(self._history))

    async def _compact(self, *, force: bool) -> bool:
        del force
        cut = self._kept_cut()
        if cut <= 0:
            return False
        prefix = self._history[:cut]
        kept = self._history[cut:]
        rendered = "\n\n".join(_render_for_summary(message) for message in prefix)
        chunk_threshold = int(
            self._settings.context_window * _CHARS_PER_TOKEN * _SUMMARY_CHUNK_FRACTION
        )
        if len(rendered) > chunk_threshold:
            chunks = [
                rendered[index : index + chunk_threshold]
                for index in range(0, len(rendered), max(1, chunk_threshold))
            ]
        else:
            chunks = [rendered]
        summary_messages_base = (
            Message(
                role=MessageRole.SYSTEM,
                content=(
                    TextContent(
                        text=(
                            "You summarize coding-agent conversations. Preserve goals, "
                            "decisions, file paths, commands, errors and open tasks. "
                            "Be concise but complete."
                        )
                    ),
                ),
            ),
        )
        try:
            summaries: list[str] = []
            for chunk in chunks:
                summary_messages = (
                    *summary_messages_base,
                    text_message(
                        MessageRole.USER,
                        "Summarize this conversation so work can continue:\n\n" + chunk,
                    ),
                )
                response = await self._gateway.generate(
                    model=self._model,
                    messages=summary_messages,
                    tools=(),
                    timeout_seconds=min(
                        _SUMMARY_TIMEOUT_SECONDS, self._settings.turn_timeout_seconds
                    ),
                )
                raw = getattr(response, "response", response)
                message = getattr(raw, "message", None)
                if not isinstance(message, Message):
                    raise ValueError("model did not return a text message")
                chunk_summary = _message_text(message).strip()
                if not chunk_summary:
                    raise ValueError("model returned an empty summary")
                summaries.append(chunk_summary)
            summary = "\n\n".join(summaries)
        except Exception as exc:
            await self._emit(
                Notice(
                    level="warning",
                    text=(
                        "Could not compact conversation: "
                        f"{_safe_error(exc)}. Continuing without compaction."
                    ),
                )
            )
            return False
        summary_message = text_message(
            MessageRole.USER, f"Summary of earlier conversation:\n{summary}"
        )
        new_history = [summary_message, *kept]
        estimated = _estimated_tokens(new_history)
        self._history = new_history
        self._context_used = estimated
        self._writer.write_compaction(summary, kept, estimated)
        return True


__all__ = ["HarnessSession", "SessionComponents"]
