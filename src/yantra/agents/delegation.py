"""Bounded logical-agent delegation tree, joining and cancellation.

Implements the task-topology portion of dream_build.md §16.2-§16.5 on top of
the verified :mod:`yantra.agents.factory`: reservations are atomic under an
``asyncio.Lock``, child usage is settled with an opaque attempt token so stale
results never overwrite terminal state, cancellation propagates to all
descendants, and no API lets a child result approve external effects.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.agents.factory import AgentBudget, AgentDefinition
from yantra.core.states import RunState, is_terminal_state, validate_transition

ID_PATTERN = r"^[a-z][a-z0-9_.-]{0,63}$"
REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}$"
MAX_OBJECTIVE_BYTES = 8 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
MAX_ERROR_CHARS = 2048
MAX_REFS = 32
MAX_TREE_DEPTH = 16
MAX_TREE_CHILDREN = 64
MAX_TREE_DESCENDANTS = 1024
MAX_TREE_CONCURRENT = 128
MAX_MESSAGE_BYTES_CAP = 1024 * 1024

TaskId = Annotated[str, Field(pattern=ID_PATTERN)]
RefStr = Annotated[str, Field(pattern=REF_PATTERN)]


class DelegationError(Exception):
    """Base error for delegation-tree operations."""


class UnknownTaskError(DelegationError):
    """Raised when a task id is not present in the tree."""


class ReservationRejectedError(DelegationError):
    """Raised when an atomic child reservation violates a tree constraint."""


class BudgetReservationError(ReservationRejectedError):
    """Raised when aggregated child allocations exceed the parent's remaining budget."""


class DelegationDepthError(ReservationRejectedError):
    """Raised when a delegation would exceed maximum depth."""


class CycleError(ReservationRejectedError):
    """Raised when a delegation repeats an ancestor definition and objective."""


class ScopeWideningError(ReservationRejectedError):
    """Raised when a child would grant authority beyond its parent definition."""


class JoinError(DelegationError):
    """Raised when a join request is invalid for the current tree state."""


class TaskStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN_OUTCOME = "unknown_outcome"


class JoinMode(StrEnum):
    FAIL_FAST = "fail_fast"
    COLLECT_PARTIAL = "collect_partial"


class JoinOutcome(StrEnum):
    COMPLETED = "completed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _check_refs(value: tuple[str, ...]) -> tuple[str, ...]:
    if len(value) > MAX_REFS:
        raise ValueError(f"collection exceeds {MAX_REFS} entries")
    return value


def _check_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("deadline must be timezone-aware")
    return value


def _check_objective(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_OBJECTIVE_BYTES:
        raise ValueError("objective exceeds 8KiB")
    return value


def _check_output(value: Any) -> Any:
    try:
        serialized = _canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("output must be JSON-serializable") from exc
    if len(serialized.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise ValueError("output exceeds 64KiB")
    return value


def _budget_components(budget: AgentBudget) -> tuple[int, int, int, int, int, int]:
    return (
        budget.max_steps,
        budget.max_model_attempts,
        budget.max_tool_attempts,
        budget.max_cost_micros,
        budget.max_parallel,
        budget.max_depth,
    )


def _budget_zero() -> AgentBudget:
    return AgentBudget(
        max_steps=0,
        max_model_attempts=0,
        max_tool_attempts=0,
        max_cost_micros=0,
        max_parallel=0,
        max_depth=0,
    )


def _budget_min(a: AgentBudget, b: AgentBudget) -> AgentBudget:
    return AgentBudget(
        max_steps=min(a.max_steps, b.max_steps),
        max_model_attempts=min(a.max_model_attempts, b.max_model_attempts),
        max_tool_attempts=min(a.max_tool_attempts, b.max_tool_attempts),
        max_cost_micros=min(a.max_cost_micros, b.max_cost_micros),
        max_parallel=min(a.max_parallel, b.max_parallel),
        max_depth=min(a.max_depth, b.max_depth),
    )


def _budget_sub(a: AgentBudget, b: AgentBudget) -> AgentBudget:
    return AgentBudget(
        max_steps=a.max_steps - b.max_steps,
        max_model_attempts=a.max_model_attempts - b.max_model_attempts,
        max_tool_attempts=a.max_tool_attempts - b.max_tool_attempts,
        max_cost_micros=a.max_cost_micros - b.max_cost_micros,
        max_parallel=a.max_parallel - b.max_parallel,
        max_depth=a.max_depth - b.max_depth,
    )


def _budget_le(a: AgentBudget, b: AgentBudget) -> bool:
    return all(x <= y for x, y in zip(_budget_components(a), _budget_components(b), strict=True))


def _total_components(budgets: Sequence[AgentBudget]) -> tuple[int, int, int, int, int, int]:
    totals = [0, 0, 0, 0, 0, 0]
    for budget in budgets:
        for index, value in enumerate(_budget_components(budget)):
            totals[index] += value
    return (totals[0], totals[1], totals[2], totals[3], totals[4], totals[5])


def _total_within(remaining: AgentBudget, totals: tuple[int, int, int, int, int, int]) -> bool:
    return all(x <= y for x, y in zip(totals, _budget_components(remaining), strict=True))


def _subtract_total(
    remaining: AgentBudget, totals: tuple[int, int, int, int, int, int]
) -> AgentBudget:
    return AgentBudget(
        max_steps=remaining.max_steps - totals[0],
        max_model_attempts=remaining.max_model_attempts - totals[1],
        max_tool_attempts=remaining.max_tool_attempts - totals[2],
        max_cost_micros=remaining.max_cost_micros - totals[3],
        max_parallel=remaining.max_parallel - totals[4],
        max_depth=remaining.max_depth - totals[5],
    )


class Delegation(BaseModel):
    """Bounded assignment of one child task from a parent task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    parent_task_id: TaskId
    child_task_id: TaskId
    definition_snapshot: AgentDefinition
    objective: str
    input_refs: tuple[RefStr, ...] = ()
    granted_scope: frozenset[str]
    allocated_budget: AgentBudget
    deadline: datetime

    @field_validator("objective")
    @classmethod
    def _objective_bound(cls, value: str) -> str:
        return _check_objective(value)

    @field_validator("input_refs")
    @classmethod
    def _refs_bound(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _check_refs(value)

    @field_validator("deadline")
    @classmethod
    def _deadline_aware(cls, value: datetime) -> datetime:
        return _check_aware(value)

    @model_validator(mode="after")
    def _consistent(self) -> Delegation:
        if self.granted_scope != self.definition_snapshot.scopes:
            raise ValueError("granted_scope must equal the definition snapshot scopes")
        if not _budget_le(self.allocated_budget, self.definition_snapshot.budget):
            raise ValueError("allocated_budget exceeds definition budget")
        return self


class TaskResult(BaseModel):
    """Typed, untrusted result of one child task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: TaskId
    status: TaskStatus
    output: Any = Field(default_factory=dict)
    evidence_refs: tuple[RefStr, ...] = ()
    artifacts: tuple[RefStr, ...] = ()
    usage: AgentBudget
    error: str | None = Field(default=None, max_length=MAX_ERROR_CHARS)
    unresolved_effects: tuple[RefStr, ...] = ()

    @field_validator("output")
    @classmethod
    def _output_bound(cls, value: Any) -> Any:
        return _check_output(value)

    @field_validator("evidence_refs", "artifacts", "unresolved_effects")
    @classmethod
    def _refs_bound(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _check_refs(value)


class TreeLimits(BaseModel):
    """Host-wide bounds for one logical-agent delegation tree."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_depth: Annotated[int, Field(ge=0, le=MAX_TREE_DEPTH)] = 4
    max_children_per_node: Annotated[int, Field(ge=1, le=MAX_TREE_CHILDREN)] = 8
    max_total_descendants: Annotated[int, Field(ge=1, le=MAX_TREE_DESCENDANTS)] = 32
    max_concurrent: Annotated[int, Field(ge=1, le=MAX_TREE_CONCURRENT)] = 8
    max_message_bytes: Annotated[int, Field(ge=1, le=MAX_MESSAGE_BYTES_CAP)] = 64 * 1024


class JoinPolicy(BaseModel):
    """Deterministic join policy over a parent's children."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    required: frozenset[TaskId] = frozenset()
    optional: frozenset[TaskId] = frozenset()
    mode: JoinMode = JoinMode.COLLECT_PARTIAL

    @field_validator("required", "optional")
    @classmethod
    def _sizes(cls, value: frozenset[str]) -> frozenset[str]:
        if len(value) > MAX_TREE_CHILDREN:
            raise ValueError("join policy exceeds child limit")
        return value

    @model_validator(mode="after")
    def _disjoint(self) -> JoinPolicy:
        if self.required & self.optional:
            raise ValueError("required and optional children must be disjoint")
        return self


@dataclass(frozen=True)
class Reservation:
    """Opaque attempt token issued for one reserved child task."""

    child_task_id: str
    attempt_token: str


@dataclass(frozen=True)
class NodeSnapshot:
    """Read-only view of one logical agent node."""

    task_id: str
    parent_task_id: str | None
    state: RunState
    depth: int
    children: tuple[str, ...]
    budget_remaining: AgentBudget
    unresolved_effects: tuple[str, ...]
    holds_execution_permit: bool


class JoinResult(BaseModel):
    """Deterministic join output for a parent task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: JoinOutcome
    results: tuple[TaskResult, ...]
    failed_required: frozenset[TaskId] = frozenset()


@dataclass
class _Node:
    task_id: str
    parent_task_id: str | None
    definition: AgentDefinition | None
    state: RunState
    depth: int
    allocated_budget: AgentBudget
    budget_remaining: AgentBudget
    objective_digest: str | None
    attempt_token: str | None = None
    children: list[str] = field(default_factory=list[str])
    result: TaskResult | None = None
    unresolved_effects: tuple[str, ...] = ()
    active_effects: list[str] = field(default_factory=list[str])
    tasks: list[asyncio.Task[Any]] = field(default_factory=list[asyncio.Task[Any]])
    callbacks: list[Callable[[], object]] = field(default_factory=list[Callable[[], object]])
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


def verify_claim(result: TaskResult) -> tuple[str, ...]:
    """Return evidence refs for the coordinator to inspect.

    Child output is untrusted evidence. This function never interprets an
    ``approved`` field or creates an approval object; there is deliberately no
    API by which a child result can approve an external effect.
    """
    if result.status is not TaskStatus.SUCCEEDED:
        return ()
    return result.evidence_refs


class DelegationTree:
    """Bounded in-process logical-agent tree with atomic reservations and joins."""

    def __init__(
        self,
        root_task_id: str,
        root_budget: AgentBudget,
        limits: TreeLimits | None = None,
    ) -> None:
        if re.fullmatch(ID_PATTERN, root_task_id) is None:
            raise ValueError("invalid root task id")
        self._root_task_id = root_task_id
        self._limits = limits if limits is not None else TreeLimits()
        self._lock = asyncio.Lock()
        self._nodes: dict[str, _Node] = {
            root_task_id: _Node(
                task_id=root_task_id,
                parent_task_id=None,
                definition=None,
                state=RunState.RUNNING,
                depth=0,
                allocated_budget=root_budget,
                budget_remaining=root_budget,
                objective_digest=None,
            )
        }

    def _node(self, task_id: str) -> _Node:
        node = self._nodes.get(task_id)
        if node is None:
            raise UnknownTaskError("unknown task")
        return node

    def snapshot(self, task_id: str) -> NodeSnapshot:
        """Return a read-only snapshot of a task node."""
        node = self._node(task_id)
        return NodeSnapshot(
            task_id=node.task_id,
            parent_task_id=node.parent_task_id,
            state=node.state,
            depth=node.depth,
            children=tuple(node.children),
            budget_remaining=node.budget_remaining,
            unresolved_effects=node.unresolved_effects,
            holds_execution_permit=(
                not is_terminal_state(node.state)
                and node.state is not RunState.WAITING_FOR_CHILDREN
            ),
        )

    def _descendant_count(self) -> int:
        return sum(1 for node in self._nodes.values() if node.parent_task_id is not None)

    def _active_descendant_count(self) -> int:
        return sum(
            1
            for node in self._nodes.values()
            if node.parent_task_id is not None and not is_terminal_state(node.state)
        )

    def _has_cycle(self, parent: _Node, definition: AgentDefinition, digest: str) -> bool:
        current: _Node | None = parent
        while current is not None:
            if (
                current.definition is not None
                and current.definition.digest == definition.digest
                and current.objective_digest == digest
            ):
                return True
            current = (
                self._nodes[current.parent_task_id] if current.parent_task_id is not None else None
            )
        return False

    async def reserve_children(
        self, parent_task_id: str, delegations: Sequence[Delegation]
    ) -> tuple[Reservation, ...]:
        """Atomically reserve all children from the parent's remaining budget."""
        if not delegations:
            return ()
        async with self._lock:
            parent = self._node(parent_task_id)
            if is_terminal_state(parent.state):
                raise ReservationRejectedError("parent task is terminal")
            if parent.state is not RunState.WAITING_FOR_CHILDREN:
                try:
                    validate_transition(parent.state, RunState.WAITING_FOR_CHILDREN)
                except Exception as exc:  # noqa: BLE001 - normalized to reservation error
                    raise ReservationRejectedError("parent cannot delegate") from exc

            if len(parent.children) + len(delegations) > self._limits.max_children_per_node:
                raise ReservationRejectedError("child breadth limit exceeded")
            if self._descendant_count() + len(delegations) > self._limits.max_total_descendants:
                raise ReservationRejectedError("descendant limit exceeded")
            if self._active_descendant_count() + len(delegations) > self._limits.max_concurrent:
                raise ReservationRejectedError("concurrency limit exceeded")

            seen: set[str] = set()
            plans: list[tuple[Delegation, str]] = []
            for delegation in delegations:
                if delegation.parent_task_id != parent_task_id:
                    raise ReservationRejectedError("delegation parent mismatch")
                child_id = delegation.child_task_id
                if child_id in self._nodes or child_id in seen:
                    raise ReservationRejectedError("duplicate child task id")
                seen.add(child_id)
                if child_id == parent_task_id:
                    raise CycleError("recursive delegation cycle")

                objective_digest = hashlib.sha256(delegation.objective.encode("utf-8")).hexdigest()
                if self._has_cycle(parent, delegation.definition_snapshot, objective_digest):
                    raise CycleError("recursive delegation cycle")

                child_depth = parent.depth + 1
                if (
                    child_depth > self._limits.max_depth
                    or child_depth > delegation.definition_snapshot.budget.max_depth
                ):
                    raise DelegationDepthError("delegation depth exceeded")

                if parent.definition is not None:
                    parent_scope = parent.definition
                    child_def = delegation.definition_snapshot
                    if (
                        not child_def.scopes <= parent_scope.scopes
                        or not child_def.tools <= parent_scope.tools
                        or not child_def.skills <= parent_scope.skills
                    ):
                        raise ScopeWideningError("child authority exceeds parent definition")

                message_bytes = len(delegation.objective.encode("utf-8")) + sum(
                    len(ref.encode("utf-8")) for ref in delegation.input_refs
                )
                if message_bytes > self._limits.max_message_bytes:
                    raise ReservationRejectedError("child message exceeds size limit")
                plans.append((delegation, objective_digest))

            totals = _total_components([plan[0].allocated_budget for plan in plans])
            if not _total_within(parent.budget_remaining, totals):
                raise BudgetReservationError("child allocation exceeds parent remaining budget")

            parent.budget_remaining = _subtract_total(parent.budget_remaining, totals)
            if parent.state is not RunState.WAITING_FOR_CHILDREN:
                parent.state = RunState.WAITING_FOR_CHILDREN

            reservations: list[Reservation] = []
            for delegation, objective_digest in plans:
                token = secrets.token_hex(16)
                child = _Node(
                    task_id=delegation.child_task_id,
                    parent_task_id=parent_task_id,
                    definition=delegation.definition_snapshot,
                    state=RunState.RUNNING,
                    depth=parent.depth + 1,
                    allocated_budget=delegation.allocated_budget,
                    budget_remaining=delegation.allocated_budget,
                    objective_digest=objective_digest,
                    attempt_token=token,
                )
                self._nodes[delegation.child_task_id] = child
                parent.children.append(delegation.child_task_id)
                reservations.append(
                    Reservation(
                        child_task_id=delegation.child_task_id,
                        attempt_token=token,
                    )
                )
            return tuple(reservations)

    async def register_task(self, task_id: str, task: asyncio.Task[Any]) -> None:
        """Register an asyncio task to be cancelled when this node is cancelled."""
        async with self._lock:
            node = self._node(task_id)
            if is_terminal_state(node.state):
                raise DelegationError("task is terminal")
            node.tasks.append(task)

    async def register_cancel_callback(self, task_id: str, callback: Callable[[], object]) -> None:
        """Register a synchronous callback invoked when this node is cancelled."""
        async with self._lock:
            node = self._node(task_id)
            if is_terminal_state(node.state):
                raise DelegationError("task is terminal")
            node.callbacks.append(callback)

    async def mark_dispatched_effects(self, task_id: str, effects: Sequence[str]) -> None:
        """Record external effects dispatched by a node for later reconciliation."""
        refs = tuple(effects)
        if len(refs) > MAX_REFS:
            raise ValueError("too many unresolved effects")
        for ref in refs:
            if re.fullmatch(REF_PATTERN, ref) is None:
                raise ValueError("invalid effect reference")
        async with self._lock:
            node = self._node(task_id)
            if is_terminal_state(node.state):
                raise DelegationError("task is terminal")
            for ref in refs:
                if ref not in node.active_effects:
                    node.active_effects.append(ref)

    async def settle(self, child_task_id: str, result: TaskResult, *, attempt_token: str) -> bool:
        """Settle a child with its reservation token; stale settlements return False."""
        if result.task_id != child_task_id:
            raise ValueError("result task_id does not match child")
        async with self._lock:
            node = self._node(child_task_id)
            if node.attempt_token != attempt_token:
                return False
            if is_terminal_state(node.state):
                return False
            if node.state is RunState.WAITING_FOR_CHILDREN:
                return False
            target = {
                TaskStatus.SUCCEEDED: RunState.COMPLETED,
                TaskStatus.FAILED: RunState.FAILED,
                TaskStatus.CANCELLED: RunState.CANCELLED,
                TaskStatus.UNKNOWN_OUTCOME: RunState.OUTCOME_UNKNOWN,
            }[result.status]
            try:
                if node.state is RunState.READY:
                    validate_transition(node.state, RunState.RUNNING)
                    node.state = RunState.RUNNING
                validate_transition(node.state, target)
            except Exception:  # noqa: BLE001 - settlement of a non-settlable state is stale
                return False
            node.state = target
            node.result = result
            spent = _budget_min(result.usage, node.budget_remaining)
            returned = _budget_sub(node.budget_remaining, spent)
            node.budget_remaining = spent
            if node.parent_task_id is not None:
                parent = self._nodes[node.parent_task_id]
                parent.budget_remaining = AgentBudget(
                    max_steps=parent.budget_remaining.max_steps + returned.max_steps,
                    max_model_attempts=(
                        parent.budget_remaining.max_model_attempts + returned.max_model_attempts
                    ),
                    max_tool_attempts=(
                        parent.budget_remaining.max_tool_attempts + returned.max_tool_attempts
                    ),
                    max_cost_micros=(
                        parent.budget_remaining.max_cost_micros + returned.max_cost_micros
                    ),
                    max_parallel=parent.budget_remaining.max_parallel + returned.max_parallel,
                    max_depth=parent.budget_remaining.max_depth + returned.max_depth,
                )
            node.done_event.set()
            if result.unresolved_effects:
                node.unresolved_effects = result.unresolved_effects
            return True

    async def cancel(self, task_id: str, *, cleanup_timeout: float = 1.0) -> tuple[str, ...]:
        """Cancel a node and all descendants, awaiting bounded cleanup."""
        async with self._lock:
            self._node(task_id)
            ordered: list[_Node] = []
            queue = [task_id]
            while queue:
                current = queue.pop(0)
                node = self._nodes[current]
                ordered.append(node)
                queue.extend(node.children)

            affected: list[str] = []
            callbacks: list[Callable[[], object]] = []
            tasks: list[asyncio.Task[Any]] = []
            for node in ordered:
                if is_terminal_state(node.state):
                    continue
                target = RunState.OUTCOME_UNKNOWN if node.active_effects else RunState.CANCELLED
                try:
                    validate_transition(node.state, target)
                except Exception:  # noqa: BLE001 - fall back to valid terminal stop target
                    target = RunState.CANCELLED
                node.state = target
                if node.active_effects:
                    node.unresolved_effects = tuple(node.active_effects)
                node.done_event.set()
                affected.append(node.task_id)
                callbacks.extend(node.callbacks)
                tasks.extend(node.tasks)

        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001 - cancellation best effort
                pass
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=cleanup_timeout)
        return tuple(affected)

    @staticmethod
    def _is_failure(result: TaskResult) -> bool:
        return result.status is not TaskStatus.SUCCEEDED

    def _result_for(self, node: _Node) -> TaskResult:
        if node.result is not None:
            return node.result
        status = TaskStatus.UNKNOWN_OUTCOME if node.unresolved_effects else TaskStatus.CANCELLED
        return TaskResult(
            task_id=node.task_id,
            status=status,
            output={},
            usage=_budget_zero(),
            unresolved_effects=node.unresolved_effects,
        )

    async def join(self, parent_task_id: str, policy: JoinPolicy) -> JoinResult:
        """Join a parent's children in reservation order under a join policy."""
        async with self._lock:
            parent = self._node(parent_task_id)
            if parent.state is not RunState.WAITING_FOR_CHILDREN and not is_terminal_state(
                parent.state
            ):
                raise JoinError("parent is not waiting for children")
            child_ids = list(parent.children)
            selected = policy.required | policy.optional
            if not selected <= set(child_ids):
                raise JoinError("join policy references unknown child")
            parent_terminal = is_terminal_state(parent.state)

        if not parent_terminal and policy.mode is JoinMode.FAIL_FAST:
            cancel_remaining = False
            for child_id in child_ids:
                node = self._nodes[child_id]
                if child_id in policy.required and node.done_event.is_set():
                    bad = (
                        self._is_failure(node.result)
                        if node.result is not None
                        else is_terminal_state(node.state)
                    )
                    if bad:
                        cancel_remaining = True
                        break
            pending: dict[asyncio.Task[bool], str] = {}
            if not cancel_remaining:
                for child_id in child_ids:
                    node = self._nodes[child_id]
                    if not node.done_event.is_set():
                        pending[asyncio.create_task(node.done_event.wait())] = child_id
            while pending and not cancel_remaining:
                done, _ = await asyncio.wait(pending.keys(), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    child_id = pending.pop(task)
                    node = self._nodes[child_id]
                    if child_id not in policy.required:
                        continue
                    if node.result is not None:
                        bad = self._is_failure(node.result)
                    else:
                        bad = is_terminal_state(node.state)
                    if bad:
                        cancel_remaining = True
                        break
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            if cancel_remaining:
                remaining = [
                    child_id
                    for child_id in child_ids
                    if not is_terminal_state(self._nodes[child_id].state)
                ]
                for child_id in remaining:
                    await self.cancel(child_id)
        elif not parent_terminal:
            waits = [
                asyncio.create_task(self._nodes[child_id].done_event.wait())
                for child_id in child_ids
                if not self._nodes[child_id].done_event.is_set()
            ]
            if waits:
                await asyncio.gather(*waits)

        async with self._lock:
            parent = self._node(parent_task_id)
            if parent.state is RunState.WAITING_FOR_CHILDREN:
                validate_transition(parent.state, RunState.READY)
                parent.state = RunState.READY
            results = tuple(self._result_for(self._nodes[cid]) for cid in child_ids)
            failed_required = frozenset(
                cid
                for cid, result in zip(child_ids, results, strict=True)
                if cid in policy.required and self._is_failure(result)
            )
            if parent.state in (RunState.CANCELLED, RunState.OUTCOME_UNKNOWN):
                outcome = JoinOutcome.CANCELLED
            elif failed_required:
                outcome = JoinOutcome.PARTIAL
            else:
                outcome = JoinOutcome.COMPLETED
            return JoinResult(
                outcome=outcome,
                results=results,
                failed_required=failed_required,
            )
