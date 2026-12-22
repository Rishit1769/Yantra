"""Red-first contracts for bounded DAG workflow execution (§15.2, §15.5)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from yantra.tools.draft_policy import MailOperationKind
from yantra.workflows import (
    NodeState,
    TaskOutcome,
    TaskRunRequest,
    ToolTarget,
    WorkflowDefinition,
    WorkflowDeniedError,
    WorkflowTarget,
    WorkflowTask,
    WorkflowValidationError,
    execute_workflow,
)

ClassifierMap = dict[str, MailOperationKind]
Handler = Callable[[TaskRunRequest], Awaitable[TaskOutcome]]


def _task(task_id: str, **extra: Any) -> dict[str, Any]:
    task: dict[str, Any] = {"id": task_id}
    if "target" not in extra:
        task["agent"] = f"{task_id}-agent@1"
    task.update(extra)
    return task


def _definition(
    tasks: list[dict[str, Any]],
    *,
    max_steps: int = 50,
    max_parallel: int = 2,
    max_depth: int = 2,
) -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "workflow_id": "exec-wf",
            "version": 1,
            "budget": {
                "max_steps": max_steps,
                "max_parallel": max_parallel,
                "max_depth": max_depth,
            },
            "tasks": tasks,
        }
    )


class _Runner:
    def __init__(self, handler: Handler | None = None) -> None:
        self.requests: list[TaskRunRequest] = []
        self.handler = handler

    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        self.requests.append(request)
        if self.handler is not None:
            return await self.handler(request)
        return TaskOutcome(output={"task": request.task_id})


class _Authority:
    def __init__(self, deny: set[str] | None = None) -> None:
        self.requests: list[TaskRunRequest] = []
        self.deny = deny or set()

    async def authorize(self, request: TaskRunRequest) -> bool:
        self.requests.append(request)
        return request.task_id not in self.deny


class _Classifier:
    def __init__(self, mapping: ClassifierMap | None = None) -> None:
        self.mapping = mapping or {}
        self.targets: list[Any] = []

    async def mail_operation(self, target: Any) -> MailOperationKind | None:
        self.targets.append(target)
        if isinstance(target, ToolTarget):
            return self.mapping.get(target.tool_name)
        return None


async def _run(
    definition: WorkflowDefinition,
    *,
    runner: _Runner | None = None,
    authority: _Authority | None = None,
    classifier: _Classifier | None = None,
) -> Any:
    return await execute_workflow(
        definition,
        runner=runner or _Runner(),
        authority=authority or _Authority(),
        classifier=classifier or _Classifier(),
    )


def _node(result: Any, task_id: str) -> Any:
    for node in result.nodes:
        if node.task_id == task_id:
            return node
    raise AssertionError(f"missing node {task_id}")


async def test_two_independent_ready_nodes_overlap_at_max_parallel_two() -> None:
    both_active = asyncio.Event()
    active = 0
    max_active = 0

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        if active >= 2:
            both_active.set()
        try:
            await asyncio.wait_for(both_active.wait(), timeout=0.5)
        finally:
            active -= 1
        return TaskOutcome(output={"task": request.task_id})

    definition = _definition([_task("a"), _task("b")], max_parallel=2, max_steps=10)
    result = await _run(definition, runner=_Runner(handler))
    assert result.status == "succeeded"
    assert max_active == 2
    assert [node.task_id for node in result.nodes] == ["a", "b"]
    assert all(node.state is NodeState.SUCCEEDED for node in result.nodes)
    assert result.budget.reserved == 2
    assert result.budget.used == 2


async def test_max_parallel_one_never_overlaps() -> None:
    active = 0
    max_active = 0

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return TaskOutcome(output=request.task_id)

    definition = _definition([_task("a"), _task("b"), _task("c")], max_parallel=1, max_steps=10)
    result = await _run(definition, runner=_Runner(handler))
    assert result.status == "succeeded"
    assert max_active == 1
    assert [node.task_id for node in result.nodes] == ["a", "b", "c"]


async def test_step_budget_exhaustion_marks_blocked_budget_without_runner_call() -> None:
    calls: list[str] = []

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        calls.append(request.task_id)
        return TaskOutcome(output={"iteration": len(calls)})

    definition = _definition(
        [
            _task(
                "loop",
                repeat={"max_iterations": 3},
                budget_steps=2,
            )
        ],
        max_steps=4,
        max_parallel=1,
    )
    runner = _Runner(handler)
    result = await _run(definition, runner=runner)
    node = _node(result, "loop")
    assert node.state is NodeState.BLOCKED_BUDGET
    assert node.error_class == "budget_exhausted"
    assert len(calls) == 2
    assert len(node.child_task_ids) == 2
    assert len(set(node.child_task_ids)) == 2
    assert node.steps_used == 4
    assert result.budget.reserved == 4
    assert result.budget.used == 4
    assert result.status == "failed"


async def test_fail_fast_cancels_running_sibling() -> None:
    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "sibling":
            sibling_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise
            return TaskOutcome(output="late")
        await sibling_started.wait()
        return TaskOutcome(succeeded=False, error_class="boom")

    definition = _definition([_task("failer"), _task("sibling")], max_steps=10)
    result = await _run(definition, runner=_Runner(handler))
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "failer").error_class == "boom"
    assert _node(result, "sibling").state is NodeState.CANCELLED
    assert sibling_cancelled.is_set()
    assert result.status == "failed"


async def test_fail_fast_marks_not_started_tasks_cancelled() -> None:
    definition = _definition(
        [
            _task("failer"),
            _task("never", depends_on=["failer"]),
        ],
        max_steps=10,
        max_parallel=1,
    )

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "failer":
            return TaskOutcome(succeeded=False, error_class="boom")
        return TaskOutcome(output="never")

    result = await _run(definition, runner=_Runner(handler))
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "never").state is NodeState.CANCELLED
    assert _node(result, "never").child_task_ids == ()


async def test_skip_dependents_keeps_independent_branch_both_policy_sites() -> None:
    async def handler(request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "failer":
            await asyncio.sleep(0.01)
            return TaskOutcome(succeeded=False, error_class="boom")
        return TaskOutcome(output=request.task_id)

    # Policy on the failed task itself.
    first = _definition(
        [
            _task("failer", join_policy="skip_dependents"),
            _task("dependent", depends_on=["failer"]),
            _task("independent"),
        ],
        max_steps=10,
    )
    result = await _run(first, runner=_Runner(handler))
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "dependent").state is NodeState.SKIPPED
    assert _node(result, "independent").state is NodeState.SUCCEEDED
    assert result.status == "partial"

    # Policy on the dependent task.
    second = _definition(
        [
            _task("failer"),
            _task("dependent", depends_on=["failer"], join_policy="skip_dependents"),
            _task("independent"),
        ],
        max_steps=10,
    )
    result = await _run(second, runner=_Runner(handler))
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "dependent").state is NodeState.SKIPPED
    assert _node(result, "independent").state is NodeState.SUCCEEDED
    assert result.status == "partial"


async def test_continue_partial_passes_marker_and_omits_failed_dependency_output() -> None:
    async def handler(request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "failer":
            return TaskOutcome(succeeded=False, error_class="boom")
        return TaskOutcome(output={"lit": request.inputs.get("lit")})

    definition = _definition(
        [
            _task("failer"),
            _task(
                "worker",
                depends_on=["failer"],
                join_policy="continue_partial",
                inputs={
                    "from_failed": {"task_id": "failer", "path": ["value"]},
                    "lit": "kept",
                },
            ),
        ],
        max_steps=10,
    )
    runner = _Runner(handler)
    result = await _run(definition, runner=runner)
    worker_request = next(req for req in runner.requests if req.task_id == "worker")
    assert "from_failed" not in worker_request.inputs
    assert worker_request.inputs == {"lit": "kept"}
    assert worker_request.input_metadata == {"failer": {"status": "failed"}}
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "worker").state is NodeState.SUCCEEDED
    assert _node(result, "worker").output == {"lit": "kept"}
    assert result.status == "partial"


async def test_failed_task_continue_partial_policy_lets_default_dependent_run_partial() -> None:
    async def handler(request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "failer":
            return TaskOutcome(succeeded=False, error_class="boom")
        return TaskOutcome(output="partial-ok")

    definition = _definition(
        [
            _task("failer", join_policy="continue_partial"),
            _task("worker", depends_on=["failer"]),
        ],
        max_steps=10,
    )
    result = await _run(definition, runner=_Runner(handler))
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "worker").state is NodeState.SUCCEEDED
    assert result.status == "partial"


async def test_false_condition_skips_node_and_dependents_follow_policy() -> None:
    calls: list[str] = []

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        calls.append(request.task_id)
        if request.task_id == "gate":
            return TaskOutcome(output={"ok": False})
        return TaskOutcome(output=request.task_id)

    condition = {
        "kind": "compare",
        "op": "eq",
        "left": {"task_id": "gate", "path": ["ok"]},
        "right": True,
    }
    definition = _definition(
        [
            _task("gate"),
            _task("skipped", depends_on=["gate"], condition=condition),
            _task("downstream", depends_on=["skipped"]),
            _task(
                "partial_after",
                depends_on=["skipped"],
                join_policy="continue_partial",
                inputs={"x": {"task_id": "skipped", "path": ["value"]}},
            ),
        ],
        max_steps=10,
    )
    runner = _Runner(handler)
    result = await _run(definition, runner=runner)
    assert _node(result, "gate").state is NodeState.SUCCEEDED
    assert _node(result, "skipped").state is NodeState.SKIPPED
    assert _node(result, "downstream").state is NodeState.SKIPPED
    assert _node(result, "partial_after").state is NodeState.SUCCEEDED
    assert calls == ["gate", "partial_after"]
    partial_request = next(req for req in runner.requests if req.task_id == "partial_after")
    assert partial_request.inputs == {}
    assert partial_request.input_metadata == {"skipped": {"status": "skipped"}}
    assert result.status == "succeeded"


async def test_authority_denial_at_start_prevents_runner_call() -> None:
    runner = _Runner()
    authority = _Authority(deny={"blocked"})
    definition = _definition([_task("blocked")], max_steps=10)
    result = await _run(definition, runner=runner, authority=authority)
    node = _node(result, "blocked")
    assert node.state is NodeState.DENIED
    assert node.error_class == "denied"
    assert node.child_task_ids == ()
    assert runner.requests == []
    assert len(authority.requests) == 1
    assert result.status == "denied"
    assert result.budget.reserved == 0
    assert result.budget.used == 0


async def test_authority_is_checked_before_every_repeat_iteration() -> None:
    runner = _Runner()
    authority = _Authority()
    definition = _definition(
        [_task("repeat", repeat={"max_iterations": 2})],
        max_steps=2,
        max_parallel=1,
    )
    result = await _run(definition, runner=runner, authority=authority)
    node = _node(result, "repeat")
    assert node.state is NodeState.SUCCEEDED
    assert len(authority.requests) == 2
    assert len(runner.requests) == 2
    assert len(node.child_task_ids) == 2
    assert len(set(node.child_task_ids)) == 2
    assert node.steps_used == 2


@pytest.mark.parametrize(
    "kind",
    [
        MailOperationKind.DELIVER,
        MailOperationKind.SCHEDULED_DELIVERY,
        MailOperationKind.AUTOMATED_REPLY,
        MailOperationKind.AUTOMATED_FORWARD,
        MailOperationKind.BULK_DELIVERY,
        MailOperationKind.SMTP_SUBMIT,
        MailOperationKind.ALTERNATE_DELIVERY,
    ],
)
async def test_prohibited_delivery_target_denies_workflow_before_any_work(
    kind: MailOperationKind,
) -> None:
    runner = _Runner()
    authority = _Authority()
    classifier = _Classifier({"mail.send": kind})
    definition = _definition(
        [
            _task("read", target={"kind": "tool", "tool_name": "mail.search", "version": 1}),
            _task("deliver", target={"kind": "tool", "tool_name": "mail.send", "version": 1}),
        ],
        max_steps=10,
    )
    with pytest.raises(WorkflowDeniedError) as exc_info:
        await _run(definition, runner=runner, authority=authority, classifier=classifier)
    assert "mail.send" not in str(exc_info.value)
    assert runner.requests == []
    assert authority.requests == []


async def test_draft_classification_is_allowed_only_after_start_authority() -> None:
    classifier = _Classifier({"mail.draft": MailOperationKind.CREATE_DRAFT})
    definition = _definition(
        [_task("draft", target={"kind": "tool", "tool_name": "mail.draft", "version": 1})],
        max_steps=10,
    )
    runner = _Runner()
    result = await _run(
        definition,
        runner=runner,
        authority=_Authority(),
        classifier=classifier,
    )
    assert _node(result, "draft").state is NodeState.SUCCEEDED
    assert len(runner.requests) == 1

    denied = await _run(
        definition,
        runner=_Runner(),
        authority=_Authority(deny={"draft"}),
        classifier=classifier,
    )
    assert _node(denied, "draft").state is NodeState.DENIED
    assert denied.status == "denied"


async def test_deterministic_aggregate_order_under_reversed_completion() -> None:
    completion_order: list[str] = []
    delays = {"a": 0.08, "b": 0.06, "c": 0.04, "d": 0.02}

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        await asyncio.sleep(delays[request.task_id])
        completion_order.append(request.task_id)
        return TaskOutcome(output={"id": request.task_id})

    definition = _definition(
        [_task("d"), _task("b"), _task("a"), _task("c")],
        max_steps=10,
        max_parallel=4,
    )
    result = await _run(definition, runner=_Runner(handler))
    assert completion_order == ["d", "c", "b", "a"]
    assert tuple(node.task_id for node in result.nodes) == ("a", "b", "c", "d")
    assert [node.output for node in result.nodes] == [
        {"id": "a"},
        {"id": "b"},
        {"id": "c"},
        {"id": "d"},
    ]

    second = await _run(definition, runner=_Runner(handler))
    assert tuple(node.task_id for node in second.nodes) == ("a", "b", "c", "d")


async def test_task_timeout_marks_timed_out_and_bounds_execution() -> None:
    started = asyncio.Event()

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        started.set()
        await asyncio.sleep(2)
        return TaskOutcome(output="late")

    definition = _definition([_task("slow", timeout_seconds=0.05)], max_steps=10, max_parallel=1)
    runner = _Runner(handler)
    loop = asyncio.get_running_loop()
    before = loop.time()
    result = await _run(definition, runner=runner)
    elapsed = loop.time() - before
    node = _node(result, "slow")
    assert started.is_set()
    assert node.state is NodeState.TIMED_OUT
    assert node.error_class == "timed_out"
    assert len(runner.requests) == 1
    assert elapsed < 1.0
    assert result.status == "failed"


async def test_runner_exception_is_classified_and_never_reraised_raw() -> None:
    async def handler(request: TaskRunRequest) -> TaskOutcome:
        raise ValueError("super secret data")

    definition = _definition([_task("boom")], max_steps=10)
    result = await _run(definition, runner=_Runner(handler))
    node = _node(result, "boom")
    assert node.state is NodeState.FAILED
    assert node.error_class == "ValueError"
    assert "super secret data" not in str(result)
    assert result.status == "failed"


async def test_runner_reported_steps_used_reduces_used_not_reserved() -> None:
    async def handler(request: TaskRunRequest) -> TaskOutcome:
        return TaskOutcome(output="ok", steps_used=1)

    definition = _definition([_task("light", budget_steps=2)], max_steps=4)
    result = await _run(definition, runner=_Runner(handler))
    node = _node(result, "light")
    assert node.state is NodeState.SUCCEEDED
    assert node.steps_used == 1
    assert result.budget.reserved == 2
    assert result.budget.used == 1


async def test_nested_workflow_target_is_passed_to_runner_without_recursion() -> None:
    requests: list[TaskRunRequest] = []

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        requests.append(request)
        return TaskOutcome(output="nested-ok")

    definition = _definition(
        [
            _task(
                "nested",
                target={"kind": "workflow", "workflow_id": "child-wf", "version": 2},
            )
        ],
        max_steps=10,
    )
    result = await _run(definition, runner=_Runner(handler))
    node = _node(result, "nested")
    assert node.state is NodeState.SUCCEEDED
    assert len(requests) == 1
    assert isinstance(requests[0].target, WorkflowTarget)
    assert requests[0].target.workflow_id == "child-wf"
    assert requests[0].target.version == 2
    assert requests[0].allocated_steps == 1


async def test_external_cancellation_cancels_children_and_propagates() -> None:
    started = asyncio.Event()
    child_cancelled = asyncio.Event()

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            child_cancelled.set()
            raise
        return TaskOutcome(output="late")

    definition = _definition([_task("long")], max_steps=10, max_parallel=1)
    workflow_task = asyncio.create_task(_run(definition, runner=_Runner(handler)))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    workflow_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await workflow_task
    assert child_cancelled.is_set()


async def test_validation_is_repeated_before_any_work() -> None:
    # Bypass construction validators to prove the executor re-validates.
    valid = _definition([_task("a")], max_steps=10)
    broken = WorkflowTask.model_construct(
        id="a",
        depends_on=("missing",),
        condition=None,
        target=valid.tasks[0].target,
        inputs={},
        timeout_seconds=10.0,
        budget_steps=1,
        join_policy=valid.tasks[0].join_policy,
        repeat=None,
    )
    definition = valid.model_copy(update={"tasks": (broken,)})
    runner = _Runner()
    with pytest.raises(WorkflowValidationError):
        await _run(definition, runner=runner)
    assert runner.requests == []


def test_request_and_target_types_are_exported() -> None:
    assert WorkflowTarget(workflow_id="child", version=1).kind == "workflow"
    assert MailOperationKind.DELIVER
