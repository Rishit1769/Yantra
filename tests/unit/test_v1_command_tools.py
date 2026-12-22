"""Red-first tests for the registered, host-approved command tool.

All fixtures use temporary workspaces. Tests assert only controls this module
actually provides: an explicit allowlist, literal argv execution without a
shell, safe workspace-relative cwd resolution, a strict environment allowlist,
bounded output, direct-child timeout cleanup, failed status for non-zero exit
codes, changed-file reporting and fail-closed isolation handling.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.tools import (
    ApprovalDecision,
    ApprovalStatus,
    PolicyContext,
    SideEffect,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.approvals import ApprovalRequest, compose_approval_preview
from yantra.tools.command_tools import (
    RUN_COMMAND_TOOL_NAME,
    WORKSPACE_COMMAND_SCOPE,
    ApprovedCommand,
    CommandConfigurationError,
    CommandDenialCode,
    CommandExecutionClass,
    CommandObservation,
    CommandObservationStatus,
    build_command_argv,
    build_command_tool,
    register_command_tool,
)
from yantra.tools.isolation import (
    CapabilityStatus,
    IsolationBackend,
    IsolationControl,
    IsolationPlatform,
    TrustedIsolationHost,
    WorkspaceBinding,
)
from yantra.tools.workspace import WorkspaceLimits, WorkspaceRoot

OWNER = uuid4()
PYTHON = os.path.abspath(sys.executable)


def _root(path: Path) -> WorkspaceRoot:
    return WorkspaceRoot.open(
        path,
        owner_id=OWNER,
        limits=WorkspaceLimits(lease_wait_seconds=2.0),
    )


def _python_command(
    command_id: str = "run",
    *,
    script: str,
    extra_arg_patterns: tuple[str, ...] = (),
    env_allowlist: tuple[str, ...] = (),
    timeout_seconds: float = 10.0,
    max_stdout_bytes: int = 8_192,
    max_stderr_bytes: int = 8_192,
    execution_class: CommandExecutionClass = CommandExecutionClass.RESTRICTED_WORKER,
    trusted_repository_tooling: bool = True,
) -> ApprovedCommand:
    return ApprovedCommand(
        command_id=command_id,
        executable=PYTHON,
        execution_class=execution_class,
        argv_prefix=("-c", script),
        extra_arg_patterns=extra_arg_patterns,
        env_allowlist=env_allowlist,
        timeout_seconds=timeout_seconds,
        max_stdout_bytes=max_stdout_bytes,
        max_stderr_bytes=max_stderr_bytes,
        trusted_repository_tooling=trusted_repository_tooling,
    )


async def _invoke(tool: Any, arguments: dict[str, Any]) -> CommandObservation:
    assert tool.executor is not None
    validated = tool.validate_input(arguments)
    result = await tool.executor(validated)
    output = tool.validate_output(result)
    assert isinstance(output, CommandObservation)
    return output


def _fake_executable(tmp_path: Path, name: str) -> str:
    filename = f"{name}.exe" if os.name == "nt" else name
    return str(tmp_path / filename)


# ---------------------------------------------------------------------------
# Surface and construction.
# ---------------------------------------------------------------------------


def test_built_tool_exposes_only_host_approved_input_fields(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = _python_command(script="pass")
    tool = build_command_tool(root, [command])

    assert tool.name == RUN_COMMAND_TOOL_NAME
    assert tool.version == 1
    assert tool.owner_id == OWNER
    assert tool.permission_scopes == frozenset({WORKSPACE_COMMAND_SCOPE})
    assert tool.side_effect is SideEffect.REVERSIBLE
    assert tool.risk_level is ToolRiskLevel.HIGH
    assert tool.execution_boundary.value == "in_process"

    schema = tool.input_model.model_json_schema()
    assert set(schema["properties"]) == {"command_id", "extra_args", "cwd"}
    rendered = json.dumps(schema)
    assert str(tmp_path) not in rendered
    assert str(PYTHON) not in rendered
    assert PYTHON not in rendered


def test_building_and_registering_do_not_spawn_or_mutate(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = _python_command(script="import pathlib; pathlib.Path('ran.txt').write_text('x')")
    registry = ToolRegistry()

    tool = build_command_tool(root, [command])
    assert registry.list() == ()
    assert not (tmp_path / "ran.txt").exists()

    registered = register_command_tool(registry, root, [command])
    assert registered.name == tool.name
    assert [item.name for item in registry.list()] == [RUN_COMMAND_TOOL_NAME]
    assert not (tmp_path / "ran.txt").exists()


def test_builder_rejects_duplicates_and_non_root(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = _python_command(script="pass")
    with pytest.raises(CommandConfigurationError):
        build_command_tool(root, [command, command])
    with pytest.raises(TypeError):
        build_command_tool(str(tmp_path), [command])  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "overrides",
    [
        {"command_id": "Bad ID"},
        {"command_id": ""},
        {"executable": "python"},
        {"executable": "/tmp/bad\x00name"},
        {"extra_arg_patterns": ("[unclosed",)},
        {"env_allowlist": ("1BAD",)},
        {"timeout_seconds": 0.0},
        {"timeout_seconds": float("inf")},
        {"max_stdout_bytes": 0},
        {"max_stderr_bytes": 0},
    ],
)
def test_invalid_command_records_are_rejected(tmp_path: Path, overrides: dict[str, Any]) -> None:
    values: dict[str, Any] = {
        "command_id": "run",
        "executable": PYTHON,
        "execution_class": CommandExecutionClass.RESTRICTED_WORKER,
        "trusted_repository_tooling": True,
    }
    values.update(overrides)
    with pytest.raises(CommandConfigurationError):
        ApprovedCommand(**values)


def test_restricted_worker_requires_explicit_owner_trust(tmp_path: Path) -> None:
    with pytest.raises(CommandConfigurationError):
        _python_command(script="pass", trusted_repository_tooling=False)


@pytest.mark.parametrize("name", ["sendmail", "mail", "msmtp", "exim", "mailx"])
def test_mail_delivery_executables_are_rejected(tmp_path: Path, name: str) -> None:
    with pytest.raises(CommandConfigurationError):
        ApprovedCommand(
            command_id="deliver",
            executable=_fake_executable(tmp_path, name),
            execution_class=CommandExecutionClass.RESTRICTED_WORKER,
            trusted_repository_tooling=True,
            allow_network_executable=True,
        )


@pytest.mark.parametrize("name", ["curl", "wget"])
def test_network_executables_require_explicit_owner_opt_in(tmp_path: Path, name: str) -> None:
    executable = _fake_executable(tmp_path, name)
    with pytest.raises(CommandConfigurationError):
        ApprovedCommand(
            command_id="fetch",
            executable=executable,
            execution_class=CommandExecutionClass.RESTRICTED_WORKER,
            trusted_repository_tooling=True,
        )
    approved = ApprovedCommand(
        command_id="fetch",
        executable=executable,
        execution_class=CommandExecutionClass.RESTRICTED_WORKER,
        trusted_repository_tooling=True,
        allow_network_executable=True,
    )
    assert approved.allow_network_executable is True


# ---------------------------------------------------------------------------
# Invocation behavior.
# ---------------------------------------------------------------------------


async def test_unknown_command_id_is_denied_without_running(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [_python_command(script="import pathlib; pathlib.Path('ran.txt').write_text('x')")],
    )

    observation = await _invoke(tool, {"command_id": "not-approved"})

    assert observation.status is CommandObservationStatus.DENIED
    assert observation.denial is not None
    assert observation.denial.code is CommandDenialCode.UNKNOWN_COMMAND
    assert not (tmp_path / "ran.txt").exists()


@pytest.mark.parametrize("cwd", ["../escape", "/tmp", "a/../b", "a\\b", "C:\\temp"])
async def test_cwd_traversal_and_alias_paths_are_denied(tmp_path: Path, cwd: str) -> None:
    root = _root(tmp_path)
    tool = build_command_tool(root, [_python_command(script="print('ok')")])

    observation = await _invoke(tool, {"command_id": "run", "cwd": cwd})

    assert observation.status is CommandObservationStatus.DENIED
    assert observation.denial is not None
    assert observation.denial.code is CommandDenialCode.CWD_REJECTED


async def test_cwd_symlink_and_non_directory_are_denied(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside-dir"
    outside.mkdir()
    try:
        root = _root(tmp_path)
        (tmp_path / "file.txt").write_text("not a directory\n", encoding="utf-8")
        os.symlink(outside, tmp_path / "linked")
        tool = build_command_tool(root, [_python_command(script="print('ok')")])

        for cwd in ("linked", "file.txt"):
            observation = await _invoke(tool, {"command_id": "run", "cwd": cwd})
            assert observation.status is CommandObservationStatus.DENIED
            assert observation.denial is not None
            assert observation.denial.code is CommandDenialCode.CWD_REJECTED
    finally:
        outside.rmdir()


async def test_approved_cwd_runs_inside_workspace_subdirectory(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (tmp_path / "nested" / "here.txt").write_text("nested\n", encoding="utf-8")
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [
            _python_command(
                script=(
                    "import pathlib; "
                    "print(pathlib.Path('here.txt').read_text().strip()); "
                    "pathlib.Path('made.txt').write_text('new')"
                )
            )
        ],
    )

    observation = await _invoke(tool, {"command_id": "run", "cwd": "nested"})

    assert observation.status is CommandObservationStatus.SUCCEEDED
    assert observation.stdout.strip() == "nested"
    assert (nested / "made.txt").read_text(encoding="utf-8") == "new"
    assert observation.changed_files == ("nested/made.txt",)


async def test_extra_arguments_are_literal_and_never_shell_expanded(tmp_path: Path) -> None:
    root = _root(tmp_path)
    script = "import sys; print('|'.join(sys.argv[1:]))"
    command = _python_command(
        script=script,
        extra_arg_patterns=(r"^[ -~]{1,120}$",),
    )
    tool = build_command_tool(root, [command])
    payload = ["; echo INJECTED", "$(echo INJECTED)", "`echo INJECTED`"]

    observation = await _invoke(tool, {"command_id": "run", "extra_args": payload})

    assert observation.status is CommandObservationStatus.SUCCEEDED
    assert observation.stdout.strip() == "|".join(payload)
    assert build_command_argv(command, payload) == (PYTHON, "-c", script, *payload)


async def test_extra_arguments_must_match_patterns(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = _python_command(
        script="import pathlib; pathlib.Path('ran.txt').write_text('x')",
        extra_arg_patterns=(r"^[a-z0-9._-]{1,32}$",),
    )
    tool = build_command_tool(root, [command])

    rejected = await _invoke(tool, {"command_id": "run", "extra_args": ["bad;arg"]})
    assert rejected.status is CommandObservationStatus.DENIED
    assert rejected.denial is not None
    assert rejected.denial.code is CommandDenialCode.EXTRA_ARGUMENT_REJECTED
    assert not (tmp_path / "ran.txt").exists()

    no_args_allowed = build_command_tool(root, [_python_command(script="print('ok')")])
    denied = await _invoke(no_args_allowed, {"command_id": "run", "extra_args": ["extra"]})
    assert denied.denial is not None
    assert denied.denial.code is CommandDenialCode.EXTRA_ARGUMENT_REJECTED


async def test_environment_allowlist_strips_all_other_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("YANTRA_ALLOWED_TEST", "visible-value")
    monkeypatch.setenv("YANTRA_SECRET_TEST", "seeded-secret-value")
    root = _root(tmp_path)
    script = (
        "import os; "
        "print(os.environ.get('YANTRA_ALLOWED_TEST')); "
        "print(os.environ.get('YANTRA_SECRET_TEST'))"
    )
    command = _python_command(script=script, env_allowlist=("YANTRA_ALLOWED_TEST",))
    tool = build_command_tool(root, [command])

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.status is CommandObservationStatus.SUCCEEDED
    assert observation.stdout.splitlines() == ["visible-value", "None"]
    assert "seeded-secret-value" not in observation.stdout


async def test_nonzero_exit_code_yields_failed_status(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [
            _python_command(
                script="import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"
            )
        ],
    )

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.status is CommandObservationStatus.FAILED
    assert observation.exit_code == 7
    assert observation.stdout.strip() == "out"
    assert observation.stderr.strip() == "err"
    assert observation.denial is None


async def test_timeout_kills_direct_child_and_reports_timeout(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [
            _python_command(
                script="import time; time.sleep(30)",
                timeout_seconds=0.25,
            )
        ],
    )

    started = time.monotonic()
    observation = await _invoke(tool, {"command_id": "run"})
    elapsed = time.monotonic() - started

    assert observation.status is CommandObservationStatus.TIMED_OUT
    assert observation.cleanup_confirmed is True
    assert observation.duration_seconds >= 0.2
    assert elapsed < 5.0


async def test_output_is_bounded_and_truncation_is_flagged(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [
            _python_command(
                script=("import sys; sys.stdout.write('a' * 5000); sys.stderr.write('b' * 5000)"),
                max_stdout_bytes=64,
                max_stderr_bytes=32,
            )
        ],
    )

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.status is CommandObservationStatus.SUCCEEDED
    assert observation.stdout == "a" * 64
    assert observation.stderr == "b" * 32
    assert observation.stdout_truncated is True
    assert observation.stderr_truncated is True


async def test_changed_files_are_reported_from_workspace_digests(tmp_path: Path) -> None:
    (tmp_path / "old.txt").write_text("before\n", encoding="utf-8")
    (tmp_path / "same.txt").write_text("same\n", encoding="utf-8")
    root = _root(tmp_path)
    tool = build_command_tool(
        root,
        [
            _python_command(
                script=(
                    "import pathlib; "
                    "pathlib.Path('old.txt').write_text('after\\n'); "
                    "pathlib.Path('new.txt').write_text('created\\n')"
                )
            )
        ],
    )

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.status is CommandObservationStatus.SUCCEEDED
    assert observation.changed_files == ("new.txt", "old.txt")
    assert observation.changed_files_complete is True
    assert "same.txt" not in observation.changed_files


async def test_optional_artifact_port_supplies_bounded_refs(tmp_path: Path) -> None:
    root = _root(tmp_path)

    class Port:
        def __init__(self) -> None:
            self.calls: list[tuple[str, CommandObservationStatus, int | None, tuple[str, ...]]] = []

        def record_command_result(
            self,
            *,
            command_id: str,
            status: CommandObservationStatus,
            exit_code: int | None,
            changed_files: tuple[str, ...],
        ) -> tuple[str, ...]:
            self.calls.append((command_id, status, exit_code, changed_files))
            return ("artifact://command/1",)

    port = Port()
    tool = build_command_tool(
        root,
        [_python_command(script="print('artifact')")],
        artifact_port=port,
    )

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.artifact_refs == ("artifact://command/1",)
    assert port.calls == [("run", CommandObservationStatus.SUCCEEDED, 0, ())]


async def test_missing_executable_fails_closed_on_startup(tmp_path: Path) -> None:
    root = _root(tmp_path)
    missing = _fake_executable(tmp_path, "definitely-not-a-real-executable")
    command = ApprovedCommand(
        command_id="missing",
        executable=missing,
        execution_class=CommandExecutionClass.RESTRICTED_WORKER,
        trusted_repository_tooling=True,
    )
    tool = build_command_tool(root, [command])

    observation = await _invoke(tool, {"command_id": "missing"})

    assert observation.status is CommandObservationStatus.DENIED
    assert observation.denial is not None
    assert observation.denial.code is CommandDenialCode.STARTUP_FAILED


# ---------------------------------------------------------------------------
# Isolation class handling.
# ---------------------------------------------------------------------------


async def test_isolated_code_is_denied_without_verified_isolation(tmp_path: Path) -> None:
    root = _root(tmp_path)
    command = _python_command(
        script="import pathlib; pathlib.Path('ran.txt').write_text('x')",
        execution_class=CommandExecutionClass.ISOLATED_CODE,
        trusted_repository_tooling=False,
    )

    without_host = build_command_tool(root, [command])
    denied = await _invoke(without_host, {"command_id": "run"})
    assert denied.status is CommandObservationStatus.DENIED
    assert denied.denial is not None
    assert denied.denial.code is CommandDenialCode.ISOLATION_NOT_ADMITTED
    assert not (tmp_path / "ran.txt").exists()

    idle_host = TrustedIsolationHost(platform=IsolationPlatform.MACOS)
    idle_tool = build_command_tool(root, [command], isolation_host=idle_host)
    idle_denied = await _invoke(idle_tool, {"command_id": "run"})
    assert idle_denied.denial is not None
    assert idle_denied.denial.code is CommandDenialCode.ISOLATION_NOT_ADMITTED


async def test_isolated_code_never_falls_back_to_plain_subprocess(tmp_path: Path) -> None:
    root = _root(tmp_path)
    host = TrustedIsolationHost(platform=IsolationPlatform.MACOS)
    capability = host.record_capability(
        backend=IsolationBackend.VIRTUAL_MACHINE,
        backend_instance_id=uuid4(),
        workspace=WorkspaceBinding.from_root(root),
        controls=tuple(IsolationControl),
        evidence_sha256="a" * 64,
        status=CapabilityStatus.VERIFIED,
    )
    host.activate(capability.capability_id)
    command = _python_command(
        script="import pathlib; pathlib.Path('ran.txt').write_text('x')",
        execution_class=CommandExecutionClass.ISOLATED_CODE,
        trusted_repository_tooling=False,
    )
    tool = build_command_tool(root, [command], isolation_host=host)

    observation = await _invoke(tool, {"command_id": "run"})

    assert observation.status is CommandObservationStatus.DENIED
    assert observation.denial is not None
    assert observation.denial.code is CommandDenialCode.ISOLATION_UNAVAILABLE
    assert not (tmp_path / "ran.txt").exists()


# ---------------------------------------------------------------------------
# Approval preview shows the exact argv and cwd.
# ---------------------------------------------------------------------------


class _SequenceProvider:
    provider_id = "command-tools-test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self, calls: Sequence[ToolCall]) -> None:
        self.calls = calls
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        observed = any(message.role == MessageRole.TOOL for message in request.messages)
        message = (
            Message(role=MessageRole.ASSISTANT, content=(TextContent(text="done"),))
            if observed
            else Message(role=MessageRole.ASSISTANT, tool_calls=tuple(self.calls))
        )
        return ModelResponse(
            request_id=request.request_id,
            provider_id=self.provider_id,
            model_id=request.model_id,
            message=message,
            finish_reason=FinishReason.STOP if observed else FinishReason.TOOL_CALLS,
        )


class _RecordingApprovalProvider:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED,
            authorization_sha256=request.authorization_sha256,
        )


async def test_approval_preview_shows_exact_argv_and_cwd(tmp_path: Path) -> None:
    nested = tmp_path / "sub"
    nested.mkdir()
    root = _root(tmp_path)
    command = _python_command(script="print('approved')")
    registry = ToolRegistry()
    registered = register_command_tool(registry, root, [command])

    def principal() -> Principal:
        return Principal(
            owner_id=OWNER,
            tenant_id=uuid4(),
            instance_id=uuid4(),
            channel="local",
            policy_ref="local:none",
            trust_level=TrustLevel.STANDARD,
        )

    providers = ProviderRegistry()
    provider = _SequenceProvider(
        (
            ToolCall(
                call_id="call-1",
                name=RUN_COMMAND_TOOL_NAME,
                arguments={"command_id": "run", "cwd": "sub"},
            ),
        )
    )
    providers.register(provider, is_local=True)
    approvals = _RecordingApprovalProvider()
    engine = AgentExecutionEngine(
        ModelGateway(providers),
        registry,
        principal=principal(),
        approval_provider=approvals,
    )
    config = AgentRunConfig(
        model="command-tools-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=5,
        tool_names=(RUN_COMMAND_TOOL_NAME,),
        permission_context=PolicyContext(
            granted_scopes=frozenset({WORKSPACE_COMMAND_SCOPE}),
            approval_required_scopes=frozenset({WORKSPACE_COMMAND_SCOPE}),
        ),
        allow_legacy_unscoped_tools=False,
    )

    result = await engine.run(config)

    assert len(approvals.requests) == 1
    request = approvals.requests[0]
    assert request.preview is not None
    rendered = {argument.name: argument.value for argument in request.preview.arguments}
    assert rendered["command_id"] == "run"
    assert rendered["cwd"] == "sub"
    assert json.loads(rendered["argv"]) == [PYTHON, "-c", "print('approved')"]
    # The side-effect preview never reaches the model-facing observation.
    assert "argv" not in json.dumps(result.tool_results[0].result)
    assert result.tool_results[0].is_error is False
    observation = cast(dict[str, Any], result.tool_results[0].result)
    assert observation["status"] == CommandObservationStatus.SUCCEEDED.value
    assert observation["exit_code"] == 0
    # The registered definition is the one that ran.
    assert registered.name == RUN_COMMAND_TOOL_NAME
    assert request.tool_name == RUN_COMMAND_TOOL_NAME

    # Composing directly also renders the exact argv from validated input.
    validated = registered.validate_input({"command_id": "run", "cwd": "sub"})
    preview = compose_approval_preview(
        definition=registered,
        validated_arguments=validated,
        invocation_id=uuid4(),
        arguments_sha256="b" * 64,
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    direct = {argument.name: argument.value for argument in preview.arguments}
    assert json.loads(direct["argv"]) == [PYTHON, "-c", "print('approved')"]
    assert direct["cwd"] == "sub"
