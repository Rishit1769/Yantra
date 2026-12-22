"""Bounded DAG workflow executor (§15.2, §15.5).

This module composes verified :class:`WorkflowDefinition` graphs with
host-supplied async ports (task runner, per-action authority and mail
classifier). It performs no I/O, storage, agent, tool or provider call itself
and never executes model-generated code. All work starts only after:

1. ``validate_workflow`` re-validates the definition;
2. every task target is classified through the trusted classifier and any
   prohibited mail delivery kind denies the entire workflow before any work;
3. each task start is approved by ``WorkflowTaskAuthority.authorize`` and its
   step allocation is atomically reserved from the workflow step budget.

Concurrency is bounded by ``budget.max_parallel`` through an ``asyncio``
semaphore; steps are reserved from a shared counter; per-task execution is
bounded by ``asyncio.timeout(task.timeout_seconds)``. Results are ordered
deterministically by topological order regardless of completion order.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from yantra.core.errors import YantraError
from yantra.tools.draft_policy import MailOperationKind
from yantra.workflows.definition import (
    FieldRef,
    JoinPolicy,
    LiteralInput,
    TaskTarget,
    WorkflowDefinition,
    WorkflowResolver,
    WorkflowTask,
    topological_order,
    validate_workflow,
)
from yantra.workflows.predicates import evaluate_predicate

CANCEL_WAIT_SECONDS = 1.0

# Prohibited *delivery* operations deny a whole workflow before any work starts.
PROHIBITED_DELIVERY_KINDS: frozenset[MailOperationKind] = frozenset(
    {
        MailOperationKind.DELIVER,
        MailOperationKind.SCHEDULED_DELIVERY,
        MailOperationKind.AUTOMATED_REPLY,
        MailOperationKind.AUTOMATED_FORWARD,
        MailOperationKind.BULK_DELIVERY,
        MailOperationKind.SMTP_SUBMIT,
        MailOperationKind.ALTERNATE_DELIVERY,
    }
)

_ERROR_CLASS_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class WorkflowDeniedError(YantraError):
    """A workflow was denied before any task work started."""

    code = "workflow_denied"


class NodeState(StrEnum):
    """Terminal state of one workflow node."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    BLOCKED_BUDGET = "blocked_budget"
    DENIED = "denied"


class WorkflowStatus(StrEnum):
    """Aggregate workflow status."""

    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DENIED = "denied"


_FAILURE_STATES: frozenset[NodeState] = frozenset(
    {
        NodeState.FAILED,
        NodeState.TIMED_OUT,
        NodeState.BLOCKED_BUDGET,
        NodeState.DENIED,
    }
)


class TaskRunRequest(BaseModel):
    """Immutable request passed to authority and runner for one task start."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: str
    workflow_version: int
    run_id: str
    task_id: str
    child_task_id: str
    target: TaskTarget
    inputs: Mapping[str, JsonValue] = Field(default_factory=dict)
    input_metadata: Mapping[str, JsonValue] = Field(default_factory=dict)
    allocated_steps: int = Field(ge=1)
    deadline: datetime

    @field_validator("deadline")
    @classmethod
    def deadline_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("deadline must be timezone-aware")
        return value

    @field_validator("inputs", "input_metadata")
    @classmethod
    def mappings_are_read_only(cls, value: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
        return cast(Mapping[str, JsonValue], MappingProxyType(dict(value)))


class TaskOutcome(BaseModel):
    """Typed result of one runner invocation; failures never raise raw."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    succeeded: bool = True
    output: JsonValue = None
    error_class: str | None = Field(default=None, max_length=128)
    steps_used: int | None = Field(default=None, ge=0)

    @property
    def is_success(self) -> bool:
        return self.succeeded and self.error_class is None


class NodeResult(BaseModel):
    """Immutable result for one completed, skipped or cancelled task."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str
    state: NodeState
    output: JsonValue = None
    error_class: str | None = None
    child_task_ids: tuple[str, ...] = ()
    steps_used: int = Field(default=0, ge=0)


class BudgetSummary(BaseModel):
    """Final step accounting for one workflow run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reserved: int = Field(default=0, ge=0)
    used: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def used_within_reserved(self) -> BudgetSummary:
        if self.used > self.reserved:
            raise ValueError("used steps cannot exceed reserved steps")
        return self


class WorkflowResult(BaseModel):
    """Typed aggregate result with deterministic topological node ordering."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: str
    version: int
    run_id: str
    status: WorkflowStatus
    nodes: tuple[NodeResult, ...]
    budget: BudgetSummary


class WorkflowTaskRunner(Protocol):
    """Host-supplied task execution port."""

    async def run(self, request: TaskRunRequest) -> TaskOutcome: ...


class WorkflowTaskAuthority(Protocol):
    """Host-supplied per-action authorization port, checked before every start."""

    async def authorize(self, request: TaskRunRequest) -> bool: ...


class TaskClassifier(Protocol):
    """Trusted classification of a task target for prohibited mail delivery."""

    async def mail_operation(self, target: TaskTarget) -> MailOperationKind | None: ...


class _BudgetCounter:
    """Single event-loop synchronous step reservation counter."""

    def __init__(self, max_steps: int) -> None:
        self.max_steps = max_steps
        self.reserved = 0
        self.used = 0

    def reserve(self, steps: int) -> bool:
        if steps < 1 or self.reserved + steps > self.max_steps:
            return False
        self.reserved += steps
        self.used += steps
        return True

    def adjust_used(self, allocated: int, reported: int) -> None:
        effective = min(max(reported, 0), allocated)
        self.used -= allocated - effective
        if self.used < 0:
            self.used = 0


@dataclass(slots=True)
class _AttemptResult:
    state: NodeState
    output: JsonValue = None
    error_class: str | None = None


@dataclass
class _Progress:
    child_task_ids: list[str] = field(default_factory=lambda: list[str]())
    steps_used: int = 0


def _safe_error_class(value: object) -> str:
    if value is None:
        return "task_failed"
    if isinstance(value, type):
        candidate = value.__name__
    elif isinstance(value, str):
        candidate = value
    else:
        candidate = type(value).__name__
    if _ERROR_CLASS_PATTERN.fullmatch(candidate) is None:
        return "TaskError"
    return candidate


async def _maybe_await(value: object) -> object:
    if inspect.isawaitable(value):
        awaitable = cast(Awaitable[object], value)
        return await awaitable
    return value


def _resolve_field_ref(ref: FieldRef, outputs: Mapping[str, JsonValue]) -> JsonValue:
    if ref.task_id not in outputs:
        return None
    current: Any = outputs[ref.task_id]
    for segment in ref.path:
        if isinstance(current, Mapping):
            mapping: Mapping[object, object] = cast(Mapping[object, object], current)
            if segment not in mapping:
                return None
            current = mapping[segment]
        else:
            return None
    return cast(JsonValue, current)


def _resolve_inputs(
    task: WorkflowTask,
    states: Mapping[str, NodeState],
    outputs: Mapping[str, JsonValue],
) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
    resolved: dict[str, JsonValue] = {}
    metadata: dict[str, JsonValue] = {}
    for dep_id in task.depends_on:
        state = states.get(dep_id)
        if state is not None and state is not NodeState.SUCCEEDED:
            metadata[dep_id] = {"status": state.value}
    for key, binding in task.inputs.items():
        if isinstance(binding, LiteralInput):
            resolved[key] = binding.value
        else:
            if states.get(binding.task_id) is NodeState.SUCCEEDED:
                resolved[key] = _resolve_field_ref(binding, outputs)
    return resolved, metadata


def _aggregate_status(nodes: tuple[NodeResult, ...]) -> WorkflowStatus:
    states = [node.state for node in nodes]
    if any(state is NodeState.DENIED for state in states):
        return WorkflowStatus.DENIED
    failed = any(state in _FAILURE_STATES for state in states)
    succeeded = any(state is NodeState.SUCCEEDED for state in states)
    if failed:
        return WorkflowStatus.PARTIAL if succeeded else WorkflowStatus.FAILED
    if any(state is NodeState.CANCELLED for state in states):
        return WorkflowStatus.PARTIAL if succeeded else WorkflowStatus.CANCELLED
    return WorkflowStatus.SUCCEEDED


async def execute_workflow(
    definition: WorkflowDefinition,
    *,
    runner: WorkflowTaskRunner,
    authority: WorkflowTaskAuthority,
    classifier: TaskClassifier,
    run_id: str | None = None,
    resolver: WorkflowResolver | None = None,
) -> WorkflowResult:
    """Execute a verified workflow DAG within concurrency, step and time bounds."""
    validate_workflow(definition, resolver)

    tasks = {task.id: task for task in definition.tasks}
    order = topological_order(definition)
    rank = {task_id: index for index, task_id in enumerate(order)}

    # Admission before any work: prohibited delivery targets deny the run.
    for task_id in order:
        task = tasks[task_id]
        try:
            classified = await _maybe_await(classifier.mail_operation(task.target))
        except Exception as exc:
            raise WorkflowDeniedError("workflow classification failed") from exc
        if isinstance(classified, MailOperationKind) and classified in PROHIBITED_DELIVERY_KINDS:
            raise WorkflowDeniedError("workflow requests a prohibited delivery operation")

    effective_run_id = run_id if run_id is not None else str(uuid4())
    budget = _BudgetCounter(definition.budget.max_steps)
    semaphore = asyncio.Semaphore(definition.budget.max_parallel)
    pending: set[str] = set(order)
    running: dict[str, asyncio.Task[_AttemptResult]] = {}
    terminal: dict[str, _AttemptResult] = {}
    progress: dict[str, _Progress] = {task_id: _Progress() for task_id in order}
    resolved_inputs: dict[str, tuple[dict[str, JsonValue], dict[str, JsonValue]]] = {}
    children: dict[str, list[str]] = {task_id: [] for task_id in order}

    for task_id in order:
        task = tasks[task_id]
        children[task_id] = [other.id for other in definition.tasks if task_id in other.depends_on]

    def current_outputs() -> dict[str, JsonValue]:
        return {
            task_id: result.output
            for task_id, result in terminal.items()
            if result.state is NodeState.SUCCEEDED
        }

    def current_states() -> dict[str, NodeState]:
        return {task_id: result.state for task_id, result in terminal.items()}

    fail_fast = False

    async def attempt(task_id: str) -> _AttemptResult:
        task = tasks[task_id]
        prog = progress[task_id]
        iterations = task.repeat.max_iterations if task.repeat is not None else 1
        last_output: JsonValue = None
        completed_any = False
        for _iteration in range(iterations):
            if task.condition is not None and not evaluate_predicate(
                task.condition, current_outputs()
            ):
                if not completed_any:
                    return _AttemptResult(NodeState.SKIPPED)
                break
            async with semaphore:
                if fail_fast:
                    return _AttemptResult(NodeState.CANCELLED)
                child_task_id = str(uuid4())
                inputs, metadata = resolved_inputs[task_id]
                request = TaskRunRequest(
                    workflow_id=definition.workflow_id,
                    workflow_version=definition.version,
                    run_id=effective_run_id,
                    task_id=task_id,
                    child_task_id=child_task_id,
                    target=task.target,
                    inputs=inputs,
                    input_metadata=metadata,
                    allocated_steps=task.budget_steps,
                    deadline=datetime.now(UTC) + timedelta(seconds=task.timeout_seconds),
                )
                try:
                    approved = await authority.authorize(request)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return _AttemptResult(NodeState.DENIED, error_class="authority_error")
                if approved is not True:
                    return _AttemptResult(NodeState.DENIED, error_class="denied")
                allocated = task.budget_steps
                if not budget.reserve(allocated):
                    return _AttemptResult(NodeState.BLOCKED_BUDGET, error_class="budget_exhausted")
                prog.child_task_ids.append(child_task_id)
                prog.steps_used += allocated
                try:
                    async with asyncio.timeout(task.timeout_seconds):
                        raw_outcome: object = cast(object, await runner.run(request))
                except TimeoutError:
                    return _AttemptResult(NodeState.TIMED_OUT, error_class="timed_out")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    return _AttemptResult(NodeState.FAILED, error_class=_safe_error_class(exc))
                if not isinstance(raw_outcome, TaskOutcome):
                    return _AttemptResult(NodeState.FAILED, error_class="invalid_outcome")
                outcome = raw_outcome
                if outcome.steps_used is not None:
                    effective = min(max(outcome.steps_used, 0), allocated)
                    budget.adjust_used(allocated, effective)
                    prog.steps_used += effective - allocated
                if not outcome.is_success:
                    return _AttemptResult(
                        NodeState.FAILED,
                        error_class=_safe_error_class(outcome.error_class),
                    )
                last_output = outcome.output
                completed_any = True
        return _AttemptResult(NodeState.SUCCEEDED, output=last_output)

    def mark_terminal(task_id: str, result: _AttemptResult) -> None:
        if task_id in pending:
            pending.discard(task_id)
        terminal[task_id] = result

    async def cancel_running() -> None:
        to_cancel = list(running.values())
        for running_task in to_cancel:
            running_task.cancel()
        if to_cancel:
            await asyncio.wait(to_cancel, timeout=CANCEL_WAIT_SECONDS)
        for task_id, running_task in list(running.items()):
            if task_id in terminal:
                continue
            if not running_task.done():
                running_task.cancel()
            terminal[task_id] = _AttemptResult(NodeState.CANCELLED, error_class="cancelled")
        running.clear()

    def handle_failure(failed_id: str) -> None:
        nonlocal fail_fast
        failed_task = tasks[failed_id]
        dependents = children[failed_id]
        if not dependents:
            if failed_task.join_policy is JoinPolicy.FAIL_FAST:
                fail_fast = True
            return
        for dependent_id in dependents:
            if dependent_id in terminal or dependent_id not in pending:
                continue
            dependent = tasks[dependent_id]
            if failed_task.join_policy is not JoinPolicy.FAIL_FAST:
                effective_policy = failed_task.join_policy
            else:
                effective_policy = dependent.join_policy
            if effective_policy is JoinPolicy.FAIL_FAST:
                fail_fast = True
            elif effective_policy is JoinPolicy.SKIP_DEPENDENTS:
                mark_terminal(
                    dependent_id,
                    _AttemptResult(NodeState.SKIPPED, error_class="dependency_skipped"),
                )

    def resolve_ready(task_id: str) -> _AttemptResult | None:
        task = tasks[task_id]
        states = current_states()
        dep_states = [states[dep_id] for dep_id in task.depends_on]
        failed_dep = any(state in _FAILURE_STATES for state in dep_states)
        non_success_dep = any(state is not NodeState.SUCCEEDED for state in dep_states)
        if not non_success_dep:
            pass
        elif failed_dep:
            allowed_partial = True
            for dep_id in task.depends_on:
                if states[dep_id] in _FAILURE_STATES:
                    failed_task = tasks[dep_id]
                    if (
                        failed_task.join_policy is not JoinPolicy.CONTINUE_PARTIAL
                        and task.join_policy is not JoinPolicy.CONTINUE_PARTIAL
                    ):
                        allowed_partial = False
                        break
            if not allowed_partial:
                return _AttemptResult(NodeState.SKIPPED, error_class="dependency_failed")
        else:
            if task.join_policy is not JoinPolicy.CONTINUE_PARTIAL:
                return _AttemptResult(NodeState.SKIPPED, error_class="dependency_skipped")
        if task.condition is not None and not evaluate_predicate(task.condition, current_outputs()):
            return _AttemptResult(NodeState.SKIPPED, error_class="condition_false")
        outputs = current_outputs()
        resolved_inputs[task_id] = _resolve_inputs(task, states, outputs)
        return None

    try:
        while pending or running:
            if fail_fast:
                await cancel_running()
                for task_id in list(pending):
                    mark_terminal(
                        task_id,
                        _AttemptResult(NodeState.CANCELLED, error_class="cancelled"),
                    )
                break

            # Resolve all currently ready tasks in deterministic topological order.
            while True:
                acted = False
                for task_id in order:
                    if fail_fast:
                        break
                    if task_id not in pending:
                        continue
                    task = tasks[task_id]
                    if any(dep_id not in terminal for dep_id in task.depends_on):
                        continue
                    resolved = resolve_ready(task_id)
                    if resolved is not None:
                        mark_terminal(task_id, resolved)
                        acted = True
                        if resolved.state in _FAILURE_STATES:
                            handle_failure(task_id)
                        continue
                    pending.discard(task_id)
                    running[task_id] = asyncio.create_task(attempt(task_id))
                    acted = True
                if not acted or fail_fast:
                    break
            if fail_fast:
                continue

            if not running:
                if pending:
                    # Defensive: unreachable for a validated DAG.
                    for task_id in list(pending):
                        mark_terminal(
                            task_id,
                            _AttemptResult(NodeState.FAILED, error_class="scheduler_error"),
                        )
                break

            done, _ = await asyncio.wait(
                list(running.values()), return_when=asyncio.FIRST_COMPLETED
            )
            # Process completions deterministically by topological rank.
            done_ids = sorted(
                (task_id for task_id, running_task in running.items() if running_task in done),
                key=lambda task_id: rank[task_id],
            )
            for task_id in done_ids:
                running_task = running.pop(task_id)
                try:
                    attempt_result = running_task.result()
                except asyncio.CancelledError:
                    attempt_result = _AttemptResult(NodeState.CANCELLED, error_class="cancelled")
                except Exception as exc:
                    attempt_result = _AttemptResult(
                        NodeState.FAILED, error_class=_safe_error_class(exc)
                    )
                mark_terminal(task_id, attempt_result)
            for task_id in done_ids:
                if terminal[task_id].state in _FAILURE_STATES:
                    handle_failure(task_id)
                    if fail_fast:
                        break
    except asyncio.CancelledError:
        for running_task in list(running.values()):
            running_task.cancel()
        if running:
            await asyncio.wait(list(running.values()), timeout=CANCEL_WAIT_SECONDS)
        running.clear()
        raise

    nodes = tuple(
        NodeResult(
            task_id=task_id,
            state=terminal[task_id].state,
            output=terminal[task_id].output,
            error_class=terminal[task_id].error_class,
            child_task_ids=tuple(progress[task_id].child_task_ids),
            steps_used=max(progress[task_id].steps_used, 0),
        )
        for task_id in order
    )
    return WorkflowResult(
        workflow_id=definition.workflow_id,
        version=definition.version,
        run_id=effective_run_id,
        status=_aggregate_status(nodes),
        nodes=nodes,
        budget=BudgetSummary(reserved=budget.reserved, used=budget.used),
    )
