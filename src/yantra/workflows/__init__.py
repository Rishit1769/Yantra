"""Typed, versioned, bounded workflow definitions (§15.1-§15.2).

This package currently implements the immutable workflow definition model,
predicate AST and definition validation only. Graph scheduling, resource
reservation, execution and persistent schedule admission are not implemented
here.
"""

from __future__ import annotations

from yantra.workflows.definition import (
    MAX_DEPTH,
    MAX_FAN_OUT,
    MAX_REPEAT_ITERATIONS,
    MAX_TASK_TIMEOUT_SECONDS,
    MAX_WORKFLOW_TASKS,
    AgentTarget,
    BoundedRepeat,
    InputValue,
    JoinPolicy,
    LiteralInput,
    TaskTarget,
    ToolTarget,
    WorkflowBudget,
    WorkflowDefinition,
    WorkflowResolver,
    WorkflowTarget,
    WorkflowTask,
    WorkflowValidationError,
    topological_order,
    validate_workflow,
)
from yantra.workflows.predicates import (
    MAX_FIELD_PATH_SEGMENTS,
    MAX_PREDICATE_DEPTH,
    MAX_PREDICATE_NODES,
    AllPredicate,
    AnyPredicate,
    ComparePredicate,
    FieldRef,
    NotPredicate,
    PredicateNode,
    PredicateOp,
    evaluate_predicate,
    predicate_field_refs,
    validate_predicate_bounds,
)

__all__ = [
    "MAX_DEPTH",
    "MAX_FAN_OUT",
    "MAX_FIELD_PATH_SEGMENTS",
    "MAX_PREDICATE_DEPTH",
    "MAX_PREDICATE_NODES",
    "MAX_REPEAT_ITERATIONS",
    "MAX_TASK_TIMEOUT_SECONDS",
    "MAX_WORKFLOW_TASKS",
    "AgentTarget",
    "AllPredicate",
    "AnyPredicate",
    "BoundedRepeat",
    "ComparePredicate",
    "FieldRef",
    "InputValue",
    "JoinPolicy",
    "LiteralInput",
    "NotPredicate",
    "PredicateNode",
    "PredicateOp",
    "TaskTarget",
    "ToolTarget",
    "WorkflowBudget",
    "WorkflowDefinition",
    "WorkflowResolver",
    "WorkflowTarget",
    "WorkflowTask",
    "WorkflowValidationError",
    "evaluate_predicate",
    "predicate_field_refs",
    "topological_order",
    "validate_predicate_bounds",
    "validate_workflow",
]
