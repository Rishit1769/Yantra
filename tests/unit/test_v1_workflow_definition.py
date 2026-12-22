"""Red-first contracts for typed workflow definitions and bounded predicates (§15.1-§15.2)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from yantra.workflows import (
    MAX_DEPTH,
    MAX_FAN_OUT,
    MAX_PREDICATE_DEPTH,
    MAX_PREDICATE_NODES,
    MAX_REPEAT_ITERATIONS,
    MAX_WORKFLOW_TASKS,
    AgentTarget,
    AllPredicate,
    AnyPredicate,
    ComparePredicate,
    FieldRef,
    JoinPolicy,
    LiteralInput,
    NotPredicate,
    PredicateOp,
    ToolTarget,
    WorkflowDefinition,
    WorkflowTarget,
    WorkflowTask,
    WorkflowValidationError,
    evaluate_predicate,
    topological_order,
    validate_predicate_bounds,
    validate_workflow,
)

EXAMPLE: dict[str, Any] = {
    "workflow_id": "client-meeting",
    "version": 1,
    "budget": {"max_steps": 20, "max_parallel": 2, "max_depth": 2},
    "tasks": [
        {"id": "find_mail", "agent": "mail-reader@1"},
        {"id": "check_calendar", "depends_on": ["find_mail"], "agent": "scheduler@1"},
        {"id": "propose_event", "depends_on": ["check_calendar"], "agent": "scheduler@1"},
        {
            "id": "reply",
            "depends_on": ["propose_event"],
            "condition": {
                "kind": "compare",
                "op": "eq",
                "left": {"task_id": "propose_event", "path": ["confirmed"]},
                "right": True,
            },
            "agent": "mail-writer@1",
        },
    ],
}


def _task(task_id: str, **extra: Any) -> dict[str, Any]:
    task: dict[str, Any] = {"id": task_id}
    if "target" not in extra:
        task["agent"] = f"{task_id}-agent@1"
    task.update(extra)
    return task


def _definition(tasks: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {
        "workflow_id": "wf",
        "version": 1,
        "budget": {"max_steps": 50, "max_parallel": 2, "max_depth": 2},
        "tasks": tasks,
        **extra,
    }


def _compare(**overrides: Any) -> ComparePredicate:
    data: dict[str, Any] = {
        "kind": "compare",
        "op": "eq",
        "left": {"task_id": "t", "path": ["value"]},
        "right": 1,
        **overrides,
    }
    return ComparePredicate.model_validate(data)


def test_yaml_shaped_example_validates_with_agent_shorthand_and_predicate() -> None:
    defn = WorkflowDefinition.model_validate(EXAMPLE)
    assert defn.workflow_id == "client-meeting"
    assert defn.version == 1
    assert defn.budget.max_steps == 20
    assert defn.budget.max_parallel == 2
    assert defn.budget.max_depth == 2
    assert [task.id for task in defn.tasks] == [
        "find_mail",
        "check_calendar",
        "propose_event",
        "reply",
    ]
    assert defn.tasks[0].target == AgentTarget(agent="mail-reader@1")
    assert defn.tasks[3].condition is not None
    assert defn.tasks[3].join_policy is JoinPolicy.FAIL_FAST
    validate_workflow(defn)


def test_targets_inputs_repeat_and_immutability_are_typed() -> None:
    defn = WorkflowDefinition.model_validate(
        _definition(
            [
                {
                    "id": "seed",
                    "target": {"kind": "tool", "tool_name": "mail.search", "version": 2},
                    "inputs": {"query": "unread", "limit": 5},
                    "budget_steps": 1,
                },
                {
                    "id": "work",
                    "depends_on": ["seed"],
                    "target": {"kind": "agent", "agent": "worker@1"},
                    "inputs": {
                        "found": {"task_id": "seed", "path": ["count"]},
                        "literal": {"kind": "literal", "value": {"nested": [1, 2]}},
                    },
                    "join_policy": "continue_partial",
                    "repeat": {"max_iterations": 3},
                },
            ]
        )
    )
    seed, work = defn.tasks
    assert seed.target == ToolTarget(tool_name="mail.search", version=2)
    assert seed.inputs["query"] == LiteralInput(value="unread")
    assert seed.inputs["limit"] == LiteralInput(value=5)
    assert work.inputs["found"] == FieldRef(task_id="seed", path=("count",))
    assert work.join_policy is JoinPolicy.CONTINUE_PARTIAL
    assert work.repeat is not None and work.repeat.max_iterations == 3
    with pytest.raises(TypeError):
        seed.inputs["other"] = LiteralInput(value=1)  # type: ignore[index]
    with pytest.raises(ValidationError):
        defn.version = 2  # type: ignore[misc]
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate({**EXAMPLE, "extra": True})
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate(
            _definition([_task("a", target={"kind": "unknown", "name": "x"})])
        )


def test_cycle_is_rejected_with_generic_error() -> None:
    with pytest.raises(WorkflowValidationError) as exc_info:
        WorkflowDefinition.model_validate(
            _definition(
                [
                    _task("alpha", depends_on=["beta"]),
                    _task("beta", depends_on=["alpha"]),
                ]
            )
        )
    assert "alpha" not in str(exc_info.value)
    assert "beta" not in str(exc_info.value)


def test_self_cycle_is_rejected() -> None:
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition([_task("solo", depends_on=["solo"])]))


def test_missing_dependency_is_rejected() -> None:
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition([_task("first", depends_on=["ghost"])]))


def test_duplicate_id_is_rejected() -> None:
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition([_task("same"), _task("same")]))


def test_fan_out_over_bound_is_rejected() -> None:
    parents = [_task(f"p{i:02d}") for i in range(MAX_FAN_OUT + 1)]
    dependent = _task("sink", depends_on=[f"p{i:02d}" for i in range(MAX_FAN_OUT + 1)])
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition([*parents, dependent]))

    root = _task("root")
    children = [_task(f"c{i:02d}", depends_on=["root"]) for i in range(MAX_FAN_OUT + 1)]
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition([root, *children]))


def test_task_count_over_bound_is_rejected() -> None:
    tasks = [_task(f"t{i:03d}") for i in range(MAX_WORKFLOW_TASKS + 1)]
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(_definition(tasks))


def test_step_allocations_over_budget_are_rejected() -> None:
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(
            {
                "workflow_id": "wf",
                "version": 1,
                "budget": {"max_steps": 3, "max_parallel": 1, "max_depth": 1},
                "tasks": [_task("a", budget_steps=2), _task("b", budget_steps=2)],
            }
        )

    exact = WorkflowDefinition.model_validate(
        {
            "workflow_id": "wf",
            "version": 1,
            "budget": {"max_steps": 4, "max_parallel": 1, "max_depth": 1},
            "tasks": [_task("a", budget_steps=2), _task("b", budget_steps=2)],
        }
    )
    assert exact.budget.max_steps == 4


def test_condition_and_input_references_must_be_transitive_dependencies() -> None:
    sibling_condition = _compare(left={"task_id": "other", "path": ["value"]})
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(
            _definition([_task("first"), _task("second", condition=sibling_condition)])
        )
    with pytest.raises(WorkflowValidationError):
        WorkflowDefinition.model_validate(
            _definition(
                [
                    _task("first"),
                    _task(
                        "second",
                        inputs={"x": {"task_id": "first", "path": ["value"]}},
                    ),
                ]
            )
        )

    valid = WorkflowDefinition.model_validate(
        _definition(
            [
                _task("first"),
                _task("second", depends_on=["first"]),
                _task(
                    "third",
                    depends_on=["second"],
                    inputs={"x": {"task_id": "first", "path": ["value"]}},
                    condition=_compare(left={"task_id": "first", "path": ["value"]}),
                ),
            ]
        )
    )
    assert valid.tasks[2].condition is not None


def _nested_def(
    workflow_id: str, target: dict[str, Any], *, max_depth: int = 2
) -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "workflow_id": workflow_id,
            "version": 1,
            "budget": {"max_steps": 10, "max_parallel": 1, "max_depth": max_depth},
            "tasks": [_task("call", target=target)],
        }
    )


def test_nested_depth_over_budget_or_hard_cap_is_rejected() -> None:
    leaf = _nested_def("leaf", {"kind": "tool", "tool_name": "noop", "version": 1})
    middle = _nested_def("middle", {"kind": "workflow", "workflow_id": "leaf", "version": 1})
    root = _nested_def(
        "root",
        {"kind": "workflow", "workflow_id": "middle", "version": 1},
        max_depth=1,
    )
    table = {"middle": middle, "leaf": leaf}

    with pytest.raises(WorkflowValidationError):
        validate_workflow(root, resolver=lambda workflow_id, version: table.get(workflow_id))

    assert MAX_DEPTH == 8
    with pytest.raises(ValidationError):
        _nested_def(
            "too_deep_budget",
            {"kind": "tool", "tool_name": "noop", "version": 1},
            max_depth=MAX_DEPTH + 1,
        )


def test_nested_cycle_and_mismatched_resolution_are_rejected() -> None:
    root = _nested_def(
        "root",
        {"kind": "workflow", "workflow_id": "child", "version": 1},
        max_depth=3,
    )
    child = _nested_def(
        "child",
        {"kind": "workflow", "workflow_id": "root", "version": 1},
        max_depth=3,
    )
    table = {"root": root, "child": child}
    with pytest.raises(WorkflowValidationError):
        validate_workflow(root, resolver=lambda workflow_id, version: table.get(workflow_id))

    wrong = _nested_def("other", {"kind": "tool", "tool_name": "noop", "version": 1})
    with pytest.raises(WorkflowValidationError):
        validate_workflow(
            _nested_def("parent", {"kind": "workflow", "workflow_id": "child", "version": 1}),
            resolver=lambda workflow_id, version: wrong,
        )
    with pytest.raises(WorkflowValidationError):
        validate_workflow(
            _nested_def("parent", {"kind": "workflow", "workflow_id": "child", "version": 1}),
            resolver=lambda workflow_id, version: None,
        )


def test_predicate_bounds_are_enforced() -> None:
    leaf = _compare()
    depth_ok: Any = leaf
    for _ in range(MAX_PREDICATE_DEPTH - 1):
        depth_ok = NotPredicate(item=depth_ok)
    validate_predicate_bounds(depth_ok)
    with pytest.raises(ValidationError):
        NotPredicate(item=depth_ok)

    with pytest.raises(ValidationError):
        FieldRef(task_id="t", path=tuple(f"p{i}" for i in range(9)))
    with pytest.raises(ValidationError):
        FieldRef(task_id="Bad", path=("value",))

    too_many = AllPredicate(items=tuple(_compare() for _ in range(MAX_PREDICATE_NODES - 1)))
    assert too_many is not None
    with pytest.raises(ValidationError):
        NotPredicate(item=too_many)  # 65 nodes
    with pytest.raises(ValidationError):
        WorkflowTask.model_validate(
            _task(
                "repeat_heavy",
                repeat={"max_iterations": MAX_REPEAT_ITERATIONS + 1},
            )
        )


def _eval(pred: Any, results: dict[str, Any]) -> bool:
    return evaluate_predicate(pred, results)


def test_predicate_evaluation_truth_table() -> None:
    value = {"t": {"value": 5, "name": "abc", "flag": True, "nested": {"list": [1, 2]}}}
    assert _eval(_compare(op="eq", right=5), value) is True
    assert _eval(_compare(op="ne", right=6), value) is True
    assert _eval(_compare(op="lt", right=6), value) is True
    assert _eval(_compare(op="le", right=5), value) is True
    assert _eval(_compare(op="gt", right=5), value) is False
    assert _eval(_compare(op="ge", right=5), value) is True
    assert _eval(_compare(op="in", right=[3, 5]), value) is True
    assert _eval(_compare(op="in", right=[4, 6]), value) is False
    assert _eval(_compare(op="in", right=5), value) is False

    assert _eval(_compare(left={"task_id": "t", "path": ["name"]}, op="lt", right="b"), value)
    assert _eval(_compare(left={"task_id": "t", "path": ["flag"]}, op="eq", right=True), value)
    # bool and number are different JSON families: type mismatch yields False.
    assert (
        _eval(_compare(left={"task_id": "t", "path": ["flag"]}, op="eq", right=1), value) is False
    )
    assert (
        _eval(_compare(left={"task_id": "t", "path": ["flag"]}, op="ne", right=1), value) is False
    )
    # non-orderable family is a type mismatch.
    assert _eval(_compare(op="lt", right=True), value) is False
    assert (
        _eval(
            _compare(left={"task_id": "t", "path": ["nested", "list"]}, op="eq", right=[1, 2]),
            value,
        )
        is True
    )

    # missing field and missing task => False
    assert _eval(_compare(left={"task_id": "t", "path": ["absent"]}), value) is False
    assert _eval(_compare(left={"task_id": "missing", "path": ["value"]}), value) is False
    assert _eval(_compare(left={"task_id": "t", "path": ["value", "deeper"]}), value) is False
    assert _eval(_compare(), {}) is False
    assert (
        _eval(_compare(left={"task_id": "t", "path": ["flag"]}, op="eq", right="x"), value) is False
    )


def test_predicate_composites_and_not_missing_field() -> None:
    leaf = _compare(left={"task_id": "t", "path": ["flag"]}, right=True)
    other = _compare(left={"task_id": "t", "path": ["n"]}, op="eq", right=2)
    results: dict[str, Any] = {"t": {"flag": True, "n": 2}}

    assert _eval(AllPredicate(items=(leaf, other)), results) is True
    assert (
        _eval(
            AnyPredicate(items=(other, _compare(left={"task_id": "t", "path": ["n"]}, right=9))),
            results,
        )
        is True
    )
    assert _eval(NotPredicate(item=leaf), results) is False
    assert (
        _eval(
            AllPredicate(items=(leaf, _compare(left={"task_id": "t", "path": ["x"]}, right=1))),
            results,
        )
        is False
    )
    assert (
        _eval(
            NotPredicate(item=_compare(left={"task_id": "t", "path": ["missing"]}, right=1)),
            results,
        )
        is True
    )


def test_predicate_ops_and_kinds_use_typed_ast_errors() -> None:
    with pytest.raises(ValidationError):
        _compare(op="regex", right="x")
    with pytest.raises(ValidationError):
        ComparePredicate.model_validate(
            {
                "kind": "compare",
                "op": "eq",
                "left": {"task_id": "t", "path": ["v"]},
                "right": 1,
                "x": 1,
            }
        )
    with pytest.raises(ValidationError):
        AllPredicate(items=())
    assert _compare(op="eq").op is PredicateOp.EQ


def test_topological_order_is_deterministic_and_sorted_by_id_for_ties() -> None:
    defn = WorkflowDefinition.model_validate(
        _definition(
            [
                _task("zeta", depends_on=["middle"]),
                _task("alpha"),
                _task("middle", depends_on=["alpha"]),
                _task("beta"),
                _task("gamma", depends_on=["beta"]),
            ]
        )
    )
    assert topological_order(defn) == ("alpha", "beta", "gamma", "middle", "zeta")
    assert topological_order(defn) == ("alpha", "beta", "gamma", "middle", "zeta")


def test_workflow_target_is_typed_and_field_ref_matches_ref_validation() -> None:
    defn = WorkflowDefinition.model_validate(
        _definition(
            [
                _task(
                    "nested",
                    target={"kind": "workflow", "workflow_id": "child-wf", "version": 3},
                )
            ]
        )
    )
    assert defn.tasks[0].target == WorkflowTarget(workflow_id="child-wf", version=3)
