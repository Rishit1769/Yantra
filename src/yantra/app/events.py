"""Events a harness session sends to its front end (terminal UI or headless CLI)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import JsonValue


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolStarted:
    call_id: str
    name: str
    arguments: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class ToolFinished:
    call_id: str
    name: str
    arguments: dict[str, JsonValue]
    result: JsonValue
    is_error: bool
    seconds: float


@dataclass(frozen=True, slots=True)
class ApprovalNeeded:
    request_id: UUID
    tool_name: str
    arguments: dict[str, JsonValue]
    summary: str
    diff: str | None
    expires_at: datetime


type ApprovalOutcome = Literal["approved", "denied", "expired", "cancelled"]


@dataclass(frozen=True, slots=True)
class ApprovalClosed:
    request_id: UUID
    outcome: ApprovalOutcome


@dataclass(frozen=True, slots=True)
class Notice:
    level: Literal["info", "warning", "error"]
    text: str


@dataclass(frozen=True, slots=True)
class TurnFinished:
    ok: bool
    reason: str
    output: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None
    error: str | None


type AppEvent = (
    TextDelta
    | ReasoningDelta
    | ToolStarted
    | ToolFinished
    | ApprovalNeeded
    | ApprovalClosed
    | Notice
    | TurnFinished
)

type ApprovalAnswer = Literal["once", "session", "deny"]
