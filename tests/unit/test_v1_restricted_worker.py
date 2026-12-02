"""Lifecycle tests for the fixed trusted-handler subprocess boundary.

These tests exercise the real worker child on the local platform. They cover the
parent-side handler allowlist, the private per-invocation working directory, the
reduced child environment, and reported cleanup failure. They do not assert OS
sandboxing; the boundary is lifecycle separation only.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel

import yantra.tools.subprocess_boundary as subprocess_boundary_module
from yantra.core.messages import ToolCall
from yantra.tools import (
    PolicyDecision,
    PolicyEffect,
    PolicyReason,
    SideEffect,
    SubprocessExecutionBoundary,
    ToolDefinition,
    ToolExecutionBoundaryMode,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.execution import (
    ExecutionAuthorizationAuthority,
    ExecutionResult,
    ExecutionResultStatus,
    canonical_json_digest,
)
from yantra.tools.executor import _EngineToolExecutor


class ConcatInput(BaseModel):
    left: str
    right: str


class ConcatOutput(BaseModel):
    value: str


class EmptyInput(BaseModel):
    pass


def worker_tool(handler_id: str = "yantra.demo.concat") -> ToolDefinition:
    return ToolDefinition(
        name="worker.concat",
        input_model=ConcatInput,
        output_model=ConcatOutput,
        execution_boundary=ToolExecutionBoundaryMode.SUBPROCESS,
        worker_handler_id=handler_id,
        permission_scopes=frozenset({"demo.concat"}),
        risk_level=ToolRiskLevel.LOW,
        side_effect=SideEffect.READ_ONLY,
    )


def block_tool() -> ToolDefinition:
    return ToolDefinition(
        name="worker.block",
        input_model=EmptyInput,
        execution_boundary=ToolExecutionBoundaryMode.SUBPROCESS,
        worker_handler_id="yantra.demo.block",
        permission_scopes=frozenset({"demo.block"}),
    )


class RecordingBoundary(SubprocessExecutionBoundary):
    """Record the per-invocation workspace handed to each real child spawn."""

    def __init__(self) -> None:
        super().__init__()
        self.workspaces: list[Path] = []

    async def _spawn_worker(self, workspace: Path) -> asyncio.subprocess.Process:
        self.workspaces.append(workspace)
        return await super()._spawn_worker(workspace)


async def run_via_executor(
    definition: ToolDefinition,
    arguments: dict[str, Any],
    boundary: SubprocessExecutionBoundary,
):
    registry = ToolRegistry()
    registry.register(definition)
    authority = ExecutionAuthorizationAuthority()
    tool_executor = _EngineToolExecutor(
        registry,
        authority._verifier_key(),
        subprocess_boundary=boundary,
    )
    call = ToolCall(call_id="worker-call", name=definition.name, arguments=arguments)
    decision = PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)
    token = authority.issue(
        run_id=uuid4(),
        call_id=call.call_id,
        definition=definition,
        arguments_sha256=canonical_json_digest(arguments),
        decision=decision,
        approval_granted=False,
    )
    return await tool_executor.execute(
        call,
        authorization=decision,
        execution_authorization=token,
        run_id=token.run_id,
        expected_definition=definition,
    )


@pytest.mark.asyncio
async def test_unknown_handler_is_rejected_before_any_process_is_launched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden_spawn(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("an unknown handler must not launch a process")

    monkeypatch.setattr(
        subprocess_boundary_module.asyncio, "create_subprocess_exec", forbidden_spawn
    )
    boundary = RecordingBoundary()
    definition = worker_tool("yantra.demo.unknown")

    result = await boundary.execute(
        definition,
        {"left": "a", "right": "b"},
        invocation_id=uuid4(),
        timeout_seconds=5.0,
    )

    assert result == ExecutionResult(status=ExecutionResultStatus.STARTUP_FAILURE)
    assert boundary.workspaces == []
    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_worker_uses_a_private_per_invocation_directory_and_clean_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[dict[str, Any]] = []
    real_spawn = asyncio.create_subprocess_exec

    async def recording_spawn(*command: Any, **options: Any) -> Any:
        workspace = Path(options["cwd"])
        observed.append(
            {
                "cwd": workspace,
                "existed_during_spawn": workspace.is_dir(),
                "env": dict(options["env"]),
            }
        )
        return await real_spawn(*command, **options)

    monkeypatch.setattr(
        subprocess_boundary_module.asyncio, "create_subprocess_exec", recording_spawn
    )
    monkeypatch.setenv("YANTRA_SYNTHETIC_SECRET", "must-not-reach-the-child")
    monkeypatch.setenv("PYTHONPATH", "/synthetic/import/path")

    boundary = RecordingBoundary()
    definition = worker_tool()
    results = await asyncio.gather(
        boundary.execute(
            definition,
            {"left": "a", "right": "1"},
            invocation_id=uuid4(),
            timeout_seconds=5.0,
        ),
        boundary.execute(
            definition,
            {"left": "a", "right": "2"},
            invocation_id=uuid4(),
            timeout_seconds=5.0,
        ),
    )

    assert [result.status for result in results] == [ExecutionResultStatus.SUCCEEDED] * 2
    assert len(boundary.workspaces) == 2
    assert len(set(boundary.workspaces)) == 2
    assert {entry["cwd"] for entry in observed} == set(boundary.workspaces)
    assert all(entry["existed_during_spawn"] for entry in observed)
    assert all(entry["cwd"].name.startswith("yantra-worker-") for entry in observed)
    for entry in observed:
        assert "YANTRA_SYNTHETIC_SECRET" not in entry["env"]
        assert "PYTHONPATH" not in entry["env"]
        assert entry["env"]["PATH"] == os.defpath
    for workspace in boundary.workspaces:
        assert not workspace.exists()
    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_timeout_removes_the_invocation_directory() -> None:
    boundary = RecordingBoundary()

    result = await boundary.execute(
        block_tool(),
        {},
        invocation_id=uuid4(),
        timeout_seconds=0.05,
    )

    assert result.status == ExecutionResultStatus.TIMEOUT
    assert len(boundary.workspaces) == 1
    assert not boundary.workspaces[0].exists()
    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_cancellation_removes_the_invocation_directory() -> None:
    boundary = RecordingBoundary()
    task = asyncio.create_task(
        boundary.execute(
            block_tool(),
            {},
            invocation_id=uuid4(),
            timeout_seconds=30.0,
        )
    )
    async with asyncio.timeout(5):
        while boundary.active_worker_count == 0:
            await asyncio.sleep(0.01)
    assert len(boundary.workspaces) == 1
    assert boundary.workspaces[0].is_dir()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not boundary.workspaces[0].exists()
    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_cleanup_failure_is_reported_instead_of_a_successful_result() -> None:
    class FailingCleanupBoundary(RecordingBoundary):
        def _remove_worker_workspace(self, workspace: Path) -> None:
            del workspace
            raise OSError("synthetic cleanup failure")

    boundary = FailingCleanupBoundary()
    definition = worker_tool()
    try:
        direct = await boundary.execute(
            definition,
            {"left": "a", "right": "b"},
            invocation_id=uuid4(),
            timeout_seconds=5.0,
        )
        assert direct.status == ExecutionResultStatus.CLEANUP_FAILURE
        assert direct.value is None

        tool_result = await run_via_executor(definition, {"left": "a", "right": "b"}, boundary)
        assert tool_result.is_error
        assert tool_result.result["error_code"] == "tool_worker_cleanup_failed"
    finally:
        for workspace in boundary.workspaces:
            shutil.rmtree(workspace, ignore_errors=True)

    assert boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_unavailable_workspace_fails_before_spawn_without_leaking_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden_spawn(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("a worker without a workspace must not be launched")

    monkeypatch.setattr(
        subprocess_boundary_module.asyncio, "create_subprocess_exec", forbidden_spawn
    )

    class UnavailableWorkspaceBoundary(RecordingBoundary):
        def _create_worker_workspace(self) -> Path:
            raise OSError("synthetic workspace failure")

    boundary = UnavailableWorkspaceBoundary()
    result = await boundary.execute(
        worker_tool(),
        {"left": "a", "right": "b"},
        invocation_id=uuid4(),
        timeout_seconds=5.0,
    )

    assert result.status == ExecutionResultStatus.STARTUP_FAILURE
    assert boundary.workspaces == []
    assert boundary.active_worker_count == 0
