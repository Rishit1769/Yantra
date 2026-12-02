"""Red-first tests for registered scoped workspace read tools.

Every fixture uses a temporary root. The tests assert only the controls this
module actually provides: host-owned root binding, relative-only input,
bounded normalized observations, bounded denials, and no registration or
filesystem activation at construction time.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities
from yantra.core.errors import ToolValidationError
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.tools import (
    PolicyContext,
    SideEffect,
    ToolDefinition,
    ToolExecutor,
    ToolRegistry,
    workspace,
)
from yantra.tools.workspace import WorkspaceLimits, WorkspaceRoot, WorkspaceUnsupportedError
from yantra.tools.workspace_tools import (
    MAX_BATCH_PATHS,
    READ_FILE_TOOL_NAME,
    READ_FILES_TOOL_NAME,
    WORKSPACE_READ_SCOPE,
    WorkspaceReadDenialCode,
    WorkspaceReadLimits,
    WorkspaceReadObservationStatus,
    WorkspaceToolConfigurationError,
    build_workspace_read_tools,
    effective_read_limits,
    register_workspace_read_tools,
)

OWNER = uuid4()
_READ_SCOPES = frozenset({WORKSPACE_READ_SCOPE})
_TABLE = b"first line\nsecond line\n"

requires_workspace_read = pytest.mark.skipif(
    not workspace.workspace_capabilities().safe_read,
    reason="host lacks the required workspace filesystem primitives",
)


# ---------------------------------------------------------------------------
# Harness.
# ---------------------------------------------------------------------------


class SequenceProvider:
    """Return scripted tool calls once, then a final text answer."""

    provider_id = "workspace-tools-test"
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


def principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=uuid4(),
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def workspace_limits(**overrides: object) -> WorkspaceLimits:
    values: dict[str, object] = {"lease_wait_seconds": 2.0}
    values.update(overrides)
    return WorkspaceLimits(**values)  # type: ignore[arg-type]


def root_for(path: Path, **limit_overrides: object) -> WorkspaceRoot:
    return WorkspaceRoot.open(path, owner_id=OWNER, limits=workspace_limits(**limit_overrides))


def config(
    names: tuple[str, ...],
    *,
    context: PolicyContext | None = None,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="workspace-tools-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=5,
        tool_names=names,
        permission_context=context,
        allow_legacy_unscoped_tools=False,
    )


def make_engine(provider: SequenceProvider, registry: ToolRegistry) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(ModelGateway(providers), registry, principal=principal())


def call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> ToolCall:
    return ToolCall(call_id=call_id, name=name, arguments=arguments)


def tool_named(tools: Sequence[ToolDefinition], name: str) -> ToolDefinition:
    for tool in tools:
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} was not built")


def as_mapping(value: object) -> dict[str, Any]:
    assert isinstance(value, dict)
    return value


def invoke(tool: ToolDefinition, arguments: dict[str, Any]) -> dict[str, Any]:
    """Run the registered handler through its declared input/output contract."""
    assert tool.executor is not None
    validated = tool.validate_input(arguments)
    output = tool.validate_output(tool.executor(validated))
    assert hasattr(output, "model_dump")
    return as_mapping(output.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Normal dispatch through the engine.
# ---------------------------------------------------------------------------


@requires_workspace_read
async def test_engine_delivers_bounded_typed_read(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_bytes(_TABLE)
    root = root_for(tmp_path)
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root)
    provider = SequenceProvider((call(READ_FILE_TOOL_NAME, {"relative_path": "notes.txt"}),))

    result = await make_engine(provider, registry).run(
        config((READ_FILE_TOOL_NAME,), context=PolicyContext(granted_scopes=_READ_SCOPES))
    )

    assert result.tool_results
    observation = result.tool_results[0]
    assert observation.is_error is False
    payload = as_mapping(observation.result)
    assert payload["status"] == WorkspaceReadObservationStatus.OK.value
    assert payload["denial"] is None
    file_observation = as_mapping(payload["file"])
    assert file_observation["relative_path"] == "notes.txt"
    assert file_observation["text"] == _TABLE.decode("utf-8")
    assert file_observation["sha256"] == hashlib.sha256(_TABLE).hexdigest()
    assert file_observation["byte_count"] == len(_TABLE)
    # The canonical root and the owner are host facts, not model observations.
    rendered = json.dumps(payload)
    assert str(tmp_path) not in rendered
    assert str(OWNER) not in rendered
    assert [schema.name for schema in provider.requests[0].tools] == [READ_FILE_TOOL_NAME]


@requires_workspace_read
def test_batch_read_returns_normalized_files(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "b.txt").write_text("beta\n", encoding="utf-8")
    tools = build_workspace_read_tools(root_for(tmp_path))
    batch = tool_named(tools, READ_FILES_TOOL_NAME)

    payload = invoke(batch, {"relative_paths": ["a.txt", "nested/b.txt"]})

    assert payload["status"] == WorkspaceReadObservationStatus.OK.value
    observations = [as_mapping(item) for item in payload["files"]]
    assert [item["relative_path"] for item in observations] == ["a.txt", "nested/b.txt"]
    assert [item["text"] for item in observations] == ["alpha\n", "beta\n"]


# ---------------------------------------------------------------------------
# Direct executor without an engine claim.
# ---------------------------------------------------------------------------


@requires_workspace_read
async def test_direct_executor_denies_without_existing_claim(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("secret content\n", encoding="utf-8")
    root = root_for(tmp_path)
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root)

    result = await ToolExecutor(registry).execute(
        call(READ_FILE_TOOL_NAME, {"relative_path": "notes.txt"})
    )

    assert result.is_error is True
    denial = as_mapping(result.result)
    assert denial["error_code"] == "tool_not_permitted"
    assert "secret content" not in json.dumps(denial)


# ---------------------------------------------------------------------------
# Denials.
# ---------------------------------------------------------------------------


@requires_workspace_read
@pytest.mark.parametrize(
    "relative_path",
    [
        "../escape.txt",
        "nested/../../escape.txt",
        "./notes.txt",
        "/etc/hosts",
        "\\\\server\\share\\notes.txt",
        "nested\\notes.txt",
        "C:\\temp\\notes.txt",
        "notes.txt\x00.txt",
    ],
)
def test_traversal_and_alias_paths_are_denied_without_root(
    tmp_path: Path, relative_path: str
) -> None:
    (tmp_path / "notes.txt").write_text("inside\n", encoding="utf-8")
    tool = tool_named(build_workspace_read_tools(root_for(tmp_path)), READ_FILE_TOOL_NAME)

    payload = invoke(tool, {"relative_path": relative_path})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert payload["file"] is None
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.PATH_REJECTED.value
    rendered = json.dumps(payload)
    assert str(tmp_path) not in rendered
    assert "inside" not in rendered


@requires_workspace_read
def test_empty_path_is_refused_by_the_declared_schema(tmp_path: Path) -> None:
    tool = tool_named(build_workspace_read_tools(root_for(tmp_path)), READ_FILE_TOOL_NAME)

    with pytest.raises(ToolValidationError):
        tool.validate_input({"relative_path": ""})


@requires_workspace_read
def test_symlink_target_is_denied(tmp_path: Path) -> None:
    (tmp_path / "target.txt").write_text("real content\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to("target.txt")
    tool = tool_named(build_workspace_read_tools(root_for(tmp_path)), READ_FILE_TOOL_NAME)

    payload = invoke(tool, {"relative_path": "link.txt"})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.SYMLINK_REJECTED.value
    assert "real content" not in json.dumps(payload)


@requires_workspace_read
def test_binary_content_is_denied(tmp_path: Path) -> None:
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02\xff\xfe")
    tool = tool_named(build_workspace_read_tools(root_for(tmp_path)), READ_FILE_TOOL_NAME)

    payload = invoke(tool, {"relative_path": "blob.bin"})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.NON_TEXT_CONTENT.value
    assert payload["file"] is None


@requires_workspace_read
def test_missing_file_is_denied(tmp_path: Path) -> None:
    tool = tool_named(build_workspace_read_tools(root_for(tmp_path)), READ_FILE_TOOL_NAME)

    payload = invoke(tool, {"relative_path": "absent.txt"})

    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.NOT_FOUND.value


@requires_workspace_read
def test_oversized_text_is_denied_by_the_configured_limit(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("x" * 4096, encoding="utf-8")
    limits = WorkspaceReadLimits(max_file_bytes=1024, max_total_bytes=2048, max_output_bytes=8192)
    tool = tool_named(
        build_workspace_read_tools(root_for(tmp_path), limits=limits), READ_FILE_TOOL_NAME
    )

    payload = invoke(tool, {"relative_path": "big.txt"})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.LIMIT_EXCEEDED.value
    assert "xxxx" not in json.dumps(payload)


@requires_workspace_read
def test_output_ceiling_denies_text_that_would_exceed_it(tmp_path: Path) -> None:
    # The file fits the byte cap, but JSON escaping pushes the delivered
    # observation past the declared output ceiling.
    (tmp_path / "quotes.txt").write_text('"' * 60, encoding="utf-8")
    limits = WorkspaceReadLimits(max_file_bytes=64, max_total_bytes=64, max_output_bytes=128)
    tool = tool_named(
        build_workspace_read_tools(root_for(tmp_path), limits=limits), READ_FILE_TOOL_NAME
    )

    payload = invoke(tool, {"relative_path": "quotes.txt"})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.LIMIT_EXCEEDED.value


@requires_workspace_read
def test_batch_over_file_limit_is_denied_without_partial_content(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta\n", encoding="utf-8")
    limits = WorkspaceReadLimits(
        max_file_bytes=1024, max_files=1, max_total_bytes=2048, max_output_bytes=8192
    )
    tool = tool_named(
        build_workspace_read_tools(root_for(tmp_path), limits=limits), READ_FILES_TOOL_NAME
    )

    payload = invoke(tool, {"relative_paths": ["a.txt", "b.txt"]})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.LIMIT_EXCEEDED.value
    assert payload["files"] == []


@requires_workspace_read
def test_unsupported_host_primitives_fail_closed(tmp_path: Path) -> None:
    class UnsupportedRoot(WorkspaceRoot):
        def _require(self, *, need: str) -> None:
            raise WorkspaceUnsupportedError("verified primitives are unavailable")

    root = UnsupportedRoot.open(tmp_path, owner_id=OWNER, limits=workspace_limits())
    tool = tool_named(build_workspace_read_tools(root), READ_FILE_TOOL_NAME)

    payload = invoke(tool, {"relative_path": "notes.txt"})

    assert payload["status"] == WorkspaceReadObservationStatus.DENIED.value
    assert as_mapping(payload["denial"])["code"] == WorkspaceReadDenialCode.UNSUPPORTED.value
    assert str(tmp_path) not in json.dumps(payload)


# ---------------------------------------------------------------------------
# Policy ceiling.
# ---------------------------------------------------------------------------


@requires_workspace_read
async def test_missing_scope_denies_before_the_handler_runs(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("guarded content\n", encoding="utf-8")
    root = root_for(tmp_path)
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root)
    provider = SequenceProvider((call(READ_FILE_TOOL_NAME, {"relative_path": "notes.txt"}),))

    result = await make_engine(provider, registry).run(
        config((READ_FILE_TOOL_NAME,), context=PolicyContext())
    )

    denial = as_mapping(result.tool_results[0].result)
    assert result.tool_results[0].is_error is True
    assert denial["error_code"] == "tool_not_permitted"
    assert provider.requests[0].tools == ()
    assert "guarded content" not in json.dumps(denial)


# ---------------------------------------------------------------------------
# Registered surface and construction behavior.
# ---------------------------------------------------------------------------


@requires_workspace_read
def test_only_read_tools_are_exposed_and_no_root_is_selectable(tmp_path: Path) -> None:
    tools = build_workspace_read_tools(root_for(tmp_path))

    assert [tool.name for tool in tools] == [READ_FILE_TOOL_NAME, READ_FILES_TOOL_NAME]
    for tool in tools:
        assert tool.side_effect is SideEffect.READ_ONLY
        assert tool.permission_scopes == _READ_SCOPES
        assert tool.max_output_bytes == WorkspaceReadLimits().max_output_bytes
        schema = tool.input_model.model_json_schema()
        assert set(schema["properties"]) in ({"relative_path"}, {"relative_paths"})
        rendered = json.dumps(schema)
        assert str(tmp_path) not in rendered
        assert str(OWNER) not in rendered


@requires_workspace_read
def test_building_tools_does_not_activate_or_register(tmp_path: Path) -> None:
    registry = ToolRegistry()

    build_workspace_read_tools(root_for(tmp_path))

    assert registry.list() == ()
    register_workspace_read_tools(registry, root_for(tmp_path))
    assert [tool.name for tool in registry.list()] == [
        READ_FILE_TOOL_NAME,
        READ_FILES_TOOL_NAME,
    ]


@requires_workspace_read
def test_effective_limits_intersect_workspace_and_tool_ceilings(tmp_path: Path) -> None:
    root = root_for(tmp_path, max_read_bytes=2048, max_batch_files=3, max_batch_total_bytes=4096)
    effective = effective_read_limits(root, WorkspaceReadLimits())

    assert effective.max_file_bytes == 2048
    assert effective.max_files == 3
    assert effective.max_total_bytes == 4096
    assert effective.max_output_bytes == WorkspaceReadLimits().max_output_bytes


def test_batch_ceiling_never_exceeds_the_declared_schema(tmp_path: Path) -> None:
    root = root_for(tmp_path, max_batch_files=10_000)
    effective = effective_read_limits(
        root,
        WorkspaceReadLimits(
            max_file_bytes=1024,
            max_files=10_000,
            max_total_bytes=4096,
            max_output_bytes=8192,
        ),
    )

    assert effective.max_files == MAX_BATCH_PATHS


def test_incoherent_or_zero_limits_are_rejected() -> None:
    with pytest.raises(WorkspaceToolConfigurationError):
        WorkspaceReadLimits(max_files=0)
    with pytest.raises(WorkspaceToolConfigurationError):
        WorkspaceReadLimits(max_file_bytes=2048, max_total_bytes=1024)
    with pytest.raises(WorkspaceToolConfigurationError):
        WorkspaceReadLimits(max_total_bytes=4096, max_output_bytes=2048)


def test_builder_rejects_a_non_root_object(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        build_workspace_read_tools(str(tmp_path))  # type: ignore[arg-type]


@requires_workspace_read
async def test_foreign_principal_cannot_advertise_or_dispatch_workspace_read(
    tmp_path: Path,
) -> None:
    (tmp_path / "notes.txt").write_bytes(_TABLE)
    registry = ToolRegistry()
    register_workspace_read_tools(registry, root_for(tmp_path))
    provider = SequenceProvider((call(READ_FILE_TOOL_NAME, {"relative_path": "notes.txt"}),))
    foreign = principal().model_copy(update={"owner_id": uuid4()})

    result = await make_engine(provider, registry).run(
        config((READ_FILE_TOOL_NAME,), context=PolicyContext(granted_scopes=_READ_SCOPES)),
        principal=foreign,
    )

    assert not provider.requests[0].tools
    assert result.tool_results[0].is_error
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
