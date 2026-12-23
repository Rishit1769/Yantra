"""Live, in-process observation of one run; observers never grant authority."""

from __future__ import annotations

from typing import Protocol

from yantra.core.messages import Message, ToolCall, ToolResult


class RunObserver(Protocol):
    """Receives run progress in order. Exceptions raised here fail the run closed."""

    async def on_text_delta(self, text: str) -> None:
        """Receive visible assistant text as it arrives."""
        ...

    async def on_reasoning_delta(self, text: str) -> None:
        """Receive provider-exposed reasoning text as it arrives."""
        ...

    async def on_message(self, message: Message) -> None:
        """Receive each complete assistant or tool message once, before the run continues."""
        ...

    async def on_tool_started(self, call: ToolCall) -> None:
        """Run after authorization and approval, immediately before the tool executes."""
        ...

    async def on_tool_finished(self, call: ToolCall, result: ToolResult) -> None:
        """Receive every tool outcome, including denied calls that never started."""
        ...


__all__ = ["RunObserver"]
