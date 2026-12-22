"""Typed, versioned, immutable workflow definition model (§15.1-§15.2).

A workflow is a bounded DAG of typed tasks with explicit dependencies, inputs,
conditions, timeout and step allocations. This module implements definition
parsing and validation only; scheduling and execution are not implemented
here. Every structural invariant that can be checked from the definition is
enforced before any work starts:

* unique task ids matching the bounded identifier pattern;
* dependencies that exist, with no cycles (repetition is expressed only via
  :class:`BoundedRepeat`, never as a graph cycle);
* bounded task count, fan-out, nesting depth and repeated iterations;
* the sum of task step allocations within the workflow step budget;
* conditions and input bindings that reference only transitive dependencies'
  outputs;
* optional nested workflow validation through a trusted resolver, rejecting
  nested cycles and excessive depth.

All semantic failures raise one typed :class:`WorkflowValidationError` with a
fixed message that never echoes caller-provided strings.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Callable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, Literal, NoReturn, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
    field_validator,
    model_validator,
)

from yantra.core.errors import YantraError
from yantra.workflows.predicates import (
    FieldRef,
    PredicateNode,
    predicate_field_refs,
    validate_predicate_bounds,
)

MAX_WORKFLOW_TASKS = 256
MAX_FAN_OUT = 32
MAX_DEPTH = 8
MAX_REPEAT_ITERATIONS = 16
MAX_TASK_TIMEOUT_SECONDS = 86_400.0

_WORKFLOW_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_TASK_ID_PATTERN = r"^[a-z][a-z0-9_-]{0,63}$"
_AGENT_REF_PATTERN = r"^[a-z][a-z0-9_-]{0,63}@[1-9][0-9]{0,5}$"
_TOOL_NAME_PATTERN = r"^[A-Za-z_][A-Za-z0-9_.:-]{0,127}$"
_INPUT_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")


class WorkflowValidationError(YantraError):
    """A workflow definition violated a structural or policy invariant."""

    code = "workflow_validation_error"

    def __init__(self, message: str = "invalid workflow definition") -> None:
        super().__init__(message)


class JoinPolicy(StrEnum):
    """Explicit failure policy for a join node."""

    FAIL_FAST = "fail_fast"
    SKIP_DEPENDENTS = "skip_dependents"
    CONTINUE_PARTIAL = "continue_partial"


class WorkflowBudget(BaseModel):
    """Finite workflow-wide limits reserved before execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: int = Field(default=20, ge=1)
    max_parallel: int = Field(default=2, ge=1)
    max_depth: int = Field(default=2, ge=1, le=MAX_DEPTH)


class BoundedRepeat(BaseModel):
    """Explicitly capped repetition for a single task (never a graph cycle)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_iterations: int = Field(ge=1, le=MAX_REPEAT_ITERATIONS)


class AgentTarget(BaseModel):
    """Invoke a pinned agent version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["agent"] = "agent"
    agent: str = Field(pattern=_AGENT_REF_PATTERN)


class ToolTarget(BaseModel):
    """Invoke a pinned trusted tool version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["tool"] = "tool"
    tool_name: str = Field(pattern=_TOOL_NAME_PATTERN)
    version: int = Field(ge=1)


class WorkflowTarget(BaseModel):
    """Invoke a pinned nested workflow."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["workflow"] = "workflow"
    workflow_id: str = Field(pattern=_WORKFLOW_ID_PATTERN)
    version: int = Field(ge=1)


type TaskTarget = Annotated[
    AgentTarget | ToolTarget | WorkflowTarget,
    Field(discriminator="kind"),
]


class LiteralInput(BaseModel):
    """Explicit literal JSON input value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["literal"] = "literal"
    value: JsonValue


type InputValue = FieldRef | LiteralInput


def _normalize_input_value(value: object) -> object:
    if isinstance(value, (FieldRef, LiteralInput)):
        return value
    if isinstance(value, Mapping):
        mapping: Mapping[object, object] = cast(Mapping[object, object], value)
        keys = set(mapping.keys())
        if keys == {"task_id", "path"}:
            return dict(mapping)
        if keys == {"kind", "value"} and mapping.get("kind") == "literal":
            return dict(mapping)
        return {"kind": "literal", "value": dict(mapping)}
    return {"kind": "literal", "value": value}


class WorkflowTask(BaseModel):
    """One typed node in the workflow DAG."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=_TASK_ID_PATTERN)
    depends_on: tuple[str, ...] = ()
    condition: PredicateNode | None = None
    target: TaskTarget
    inputs: Mapping[str, InputValue] = Field(default_factory=dict)
    timeout_seconds: float = Field(
        default=300.0, gt=0, le=MAX_TASK_TIMEOUT_SECONDS, allow_inf_nan=False
    )
    budget_steps: int = Field(default=1, ge=1)
    join_policy: JoinPolicy = JoinPolicy.FAIL_FAST
    repeat: BoundedRepeat | None = None

    @model_validator(mode="before")
    @classmethod
    def accept_shorthand(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            return data
        raw: dict[str, Any] = dict(cast(Mapping[str, Any], data))
        if "target" not in raw and "agent" in raw:
            agent_ref = raw.pop("agent")
            raw["target"] = {"kind": "agent", "agent": agent_ref}
        inputs = raw.get("inputs")
        if isinstance(inputs, Mapping):
            raw_inputs: Mapping[object, object] = cast(Mapping[object, object], inputs)
            normalized: dict[str, object] = {}
            for key, value in raw_inputs.items():
                normalized[str(key)] = _normalize_input_value(value)
            raw["inputs"] = normalized
        return raw

    @field_validator("inputs")
    @classmethod
    def inputs_are_bounded_and_immutable(
        cls, value: Mapping[str, InputValue]
    ) -> Mapping[str, InputValue]:
        for key in value:
            if _INPUT_KEY_PATTERN.fullmatch(key) is None:
                raise ValueError("invalid input key")
        return cast(Mapping[str, InputValue], MappingProxyType(dict(value)))

    @field_serializer("inputs")
    def serialize_inputs(self, value: Mapping[str, InputValue]) -> dict[str, InputValue]:
        return dict(value)


class WorkflowDefinition(BaseModel):
    """Validated immutable workflow definition; no execution semantics here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: str = Field(pattern=_WORKFLOW_ID_PATTERN)
    version: int = Field(ge=1)
    budget: WorkflowBudget = Field(default_factory=WorkflowBudget)
    tasks: tuple[WorkflowTask, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_definition(self) -> WorkflowDefinition:
        _validate_structure(self)
        return self


type WorkflowResolver = Callable[[str, int], WorkflowDefinition | None]


def _fail(reason: str) -> NoReturn:
    raise WorkflowValidationError(reason)


def _task_map(defn: WorkflowDefinition) -> dict[str, WorkflowTask]:
    tasks: dict[str, WorkflowTask] = {}
    for task in defn.tasks:
        if task.id in tasks:
            _fail("duplicate task identifier")
        tasks[task.id] = task
    return tasks


def _ancestors(tasks: Mapping[str, WorkflowTask]) -> dict[str, set[str]]:
    """Return transitive dependency ids for each task (graph must be acyclic)."""
    resolved: dict[str, set[str]] = {}

    def visit(task_id: str, active: set[str]) -> set[str]:
        if task_id in resolved:
            return resolved[task_id]
        if task_id in active:
            _fail("dependency cycle detected")
        task = tasks[task_id]
        active.add(task_id)
        result: set[str] = set()
        for parent in task.depends_on:
            result.add(parent)
            result.update(visit(parent, active))
        active.remove(task_id)
        resolved[task_id] = result
        return result

    for task_id in tasks:
        visit(task_id, set())
    return resolved


def _validate_structure(defn: WorkflowDefinition) -> None:
    if len(defn.tasks) > MAX_WORKFLOW_TASKS:
        _fail("workflow exceeds the task bound")
    tasks = _task_map(defn)
    dependents: dict[str, int] = {task_id: 0 for task_id in tasks}
    for task in defn.tasks:
        if len(task.depends_on) > MAX_FAN_OUT:
            _fail("task exceeds the fan-out bound")
        if len(set(task.depends_on)) != len(task.depends_on):
            _fail("duplicate task dependency")
        for parent in task.depends_on:
            if parent == task.id:
                _fail("dependency cycle detected")
            if parent not in tasks:
                _fail("missing task dependency")
            dependents[parent] += 1
    if any(count > MAX_FAN_OUT for count in dependents.values()):
        _fail("workflow exceeds the fan-out bound")
    # Kahn's algorithm detects any cycle that does not pass through a self edge.
    topological_order(defn)
    ancestors = _ancestors(tasks)
    for task in defn.tasks:
        allowed = ancestors[task.id]
        if task.condition is not None:
            try:
                validate_predicate_bounds(task.condition)
            except ValueError:
                _fail("predicate exceeds its bound")
            for ref in predicate_field_refs(task.condition):
                if ref.task_id not in allowed:
                    _fail("condition references a non-dependency")
        for binding in task.inputs.values():
            if isinstance(binding, FieldRef) and binding.task_id not in allowed:
                _fail("input references a non-dependency")
    if sum(task.budget_steps for task in defn.tasks) > defn.budget.max_steps:
        _fail("task step allocations exceed the workflow budget")


def topological_order(defn: WorkflowDefinition) -> tuple[str, ...]:
    """Return a deterministic topological order of task ids (ties by id)."""
    tasks = _task_map(defn)
    indegree: dict[str, int] = {task_id: 0 for task_id in tasks}
    children: dict[str, list[str]] = {task_id: [] for task_id in tasks}
    for task in defn.tasks:
        for parent in task.depends_on:
            if parent == task.id or parent not in tasks:
                _fail("invalid task dependency")
            indegree[task.id] += 1
            children[parent].append(task.id)
    ready: list[str] = [task_id for task_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for child in children[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)
    if len(order) != len(tasks):
        _fail("dependency cycle detected")
    return tuple(order)


def _validate_nested(
    defn: WorkflowDefinition,
    resolver: WorkflowResolver,
    *,
    stack: tuple[tuple[str, int], ...],
    depth: int,
    ancestor_limits: tuple[tuple[int, int], ...],
) -> None:
    for task in defn.tasks:
        target = task.target
        if not isinstance(target, WorkflowTarget):
            continue
        next_depth = depth + 1
        if next_depth > MAX_DEPTH:
            _fail("nested workflow exceeds the depth bound")
        for ancestor_depth, ancestor_limit in ancestor_limits:
            if next_depth - ancestor_depth > ancestor_limit:
                _fail("nested workflow exceeds the depth budget")
        reference = (target.workflow_id, target.version)
        if reference in stack:
            _fail("nested workflow cycle detected")
        nested = resolver(target.workflow_id, target.version)
        if not isinstance(nested, WorkflowDefinition):
            _fail("nested workflow could not be resolved")
        if nested.workflow_id != target.workflow_id or nested.version != target.version:
            _fail("nested workflow resolved to a different definition")
        _validate_structure(nested)
        _validate_nested(
            nested,
            resolver,
            stack=(*stack, reference),
            depth=next_depth,
            ancestor_limits=(
                *ancestor_limits,
                (depth, defn.budget.max_depth),
            ),
        )


def validate_workflow(
    defn: WorkflowDefinition,
    resolver: WorkflowResolver | None = None,
) -> None:
    """Validate a workflow definition and optional nested workflow graph."""
    _validate_structure(defn)
    if resolver is None:
        return
    _validate_nested(
        defn,
        resolver,
        stack=((defn.workflow_id, defn.version),),
        depth=0,
        ancestor_limits=((0, defn.budget.max_depth),),
    )
