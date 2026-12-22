"""Scenario A: local coding and verification across real YANTRA modules.

Offline, deterministic composition of the workflow DAG executor, bounded agent
delegation tree, scoped workspace root and registered read tool, the real
subprocess test command and approval/store primitives. Only the temporary Git
repository, clock-independent test command and synthetic model-free runner are
test scaffolding; no provider, network or credential is used.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel

from yantra.agents import (
    AgentBudget,
    AgentCandidate,
    AgentDefinition,
    AgentFactory,
    AgentTemplate,
    Delegation,
    DelegationTree,
    JoinMode,
    JoinOutcome,
    JoinPolicy,
    ParentAuthority,
    TaskResult,
    TaskStatus,
)
from yantra.tools import (
    RUN_COMMAND_TOOL_NAME,
    ApprovalDecision,
    ApprovalStatus,
    ApprovedCommand,
    CommandExecutionClass,
    CommandObservationStatus,
    ToolDefinition,
    ToolRegistry,
    register_command_tool,
)
from yantra.tools.workspace import WorkspaceLimits, WorkspaceRoot, WorkspaceWriteMode
from yantra.tools.workspace_tools import (
    READ_FILE_TOOL_NAME,
    build_workspace_read_tools,
    register_workspace_read_tools,
)
from yantra.workflows import (
    NodeState,
    TaskOutcome,
    TaskRunRequest,
    WorkflowDefinition,
    WorkflowStatus,
    execute_workflow,
)

APPROVED_TEST_COMMAND = (
    sys.executable,
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
    "test_calc.py",
)
GITHUB_TOOL_NAME = "github.pull_request.create"


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.defpath, "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    return completed.stdout


def _invoke_tool(tool: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    assert tool.executor is not None
    validated = tool.validate_input(arguments)
    output = tool.validate_output(tool.executor(validated))
    assert isinstance(output, BaseModel)
    return output.model_dump(mode="json")


async def _invoke_async_tool(tool: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    assert tool.executor is not None
    validated = tool.validate_input(arguments)
    output = tool.validate_output(await tool.executor(validated))
    assert isinstance(output, BaseModel)
    return output.model_dump(mode="json")


def _budget(**overrides: int) -> AgentBudget:
    values = {
        "max_steps": 5,
        "max_model_attempts": 5,
        "max_tool_attempts": 5,
        "max_cost_micros": 100,
        "max_parallel": 1,
        "max_depth": 2,
    }
    values.update(overrides)
    return AgentBudget(**values)


def _worker_definition() -> AgentDefinition:
    template = AgentTemplate(
        template_id="workspace-worker",
        version="1.0.0",
        role="worker",
        instructions_ref="instructions://workspace-worker",
        allowed_models=("mock/worker",),
        allowed_tools=frozenset({"workspace.read_file"}),
        allowed_skills=frozenset({"summarize"}),
        allowed_scopes=frozenset({"workspace:read", "workspace:write", "workspace:test"}),
        policy_ref="policy://workspace",
        max_budget=_budget(),
    )
    factory = AgentFactory({"workspace-worker": template})
    parent = ParentAuthority(
        tools=template.allowed_tools,
        skills=template.allowed_skills,
        scopes=template.allowed_scopes,
        models=frozenset({"mock/worker"}),
        remaining_budget=_budget(),
        depth=0,
    )
    candidate = AgentCandidate(
        role="worker",
        instructions_ref="instructions://workspace-worker",
        model_preference="mock/worker",
        requested_tools=template.allowed_tools,
        requested_skills=template.allowed_skills,
        requested_scopes=template.allowed_scopes,
        output_schema={},
        estimated_budget=_budget(),
    )
    return factory.build(candidate, template_id="workspace-worker", parent=parent)


def _delegation(
    parent_id: str, child_id: str, definition: AgentDefinition, objective: str
) -> Delegation:
    return Delegation(
        parent_task_id=parent_id,
        child_task_id=child_id,
        definition_snapshot=definition,
        objective=objective,
        granted_scope=definition.scopes,
        allocated_budget=definition.budget,
        deadline=datetime.now(UTC) + timedelta(seconds=60),
    )


def _workflow() -> WorkflowDefinition:
    return WorkflowDefinition.model_validate(
        {
            "workflow_id": "local-coding",
            "version": 1,
            "budget": {"max_steps": 10, "max_parallel": 2, "max_depth": 2},
            "tasks": [
                {
                    "id": "read",
                    "agent": "workspace-worker@1",
                    "inputs": {"path": {"kind": "literal", "value": "calc.py"}},
                },
                {
                    "id": "implement",
                    "agent": "workspace-worker@1",
                    "depends_on": ["read"],
                },
                {
                    "id": "verify",
                    "agent": "workspace-worker@1",
                    "depends_on": ["implement"],
                },
            ],
        }
    )


@dataclass
class ScenarioAResult:
    workflow_status: WorkflowStatus
    verify_state: NodeState
    verify_error_class: str | None
    exit_code: int
    diff: str
    evidence_refs: tuple[str, ...]
    join_outcome: JoinOutcome
    workspace_observation: dict[str, Any]
    proposal: str | None


class _Authority:
    async def authorize(self, request: TaskRunRequest) -> bool:
        del request
        return True


class _Classifier:
    async def mail_operation(self, target: Any) -> None:
        del target
        return None


class _Runner:
    def __init__(
        self,
        *,
        repo: Path,
        root: WorkspaceRoot,
        read_tool: ToolDefinition,
        command_tool: ToolDefinition,
        tree: DelegationTree,
        tokens: dict[str, str],
        implementation: str,
    ) -> None:
        self._repo = repo
        self._root = root
        self._read_tool = read_tool
        self._command_tool = command_tool
        self._tree = tree
        self._tokens = tokens
        self._implementation = implementation
        self.exit_code = -1
        self.diff = ""
        self.observation: dict[str, Any] = {}
        self.evidence: list[str] = []

    def _usage(self) -> AgentBudget:
        return AgentBudget(
            max_steps=1,
            max_model_attempts=0,
            max_tool_attempts=1,
            max_cost_micros=0,
            max_parallel=1,
            max_depth=0,
        )

    async def _settle(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        output: dict[str, Any] | None = None,
        evidence_refs: tuple[str, ...] = (),
    ) -> bool:
        return await self._tree.settle(
            task_id,
            TaskResult(
                task_id=task_id,
                status=status,
                output=output or {},
                evidence_refs=evidence_refs,
                usage=self._usage(),
            ),
            attempt_token=self._tokens[task_id],
        )

    async def run(self, request: TaskRunRequest) -> TaskOutcome:
        if request.task_id == "read":
            observation = _invoke_tool(self._read_tool, {"relative_path": "calc.py"})
            self.observation = observation
            assert observation["status"] == "ok"
            file_obs = observation["file"]
            ref = f"workspace-read:{file_obs['sha256']}"
            self.evidence.append(ref)
            await self._settle(
                "read",
                TaskStatus.SUCCEEDED,
                output={"sha256": file_obs["sha256"]},
                evidence_refs=(ref,),
            )
            return TaskOutcome(output={"sha256": file_obs["sha256"], "evidence_ref": ref})

        if request.task_id == "implement":
            current = self._root.read("calc.py")
            self._root.write(
                "calc.py",
                self._implementation.encode("utf-8"),
                mode=WorkspaceWriteMode.REPLACE,
                expected_sha256=current.sha256,
            )
            self.diff = _git(self._repo, "diff", "--no-color", "--", "calc.py")
            diff_digest = hashlib.sha256(self.diff.encode("utf-8")).hexdigest()
            ref = f"diff-sha256:{diff_digest}"
            self.evidence.append(ref)
            await self._settle(
                "implement",
                TaskStatus.SUCCEEDED,
                output={"diff_sha256": diff_digest},
                evidence_refs=(ref,),
            )
            return TaskOutcome(output={"diff_sha256": diff_digest, "evidence_ref": ref})

        if request.task_id == "verify":
            observation = await _invoke_async_tool(self._command_tool, {"command_id": "run-tests"})
            code = observation.get("exit_code")
            code = code if isinstance(code, int) else -1
            self.exit_code = code
            stdout = observation.get("stdout", "")
            stderr = observation.get("stderr", "")
            receipt_source = f"{code}:{stdout!r}:{stderr!r}".encode()
            receipt_ref = f"test-receipt:{hashlib.sha256(receipt_source).hexdigest()}"
            self.evidence.append(receipt_ref)
            succeeded = (
                code == 0 and observation.get("status") == CommandObservationStatus.SUCCEEDED.value
            )
            await self._settle(
                "verify",
                TaskStatus.SUCCEEDED if succeeded else TaskStatus.FAILED,
                output={"exit_code": code, "evidence_ref": receipt_ref},
                evidence_refs=(receipt_ref,),
            )
            return TaskOutcome(
                succeeded=succeeded,
                output={"exit_code": code, "evidence_refs": [receipt_ref]},
                error_class=None if succeeded else "tests_failed",
            )

        raise AssertionError(f"unexpected task {request.task_id}")


def _propose_external_change(
    registry: ToolRegistry,
    *,
    configured_tool: str | None,
    approval: ApprovalDecision | None,
) -> str | None:
    """Propose a PR only for a configured registered tool and an explicit approval."""

    if configured_tool is None or approval is None:
        return None
    if approval.status is not ApprovalStatus.APPROVED:
        return None
    names = {tool.name for tool in registry.list()}
    if configured_tool not in names:
        return None
    return f"proposal:{configured_tool}"


async def _run_scenario(tmp_path: Path, *, implementation: str) -> ScenarioAResult:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "scenario@example.test")
    _git(repo, "config", "user.name", "Scenario")
    _git(repo, "add", "calc.py", "test_calc.py")
    _git(repo, "commit", "-q", "-m", "baseline")

    owner_id = uuid4()
    root = WorkspaceRoot.open(
        repo, owner_id=owner_id, limits=WorkspaceLimits(lease_wait_seconds=2.0)
    )
    read_tools = build_workspace_read_tools(root)
    read_tool = next(tool for tool in read_tools if tool.name == READ_FILE_TOOL_NAME)
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root)
    approved_test_command = ApprovedCommand(
        command_id="run-tests",
        executable=os.path.abspath(APPROVED_TEST_COMMAND[0]),
        execution_class=CommandExecutionClass.RESTRICTED_WORKER,
        trusted_repository_tooling=True,
        argv_prefix=APPROVED_TEST_COMMAND[1:],
        env_allowlist=("PATH", "SYSTEMROOT", "WINDIR", "PYTHONDONTWRITEBYTECODE"),
        timeout_seconds=30.0,
    )
    command_tool = register_command_tool(registry, root, [approved_test_command])

    definition = _worker_definition()
    tree = DelegationTree(
        "root",
        _budget(
            max_steps=30,
            max_model_attempts=30,
            max_tool_attempts=30,
            max_cost_micros=300,
            max_parallel=3,
            max_depth=6,
        ),
    )
    reservations = await tree.reserve_children(
        "root",
        [
            _delegation("root", "read", definition, "read selected workspace file"),
            _delegation("root", "implement", definition, "apply bounded patch"),
            _delegation("root", "verify", definition, "run approved tests and report exit code"),
        ],
    )
    tokens = {reservation.child_task_id: reservation.attempt_token for reservation in reservations}

    runner = _Runner(
        repo=repo,
        root=root,
        read_tool=read_tool,
        command_tool=command_tool,
        tree=tree,
        tokens=tokens,
        implementation=implementation,
    )
    result = await execute_workflow(
        _workflow(), runner=runner, authority=_Authority(), classifier=_Classifier()
    )
    verify_node = next(node for node in result.nodes if node.task_id == "verify")
    join = await tree.join(
        "root",
        JoinPolicy(
            required=frozenset({"read", "implement", "verify"}),
            mode=JoinMode.COLLECT_PARTIAL,
        ),
    )
    evidence_refs = tuple(ref for task_result in join.results for ref in task_result.evidence_refs)

    approval = ApprovalDecision(
        request_id=uuid4(),
        status=ApprovalStatus.APPROVED,
        authorization_sha256="a" * 64,
    )
    proposal = _propose_external_change(registry, configured_tool=None, approval=approval)
    assert proposal is None
    return ScenarioAResult(
        workflow_status=result.status,
        verify_state=verify_node.state,
        verify_error_class=verify_node.error_class,
        exit_code=runner.exit_code,
        diff=runner.diff,
        evidence_refs=evidence_refs,
        join_outcome=join.outcome,
        workspace_observation=runner.observation,
        proposal=proposal,
    )


async def test_approved_tests_pass_and_workspace_tools_produce_a_diff(tmp_path: Path) -> None:
    outcome = await _run_scenario(tmp_path, implementation="def add(a, b):\n    return a + b\n")

    assert outcome.workflow_status is WorkflowStatus.SUCCEEDED
    assert outcome.verify_state is NodeState.SUCCEEDED
    assert outcome.verify_error_class is None
    assert outcome.exit_code == 0
    assert outcome.join_outcome is JoinOutcome.COMPLETED
    assert "-    return a - b" in outcome.diff
    assert "+    return a + b" in outcome.diff
    assert outcome.workspace_observation["status"] == "ok"
    assert any(ref.startswith("test-receipt:") for ref in outcome.evidence_refs)
    assert any(ref.startswith("diff-sha256:") for ref in outcome.evidence_refs)
    assert outcome.proposal is None


async def test_failing_approved_tests_yield_partial_status_with_exit_code_evidence(
    tmp_path: Path,
) -> None:
    outcome = await _run_scenario(tmp_path, implementation="def add(a, b):\n    return a * b\n")

    assert outcome.workflow_status is WorkflowStatus.PARTIAL
    assert outcome.verify_state is NodeState.FAILED
    assert outcome.verify_error_class == "tests_failed"
    assert outcome.exit_code == 1
    assert outcome.join_outcome is JoinOutcome.PARTIAL
    assert "+    return a * b" in outcome.diff
    assert outcome.evidence_refs
    assert any(ref.startswith("test-receipt:") for ref in outcome.evidence_refs)
    assert outcome.proposal is None


def test_no_pr_without_configured_github_tool_and_approval(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    root = WorkspaceRoot.open(repo, owner_id=uuid4())
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root)

    assert GITHUB_TOOL_NAME not in {tool.name for tool in registry.list()}
    approved = ApprovalDecision(
        request_id=uuid4(),
        status=ApprovalStatus.APPROVED,
        authorization_sha256="a" * 64,
    )
    denied = ApprovalDecision(
        request_id=uuid4(),
        status=ApprovalStatus.DENIED,
        authorization_sha256="a" * 64,
    )

    # Even an approved decision cannot prepare a PR without a configured tool.
    assert _propose_external_change(registry, configured_tool=None, approval=approved) is None
    assert (
        _propose_external_change(registry, configured_tool=GITHUB_TOOL_NAME, approval=approved)
        is None
    )
    # A name that is not a registered configured tool never becomes a proposal.
    assert (
        _propose_external_change(registry, configured_tool=GITHUB_TOOL_NAME, approval=approved)
        is None
    )
    # No approval, or a denial, never prepares an external change.
    assert (
        _propose_external_change(registry, configured_tool=GITHUB_TOOL_NAME, approval=None) is None
    )
    assert (
        _propose_external_change(registry, configured_tool=GITHUB_TOOL_NAME, approval=denied)
        is None
    )


@pytest.mark.asyncio
async def test_approved_test_command_runs_in_restricted_worker(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    root = WorkspaceRoot.open(
        repo, owner_id=uuid4(), limits=WorkspaceLimits(lease_wait_seconds=2.0)
    )
    approved_command = ApprovedCommand(
        command_id="run-tests",
        executable=os.path.abspath(APPROVED_TEST_COMMAND[0]),
        execution_class=CommandExecutionClass.RESTRICTED_WORKER,
        trusted_repository_tooling=True,
        argv_prefix=APPROVED_TEST_COMMAND[1:],
        env_allowlist=("PATH", "SYSTEMROOT", "WINDIR", "PYTHONDONTWRITEBYTECODE"),
        timeout_seconds=30.0,
    )
    registry = ToolRegistry()
    tool = register_command_tool(registry, root, [approved_command])

    assert tool.name == RUN_COMMAND_TOOL_NAME
    observation = await _invoke_async_tool(tool, {"command_id": "run-tests"})

    assert observation["status"] == CommandObservationStatus.SUCCEEDED.value
    assert observation["exit_code"] == 0
    assert observation["stdout_truncated"] is False
    assert observation["stderr_truncated"] is False
    assert observation["denial"] is None
    assert observation["cleanup_confirmed"] is True
