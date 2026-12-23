"""Headless one-turn harness runner used by ``yantra run``."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import fields
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Final, TextIO, cast
from uuid import UUID

from pydantic import JsonValue

from yantra.app.events import (
    AppEvent,
    ApprovalClosed,
    ApprovalNeeded,
    Notice,
    ReasoningDelta,
    TextDelta,
    ToolFinished,
    ToolStarted,
    TurnFinished,
)
from yantra.app.session import HarnessSession
from yantra.app.settings import Settings
from yantra.core.errors import ConfigurationError

_EVENT_TYPES: Final[dict[type[AppEvent], str]] = {
    TextDelta: "text_delta",
    ReasoningDelta: "reasoning_delta",
    ToolStarted: "tool_started",
    ToolFinished: "tool_finished",
    ApprovalNeeded: "approval_needed",
    ApprovalClosed: "approval_closed",
    Notice: "notice",
    TurnFinished: "turn_finished",
}


def _json_value(value: object) -> JsonValue:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        mapping = cast(dict[object, object], value)
        return {str(key): _json_value(item) for key, item in mapping.items()}
    if isinstance(value, (list, tuple)):
        items = cast(tuple[object, ...] | list[object], value)
        return [_json_value(item) for item in items]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _printable(arguments: dict[str, JsonValue]) -> str:
    """Render exact arguments on one line; control characters are shown escaped."""
    return json.dumps(arguments, ensure_ascii=True, sort_keys=True)


def _shared_destination(out: TextIO, err: TextIO) -> bool:
    """Whether stdout and stderr land on the same terminal or file."""
    if out is err:
        return True
    try:
        if out.isatty() and err.isatty():
            return True
    except (AttributeError, OSError, ValueError):
        pass
    try:
        out_stat = os.fstat(out.fileno())
        err_stat = os.fstat(err.fileno())
    except (AttributeError, OSError, ValueError):
        return False
    return (out_stat.st_dev, out_stat.st_ino) == (err_stat.st_dev, err_stat.st_ino)


def event_payload(event: AppEvent) -> dict[str, JsonValue]:
    """Return a JSON-safe object for one app event."""
    payload: dict[str, JsonValue] = {"type": _EVENT_TYPES.get(type(event), type(event).__name__)}
    for field in fields(event):
        payload[field.name] = _json_value(getattr(event, field.name))
    return payload


async def run_headless(
    settings: Settings,
    workspace: Path,
    objective: str,
    *,
    resume: UUID | None = None,
    json_output: bool = False,
    yes: bool = False,
    output_stream: TextIO | None = None,
    error_stream: TextIO | None = None,
) -> int:
    """Run one turn in process and return the process exit status."""
    out = output_stream if output_stream is not None else sys.stdout
    err = error_stream if error_stream is not None else sys.stderr
    shares_output = _shared_destination(out, err)
    holder: dict[str, HarnessSession] = {}
    saw_text = False
    text_ends_with_newline = True
    reported_error: str | None = None

    def write_out(text: str) -> None:
        out.write(text)
        out.flush()

    def write_err(text: str) -> None:
        nonlocal text_ends_with_newline
        if not json_output and shares_output and saw_text and not text_ends_with_newline:
            write_out("\n")
            text_ends_with_newline = True
        err.write(text)
        err.flush()

    async def emit(event: AppEvent) -> None:
        nonlocal saw_text, text_ends_with_newline, reported_error
        if json_output:
            write_out(json.dumps(event_payload(event), ensure_ascii=False) + "\n")
        if isinstance(event, ApprovalNeeded):
            session = holder.get("session")
            request = f"{event.tool_name}: {event.summary}: {_printable(event.arguments)}"
            if yes:
                answered = session is not None and session.answer(event.request_id, "once")
                if answered:
                    write_err(f"approved (--yes): {request}\n")
                else:
                    write_err(f"could not approve (--yes): {request}\n")
            else:
                answered = session is not None and session.answer(event.request_id, "deny")
                suffix = "" if answered else " (request was no longer pending)"
                write_err(
                    f"denied approval: {request}{suffix}. "
                    "Headless runs cannot ask for approval; pass --yes to approve.\n"
                )
            return
        if json_output:
            return
        if isinstance(event, TextDelta):
            if event.text:
                write_out(event.text)
                saw_text = True
                text_ends_with_newline = event.text.endswith("\n")
        elif isinstance(event, ToolStarted):
            write_err(f"tool started: {event.name} {_printable(event.arguments)}\n")
        elif isinstance(event, ToolFinished):
            status = "error" if event.is_error else "ok"
            write_err(f"tool finished: {event.name} ({status}, {event.seconds:.2f}s)\n")
        elif isinstance(event, Notice):
            if event.level == "error":
                reported_error = event.text
            write_err(f"{event.level}: {event.text}\n")
        elif isinstance(event, TurnFinished):
            if not saw_text and event.output:
                write_out(event.output)
                saw_text = True
                text_ends_with_newline = event.output.endswith("\n")
            if not event.ok:
                if event.error:
                    if event.error != reported_error:
                        write_err(f"Error: {event.error}\n")
                        reported_error = event.error
                else:
                    write_err(f"Error: turn failed ({event.reason})\n")

    try:
        session = await HarnessSession.open(settings, workspace, emit=emit, resume=resume)
    except (ConfigurationError, OSError) as exc:
        write_err(f"Error: {exc}\n")
        return 2
    holder["session"] = session
    try:
        finish = await session.send(objective)
    except asyncio.CancelledError:
        session.cancel()
        raise
    finally:
        await session.aclose()
    if not json_output and saw_text and not text_ends_with_newline:
        write_out("\n")
    return 0 if finish.ok else 1


__all__ = ["event_payload", "run_headless"]
