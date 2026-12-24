"""Interactive approvals bridged to the app event stream."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from pydantic import JsonValue

from yantra.app.events import AppEvent, ApprovalAnswer, ApprovalClosed, ApprovalNeeded, Notice
from yantra.core.messages import ToolCall
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    approval_preview_digest,
)

PreviewCallback = Callable[[str, dict[str, JsonValue]], str | None]
FindCallCallback = Callable[[str, str], ToolCall | None]
EmitCallback = Callable[[AppEvent], Awaitable[None]]

_SHELL_TOOL: Final = "shell"
_WRITE_TOOL: Final = "write"
_EDIT_TOOL: Final = "edit"
_MCP_SEPARATOR: Final = "__"


def _summary_for(tool_name: str, arguments: dict[str, JsonValue]) -> str:
    if tool_name == _SHELL_TOOL:
        return "Run a command"
    if tool_name in {_WRITE_TOOL, _EDIT_TOOL}:
        raw_path = arguments.get("path")
        path = raw_path if isinstance(raw_path, str) and raw_path else tool_name
        verb = "Write" if tool_name == _WRITE_TOOL else "Change"
        return f"{verb} {path}"
    if _MCP_SEPARATOR in tool_name:
        server, raw_tool = tool_name.split(_MCP_SEPARATOR, 1)
        tool = raw_tool or tool_name
        return f"Call {tool} on MCP server {server}"
    return f"Approve {tool_name}?"


def remember_key(tool_name: str, arguments: dict[str, JsonValue]) -> tuple[str, str] | None:
    """Return the exact session-approval key for a tool call, if it has one."""
    if tool_name == _SHELL_TOOL:
        command = arguments.get("command")
        if not isinstance(command, str):
            return None
        return ("shell", command)
    if tool_name in {"write", "edit"}:
        return ("tool", tool_name)
    if "__" in tool_name:
        return ("tool", tool_name)
    return ("tool", tool_name)


class AppApprovalProvider:
    """ApprovalProvider that emits app events and waits for a user answer."""

    def __init__(
        self,
        *,
        emit: EmitCallback,
        preview: PreviewCallback | None = None,
        find_call: FindCallCallback | None = None,
    ) -> None:
        self._emit = emit
        self._preview = preview
        self._find_call = find_call
        self._pending: dict[UUID, asyncio.Future[ApprovalAnswer]] = {}
        self._cancelled: set[UUID] = set()
        self._session_allowed: set[tuple[str, str]] = set()

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        call = self._lookup_call(request.tool_name, request.arguments_sha256)
        if call is None:
            await self._emit(
                Notice(
                    level="error",
                    text=(
                        f"Cannot find the exact arguments for {request.tool_name}; "
                        "the approval request was denied."
                    ),
                )
            )
            return self._decision(request, approved=False)
        arguments: dict[str, JsonValue] = dict(call.arguments)
        key = remember_key(request.tool_name, arguments)
        if key is not None and key in self._session_allowed:
            return self._decision(request, approved=True)

        future: asyncio.Future[ApprovalAnswer] = asyncio.get_running_loop().create_future()
        self._pending[request.request_id] = future
        try:
            diff = self._safe_preview(request.tool_name, arguments)
            summary = _summary_for(request.tool_name, arguments)
            await self._emit(
                ApprovalNeeded(
                    request_id=request.request_id,
                    tool_name=request.tool_name,
                    arguments=arguments,
                    summary=summary,
                    diff=diff,
                    expires_at=request.expires_at,
                )
            )
            timeout = max(
                0.0,
                (request.expires_at - datetime.now(UTC)).total_seconds(),
            )
            try:
                answer = await asyncio.wait_for(future, timeout=timeout)
            except TimeoutError:
                if request.request_id in self._pending:
                    self._pending.pop(request.request_id, None)
                await self._emit(ApprovalClosed(request_id=request.request_id, outcome="expired"))
                return self._decision(request, approved=False)
            except asyncio.CancelledError:
                if request.request_id in self._pending:
                    self._pending.pop(request.request_id, None)
                await self._emit(ApprovalClosed(request_id=request.request_id, outcome="cancelled"))
                raise
            self._pending.pop(request.request_id, None)
            if request.request_id in self._cancelled:
                self._cancelled.discard(request.request_id)
                await self._emit(ApprovalClosed(request_id=request.request_id, outcome="cancelled"))
                return self._decision(request, approved=False)
            if answer in ("once", "session"):
                if answer == "session" and key is not None:
                    self._session_allowed.add(key)
                await self._emit(ApprovalClosed(request_id=request.request_id, outcome="approved"))
                return self._decision(request, approved=True)
            await self._emit(ApprovalClosed(request_id=request.request_id, outcome="denied"))
            return self._decision(request, approved=False)
        except BaseException:
            self._pending.pop(request.request_id, None)
            raise

    def answer(self, request_id: UUID, answer: ApprovalAnswer) -> bool:
        """Resolve a pending approval request; return whether it was pending."""
        if answer not in ("once", "session", "deny"):
            raise ValueError("approval answer must be once, session or deny")
        future = self._pending.get(request_id)
        if future is None or future.done():
            return False
        future.set_result(answer)
        return True

    def cancel_pending(self) -> None:
        """Cancel every waiting approval, for a cancelled turn or session close."""
        for request_id, future in list(self._pending.items()):
            self._cancelled.add(request_id)
            if not future.done():
                future.set_result("deny")

    def _lookup_call(self, tool_name: str, arguments_sha256: str) -> ToolCall | None:
        if self._find_call is None:
            return None
        try:
            return self._find_call(tool_name, arguments_sha256)
        except Exception:
            return None

    def _safe_preview(self, tool_name: str, arguments: dict[str, JsonValue]) -> str | None:
        if self._preview is None:
            return None
        try:
            return self._preview(tool_name, arguments)
        except Exception:
            return None

    @staticmethod
    def _decision(request: ApprovalRequest, *, approved: bool) -> ApprovalDecision:
        preview_sha256 = (
            None if request.preview is None else approval_preview_digest(request.preview)
        )
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED,
            authorization_sha256=request.authorization_sha256,
            execution_id=request.execution_id,
            preview_sha256=preview_sha256,
        )


__all__ = ["AppApprovalProvider", "remember_key"]
