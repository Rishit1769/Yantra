"""Versioned tool metadata and bounded typed invocation (YANTRA v1.0.0 F05).

Covers immutable definition versions, registry version resolution, the
provider-facing schema subset, and input/output byte ceilings enforced before
dispatch and before a result is reported as success.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, Field, ValidationError

from yantra.core.errors import ToolNotFoundError
from yantra.core.messages import ToolCall
from yantra.tools import (
    PolicyDecision,
    PolicyEffect,
    PolicyReason,
    SideEffect,
    SubprocessExecutionBoundary,
    ToolDefinition,
    ToolExecutionBoundaryMode,
    ToolExecutor,
    ToolRegistry,
)
from yantra.tools.execution import ExecutionAuthorizationAuthority, canonical_json_digest
from yantra.tools.executor import _EngineToolExecutor


class TextInput(BaseModel):
    text: str = Field(min_length=1)


class TextOutput(BaseModel):
    text: str


class ConcatInput(BaseModel):
    left: str
    right: str


class ConcatOutput(BaseModel):
    value: str


def echo_definition(*, name: str = "demo.bounded", handler=None, **metadata: Any) -> ToolDefinition:
    if handler is None:

        def handler(arguments: TextInput) -> TextOutput:
            return TextOutput(text=arguments.text)

    metadata.setdefault("description", "Bounded typed echo")
    return ToolDefinition(
        name=name,
        input_model=TextInput,
        output_model=TextOutput,
        executor=handler,
        side_effect=SideEffect.READ_ONLY,
        **metadata,
    )


def concat_worker_definition(**metadata: Any) -> ToolDefinition:
    return ToolDefinition(
        name="worker.bounded_concat",
        input_model=ConcatInput,
        output_model=ConcatOutput,
        execution_boundary=ToolExecutionBoundaryMode.SUBPROCESS,
        worker_handler_id="yantra.demo.concat",
        permission_scopes=frozenset({"demo.concat"}),
        **metadata,
    )


def allow_decision() -> PolicyDecision:
    return PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)


async def run_authorized(
    definition: ToolDefinition,
    arguments: dict[str, Any],
    *,
    boundary: SubprocessExecutionBoundary | None = None,
    expected_version: int | None = None,
) -> Any:
    registry = ToolRegistry()
    registry.register(definition)
    authority = ExecutionAuthorizationAuthority()
    executor = _EngineToolExecutor(
        registry, authority._verifier_key(), subprocess_boundary=boundary
    )
    call = ToolCall(call_id="bounded-call", name=definition.name, arguments=arguments)
    decision = allow_decision()
    token = authority.issue(
        run_id=uuid4(),
        call_id=call.call_id,
        definition=definition,
        arguments_sha256=canonical_json_digest(arguments),
        decision=decision,
        approval_granted=False,
    )
    result = await executor.execute(
        call,
        authorization=decision,
        execution_authorization=token,
        run_id=token.run_id,
        expected_definition=definition,
        expected_version=expected_version,
        timeout_seconds=2.0,
    )
    return result, executor


def test_tool_definition_declares_immutable_version_and_bounds() -> None:
    definition = echo_definition(name="demo.metadata")

    assert definition.version == 1
    assert definition.max_input_bytes == 64 * 1024
    assert definition.max_output_bytes == 64 * 1024

    with pytest.raises(ValidationError):
        echo_definition(name="demo.zero", version=0)
    with pytest.raises(ValidationError):
        echo_definition(name="demo.low_input", max_input_bytes=0)
    with pytest.raises(ValidationError):
        echo_definition(name="demo.low_output", max_output_bytes=0)
    with pytest.raises(ValidationError):
        definition.version = 2  # pyright: ignore[reportAttributeAccessIssue]


def test_registry_keeps_old_lookup_and_resolves_exact_version() -> None:
    definition = echo_definition(name="demo.versioned", version=3)
    registry = ToolRegistry()
    registry.register(definition)

    assert registry.get("demo.versioned") is definition
    assert registry.get("demo.versioned", version=3) is definition

    with pytest.raises(ToolNotFoundError) as mismatch:
        registry.get("demo.versioned", version=2)
    assert "version 2" in str(mismatch.value)
    assert "text" not in str(mismatch.value)

    with pytest.raises(ToolNotFoundError):
        registry.get("demo.absent", version=1)


def test_provider_export_selects_subset_and_excludes_metadata() -> None:
    registry = ToolRegistry()
    alpha = echo_definition(
        name="demo.alpha",
        version=4,
        description="Alpha capability",
        timeout_seconds=5.0,
        max_input_bytes=2048,
        max_output_bytes=4096,
        permission_scopes=frozenset({"demo:read"}),
        risk_level="high",
    )
    beta = echo_definition(name="demo.beta", description="Beta capability")
    gamma = echo_definition(name="demo.gamma", description="Gamma capability")
    for definition in (alpha, beta, gamma):
        registry.register(definition)

    exported = registry.export_provider_schemas(names=["demo.gamma", "demo.alpha"])

    assert [schema.name for schema in exported] == ["demo.alpha", "demo.gamma"]
    assert [schema.description for schema in exported] == ["Alpha capability", "Gamma capability"]
    blob = "".join(schema.model_dump_json() for schema in exported)
    for leaked in (
        "version",
        "timeout_seconds",
        "max_input_bytes",
        "max_output_bytes",
        "permission_scopes",
        "risk_level",
        "side_effect",
        "executor",
        "worker_handler_id",
    ):
        assert leaked not in blob
    assert "demo.beta" not in blob
    for schema in exported:
        assert set(schema.model_dump()) == {"name", "description", "parameters"}

    assert [schema.name for schema in registry.export_provider_schemas()] == [
        "demo.alpha",
        "demo.beta",
        "demo.gamma",
    ]
    assert [schema.name for schema in registry.export_provider_schemas(names=())] == []

    with pytest.raises(ToolNotFoundError):
        registry.export_provider_schemas(names=["demo.missing"])


@pytest.mark.asyncio
async def test_oversized_input_is_rejected_before_handler_entry() -> None:
    calls: list[str] = []

    def handler(arguments: TextInput) -> TextOutput:
        calls.append(arguments.text)
        return TextOutput(text=arguments.text)

    definition = echo_definition(name="demo.input_bound", handler=handler, max_input_bytes=64)
    result, _executor = await run_authorized(definition, {"text": "x" * 512})

    assert result.is_error
    assert result.result["error_code"] == "tool_input_too_large"
    assert calls == []
    assert "x" * 16 not in str(result.result)


@pytest.mark.asyncio
async def test_input_within_bound_reaches_handler() -> None:
    calls: list[str] = []

    def handler(arguments: TextInput) -> TextOutput:
        calls.append(arguments.text)
        return TextOutput(text=arguments.text)

    definition = echo_definition(name="demo.input_ok", handler=handler, max_input_bytes=256)
    result, _executor = await run_authorized(definition, {"text": "ok"})

    assert result.is_error is False
    assert result.result == {"text": "ok"}
    assert calls == ["ok"]


@pytest.mark.asyncio
async def test_oversized_input_is_rejected_even_when_schema_ignores_extra_fields() -> None:
    definition = echo_definition(max_input_bytes=128)
    result, _executor = await run_authorized(definition, {"text": "ok", "ignored": "x" * 512})

    assert result.is_error
    assert result.result["error_code"] == "tool_input_too_large"


@pytest.mark.asyncio
async def test_oversized_output_is_a_failure_not_a_success() -> None:
    def handler(arguments: TextInput) -> TextOutput:
        return TextOutput(text=arguments.text * 256)

    definition = echo_definition(name="demo.output_bound", handler=handler, max_output_bytes=64)
    result, _executor = await run_authorized(definition, {"text": "y"})

    assert result.is_error
    assert result.result["error_code"] == "tool_output_too_large"


@pytest.mark.asyncio
async def test_malformed_output_is_a_failure() -> None:
    def wrong_fields(arguments: TextInput) -> dict[str, Any]:
        del arguments
        return {"unexpected": "value"}

    definition = echo_definition(name="demo.wrong_fields", handler=wrong_fields)
    result, _executor = await run_authorized(definition, {"text": "ok"})
    assert result.is_error
    assert result.result["error_code"] == "invalid_output"

    class NotJSONOutput:
        pass

    def not_json(arguments: TextInput) -> Any:
        del arguments
        return NotJSONOutput()

    loose = ToolDefinition(
        name="demo.not_json",
        input_model=TextInput,
        executor=not_json,
    )
    result, _executor = await run_authorized(loose, {"text": "ok"})
    assert result.is_error
    assert result.result["error_code"] == "invalid_output"


@pytest.mark.asyncio
async def test_version_mismatch_and_missing_dispatch_authority_fail_closed() -> None:
    calls: list[str] = []

    def handler(arguments: TextInput) -> TextOutput:
        calls.append(arguments.text)
        return TextOutput(text=arguments.text)

    definition = echo_definition(name="demo.version_guard", handler=handler)
    result, _executor = await run_authorized(
        definition, {"text": "ok"}, expected_version=definition.version + 1
    )
    assert result.is_error
    assert result.result["error_code"] == "tool_version_mismatch"
    assert calls == []

    registry = ToolRegistry()
    registry.register(definition)
    public = ToolExecutor(registry)
    call = ToolCall(call_id="public-call", name=definition.name, arguments={"text": "ok"})
    direct = await public.execute(call, authorization=allow_decision())
    assert direct.is_error
    assert direct.result["error_code"] == "tool_not_permitted"
    assert calls == []


@pytest.mark.asyncio
async def test_subprocess_output_bound_applies_to_worker_response() -> None:
    boundary = SubprocessExecutionBoundary()
    definition = concat_worker_definition(max_output_bytes=64)
    result, executor = await run_authorized(
        definition, {"left": "a" * 80, "right": "b" * 80}, boundary=boundary
    )

    assert result.is_error
    assert result.result["error_code"] == "tool_output_too_large"
    assert executor.subprocess_boundary.active_worker_count == 0


@pytest.mark.asyncio
async def test_subprocess_oversized_input_is_rejected_before_worker_dispatch() -> None:
    class CountingBoundary(SubprocessExecutionBoundary):
        calls = 0

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return await super().execute(*args, **kwargs)

    boundary = CountingBoundary()
    definition = concat_worker_definition(max_input_bytes=64)
    result, _executor = await run_authorized(
        definition, {"left": "a" * 80, "right": "b" * 80}, boundary=boundary
    )

    assert result.is_error
    assert result.result["error_code"] == "tool_input_too_large"
    assert boundary.calls == 0
    assert boundary.active_worker_count == 0
