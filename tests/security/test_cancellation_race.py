"""Cancellation races stop work and propagate without turning into success."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from yantra.workflows import (
    NodeState,
    TaskOutcome,
    TaskRunRequest,
    WorkflowDefinition,
    execute_workflow,
)


def _task(task_id: str) -> dict[str, Any]:
    return {"id": task_id, "agent": f"{task_id}-agent@1"}


def _definition(tasks: list[dict[str, Any]], *, max_parallel: int = 2) -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "workflow_id": "cancel-wf",
            "version": 1,
            "budget": {"max_steps": 10, "max_parallel": max_parallel, "max_depth": 1},
            "tasks": tasks,
        }
    )


class _Runner:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.requests: list[TaskRunRequest] = []

    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        self.requests.append(request)
        return await self.handler(request)


class _Authority:
    async def authorize(self, request: TaskRunRequest) -> bool:
        del request
        return True


class _Classifier:
    async def mail_operation(self, target: Any) -> None:
        del target
        return None


def _node(result: Any, task_id: str) -> Any:
    for node in result.nodes:
        if node.task_id == task_id:
            return node
    raise AssertionError(f"missing node {task_id}")


async def test_fail_fast_cancellation_race_cancels_running_sibling() -> None:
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

    result = await execute_workflow(
        _definition([_task("failer"), _task("sibling")]),
        runner=_Runner(handler),
        authority=_Authority(),
        classifier=_Classifier(),
    )
    assert _node(result, "failer").state is NodeState.FAILED
    assert _node(result, "sibling").state is NodeState.CANCELLED
    assert sibling_cancelled.is_set()
    assert result.status == "failed"


async def test_external_cancellation_cancels_running_children_and_propagates() -> None:
    started = asyncio.Event()
    child_cancelled = asyncio.Event()

    async def handler(request: TaskRunRequest) -> TaskOutcome:
        del request
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            child_cancelled.set()
            raise
        return TaskOutcome(output="late")

    workflow_task = asyncio.create_task(
        execute_workflow(
            _definition([_task("long")], max_parallel=1),
            runner=_Runner(handler),
            authority=_Authority(),
            classifier=_Classifier(),
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1.0)
    workflow_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await workflow_task
    assert child_cancelled.is_set()
