"""Run state enum and pure state-transition validation.

The v1 contract mirrors dream_build.md 4.2-4.3: admission produces READY or
RESOURCE_BLOCKED, waits return through READY (or WAITING_FOR_RETRY), and
terminal settlement is stop-specific. The legacy QUEUED and SUSPENDED values
stay in the enum, and every transition that was valid before this contract is
still valid, so previously serialized records keep parsing and replaying.

This module is a pure contract. ``transition_state`` validates a version the
caller already read; it does not compare-and-set. A mutable writer must load the
record, check the expected version and persist the new one under its own lock or
transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import InvalidStateTransitionError, StorageConflictError


class RunState(StrEnum):
    CREATED = "created"
    QUEUED = "queued"  # legacy pre-v1 scheduler state; retained for compatibility
    READY = "ready"
    RESOURCE_BLOCKED = "resource_blocked"
    RUNNING = "running"
    WAITING_FOR_MODEL = "waiting_for_model"
    WAITING_FOR_TOOL = "waiting_for_tool"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    WAITING_FOR_CHILDREN = "waiting_for_children"
    WAITING_FOR_RETRY = "waiting_for_retry"
    SUSPENDED = "suspended"  # legacy approval suspension; retained for compatibility
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    OUTCOME_UNKNOWN = "outcome_unknown"


TERMINAL_STATES: Final[frozenset[RunState]] = frozenset(
    {
        RunState.COMPLETED,
        RunState.FAILED,
        RunState.CANCELLED,
        RunState.BUDGET_EXHAUSTED,
        RunState.DEADLINE_EXCEEDED,
        RunState.OUTCOME_UNKNOWN,
    }
)

# Every nonterminal state may stop as CANCELLED or DEADLINE_EXCEEDED when no
# external effect is unresolved; with an unresolved effect the later settlement
# boundary records OUTCOME_UNKNOWN instead. Effect tracking itself is not part
# of this contract.
_NONTERMINAL_STOP_TARGETS: Final[frozenset[RunState]] = frozenset(
    {RunState.CANCELLED, RunState.DEADLINE_EXCEEDED, RunState.OUTCOME_UNKNOWN}
)

_ALLOWED_TRANSITIONS: Final[dict[RunState, frozenset[RunState]]] = {
    RunState.CREATED: frozenset({RunState.READY, RunState.RESOURCE_BLOCKED, RunState.FAILED})
    | frozenset({RunState.QUEUED})  # legacy admission path
    | _NONTERMINAL_STOP_TARGETS,
    RunState.QUEUED: frozenset({RunState.RUNNING, RunState.FAILED}) | _NONTERMINAL_STOP_TARGETS,
    RunState.READY: frozenset({RunState.RUNNING, RunState.RESOURCE_BLOCKED})
    | _NONTERMINAL_STOP_TARGETS,
    RunState.RESOURCE_BLOCKED: frozenset({RunState.READY, RunState.FAILED})
    | _NONTERMINAL_STOP_TARGETS,
    RunState.RUNNING: frozenset(
        {
            RunState.WAITING_FOR_MODEL,
            RunState.WAITING_FOR_TOOL,
            RunState.WAITING_FOR_APPROVAL,
            RunState.WAITING_FOR_CHILDREN,
            RunState.WAITING_FOR_RETRY,
            RunState.READY,
            RunState.SUSPENDED,  # legacy approval suspension
            RunState.COMPLETED,
            RunState.FAILED,
            RunState.BUDGET_EXHAUSTED,
        }
    )
    | _NONTERMINAL_STOP_TARGETS,
    RunState.WAITING_FOR_MODEL: frozenset(
        {RunState.READY, RunState.WAITING_FOR_RETRY, RunState.FAILED, RunState.RUNNING}
    )
    | _NONTERMINAL_STOP_TARGETS,
    RunState.WAITING_FOR_TOOL: frozenset(
        {RunState.READY, RunState.WAITING_FOR_RETRY, RunState.FAILED, RunState.RUNNING}
    )
    | _NONTERMINAL_STOP_TARGETS,
    RunState.WAITING_FOR_APPROVAL: frozenset({RunState.READY, RunState.FAILED, RunState.QUEUED})
    | _NONTERMINAL_STOP_TARGETS,
    RunState.WAITING_FOR_CHILDREN: frozenset({RunState.READY}) | _NONTERMINAL_STOP_TARGETS,
    RunState.WAITING_FOR_RETRY: frozenset({RunState.READY, RunState.FAILED})
    | _NONTERMINAL_STOP_TARGETS,
    RunState.SUSPENDED: frozenset({RunState.QUEUED, RunState.FAILED}) | _NONTERMINAL_STOP_TARGETS,
    RunState.COMPLETED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.CANCELLED: frozenset(),
    RunState.BUDGET_EXHAUSTED: frozenset(),
    RunState.DEADLINE_EXCEEDED: frozenset(),
    RunState.OUTCOME_UNKNOWN: frozenset(),
}


def is_terminal_state(state: RunState) -> bool:
    """Return whether the state is terminal; terminal states never reopen."""
    return state in TERMINAL_STATES


def validate_transition(current: RunState, target: RunState) -> None:
    """Raise if `current -> target` is not a documented state transition."""
    if target not in _ALLOWED_TRANSITIONS[current]:
        raise InvalidStateTransitionError(
            f"transition from {current.value} to {target.value} is invalid"
        )


class RunStateRecord(BaseModel):
    """Immutable run-state snapshot; transitions return a new snapshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: UUID
    session_id: UUID
    agent_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
    state: RunState = RunState.CREATED
    version: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("updated_at")
    @classmethod
    def timestamp_is_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("updated_at must be timezone-aware")
        return value


def transition_state(
    record: RunStateRecord,
    target: RunState,
    *,
    expected_version: int | None = None,
) -> RunStateRecord:
    """Return a new state snapshot after validating and incrementing its version.

    When ``expected_version`` is supplied it must equal ``record.version``;
    otherwise the snapshot is stale and ``StorageConflictError`` is raised. This
    helper stays pure: the mutating writer must perform the actual
    compare-and-set under its own lock or transaction.
    """
    if expected_version is not None and expected_version != record.version:
        raise StorageConflictError(
            f"run state version conflict: expected {expected_version}, current {record.version}"
        )
    validate_transition(record.state, target)
    return RunStateRecord(
        run_id=record.run_id,
        session_id=record.session_id,
        agent_id=record.agent_id,
        state=target,
        version=record.version + 1,
    )
