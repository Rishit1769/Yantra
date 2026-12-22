"""Deterministic bounded workflow DAG fixture for sequential/parallel comparison."""

from __future__ import annotations

import asyncio
import hashlib
import time

from pydantic import JsonValue

from yantra.tools.draft_policy import MailOperationKind
from yantra.workflows.definition import (
    JoinPolicy,
    LiteralInput,
    ToolTarget,
    WorkflowBudget,
    WorkflowDefinition,
    WorkflowTask,
)
from yantra.workflows.execution import (
    TaskOutcome,
    TaskRunRequest,
    execute_workflow,
)

DAG_SPEC: dict[str, object] = {
    "workflow_id": "benchmark-dag",
    "version": 1,
    "leaf_tool": "benchmark.fixture",
    "join_tool": "benchmark.fixture",
    "default_fanout": 4,
    "default_task_seconds": 0.05,
}


class _Runner:
    def __init__(self, *, task_seconds: float) -> None:
        self._task_seconds = task_seconds

    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        if self._task_seconds > 0:
            await asyncio.sleep(self._task_seconds)
        if request.task_id == "join":
            count = request.inputs.get("member_count")
            return TaskOutcome(output={"joined": count if isinstance(count, int) else 0})
        index = request.inputs.get("index")
        numeric = index if isinstance(index, int) else 0
        return TaskOutcome(output={"index": numeric, "value": numeric * 2})


class _Authority:
    async def authorize(self, request: TaskRunRequest) -> bool:
        del request
        return True


class _NoMail:
    async def mail_operation(self, target: object) -> MailOperationKind | None:
        del target
        return None


def _workflow_definition(*, max_parallel: int, fanout: int) -> WorkflowDefinition:
    tasks: list[WorkflowTask] = []
    member_ids: list[str] = []
    for index in range(fanout):
        task_id = f"step-{index}"
        member_ids.append(task_id)
        tasks.append(
            WorkflowTask(
                id=task_id,
                target=ToolTarget(tool_name="benchmark.fixture", version=1),
                inputs={"index": LiteralInput(kind="literal", value=index)},
                budget_steps=1,
                join_policy=JoinPolicy.FAIL_FAST,
            )
        )
    tasks.append(
        WorkflowTask(
            id="join",
            depends_on=tuple(member_ids),
            target=ToolTarget(tool_name="benchmark.fixture", version=1),
            inputs={"member_count": LiteralInput(kind="literal", value=fanout)},
            budget_steps=1,
            join_policy=JoinPolicy.FAIL_FAST,
        )
    )
    return WorkflowDefinition(
        workflow_id="benchmark-dag",
        version=1,
        budget=WorkflowBudget(
            max_steps=fanout + 1,
            max_parallel=max_parallel,
            max_depth=1,
        ),
        tasks=tuple(tasks),
    )


async def run_dag(*, max_parallel: int, fanout: int, task_seconds: float) -> dict[str, object]:
    """Run the deterministic fan-out/fan-in workflow at one concurrency bound."""
    definition = _workflow_definition(max_parallel=max_parallel, fanout=fanout)
    started = time.perf_counter()
    result = await execute_workflow(
        definition,
        runner=_Runner(task_seconds=task_seconds),
        authority=_Authority(),
        classifier=_NoMail(),
        run_id="benchmark-dag-run",
    )
    elapsed = time.perf_counter() - started
    nodes: list[dict[str, JsonValue]] = [
        {"task_id": node.task_id, "state": node.state.value, "output": node.output}
        for node in result.nodes
    ]
    encoded = repr([(node.task_id, node.state.value, node.output) for node in result.nodes])
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return {
        "status": result.status.value,
        "node_count": len(result.nodes),
        "outputs_digest": digest,
        "internal_seconds": elapsed,
        "nodes": nodes,
    }
