"""Focused engine regressions: a lapsed pinned skill contribution cannot dispatch.

Every skill package, registry, tool and provider is in memory. No network,
filesystem substitution, persistence, journal backend or provider credential is
exercised. Windows parity is not claimed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import BaseModel

from yantra.core.contracts import ProviderCapabilities
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.core.states import RunState
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig
from yantra.skills.manifest import SCHEMA_VERSION, SkillError, parse_skill_manifest
from yantra.skills.package import load_skill_package
from yantra.skills.registry import (
    SkillPackageHolder,
    SkillPackageIndex,
    SkillRegistry,
    SkillReviewAuthority,
)
from yantra.skills.supplements import (
    PinnedSkillDispatchGuard,
    SkillResourceSelection,
    SkillSupplementInvalidError,
)
from yantra.tools import (
    ApprovalDecision,
    ApprovalStatus,
    ExecutionMode,
    PolicyContext,
    SideEffect,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.policy import PolicyDecision, PolicyEffect, PolicyReason

OWNER = UUID(int=1)
TENANT = UUID(int=2)
INSTANCE = UUID(int=3)
RUNTIME = "1.5.0"
WRITE_SCOPES = frozenset({"filesystem.write"})


class _AllowVerifier:
    def verify(self, request: Any) -> bool:
        return True


def _principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:skills",
        trust_level=TrustLevel.STANDARD,
    )


def _manifest(
    skill_id: str,
    version: str,
    *,
    tools: tuple[str, ...] = (),
    scopes: tuple[str, ...] = (),
    dependencies: tuple[dict[str, Any], ...] = (),
) -> tuple[dict[str, Any], dict[str, bytes]]:
    files = {"SKILL.md": b"# Skill\n\nUse the tool.\n"}
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": skill_id,
        "version": version,
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [],
        "requires_tools": list(tools),
        "requested_scopes": list(scopes),
        "dependencies": list(dependencies),
        "provenance": "local",
    }
    return document, files


def _package(**kwargs: Any) -> Any:
    document, files = _manifest(**kwargs)
    manifest = parse_skill_manifest(document)
    return load_skill_package(manifest, files, runtime_version=RUNTIME)


def _registry(*packages: Any) -> SkillRegistry:
    registry = SkillRegistry(verifier=_AllowVerifier())
    for package in packages:
        registry.import_candidate(_principal(), package)
        registry.approve(
            _principal(),
            SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills"),
            package.manifest.skill_id,
            package.manifest.version,
            expected_package_digest=package.package_digest,
        )
    return registry


def _revoke(registry: SkillRegistry, package: Any) -> None:
    registry.revoke(
        _principal(),
        SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills"),
        package.manifest.skill_id,
        package.manifest.version,
        expected_package_digest=package.package_digest,
    )


class _Host:
    """Mutable live authority observed by the guard providers."""

    def __init__(
        self,
        *,
        policy: PolicyContext | None = None,
        tools: frozenset[str] = frozenset(),
    ) -> None:
        self.policy = policy or PolicyContext()
        self.tools = tools
        self.policy_error: Exception | None = None

    def policy_provider(self) -> PolicyContext:
        if self.policy_error is not None:
            raise self.policy_error
        return self.policy

    def tools_provider(self) -> frozenset[str]:
        return self.tools


def _pin(registry: SkillRegistry, package: Any, host: _Host) -> SkillResourceSelection:
    manifest = package.manifest
    resolution = registry.resolve(
        _principal(),
        host.policy,
        manifest.skill_id,
        manifest.version,
        runtime_version=RUNTIME,
        available_tools=host.tools,
    )
    return SkillResourceSelection(
        skill_id=manifest.skill_id,
        version=manifest.version,
        package_digest=package.package_digest,
        manifest_digest=manifest.digest,
        resolution_digest=resolution.resolution_digest,
        paths=("SKILL.md",),
    )


def _guard(registry: SkillRegistry, host: _Host, *packages: Any) -> PinnedSkillDispatchGuard:
    return PinnedSkillDispatchGuard(
        registry=registry,
        principal=_principal(),
        selections=tuple(_pin(registry, package, host) for package in packages),
        runtime_version=RUNTIME,
        policy_provider=host.policy_provider,
        available_tools_provider=host.tools_provider,
    )


class Input(BaseModel):
    value: int


class Output(BaseModel):
    value: int


def _tool(
    name: str,
    handler: Callable[[Input], Output],
    *,
    scopes: frozenset[str] = frozenset(),
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        input_model=Input,
        output_model=Output,
        executor=handler,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=scopes,
        risk_level=ToolRiskLevel.LOW,
        side_effect=SideEffect.READ_ONLY,
    )


class SequenceProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(
        self,
        factories: Sequence[Callable[[ModelRequest], ModelResponse | Exception]],
    ) -> None:
        self.factories = list(factories)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        outcome = self.factories.pop(0)(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _tool_response(request: ModelRequest, calls: tuple[ToolCall, ...]) -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="test",
        model_id=request.model_id,
        message=Message(role=MessageRole.ASSISTANT, tool_calls=calls),
        finish_reason=FinishReason.TOOL_CALLS,
    )


def _text_response(request: ModelRequest, text: str = "done") -> ModelResponse:
    return ModelResponse(
        request_id=request.request_id,
        provider_id="test",
        model_id=request.model_id,
        message=Message(role=MessageRole.ASSISTANT, content=(TextContent(text=text),)),
        finish_reason=FinishReason.STOP,
    )


def _config(
    names: tuple[str, ...],
    *,
    context: PolicyContext | None = None,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=3,
        tool_names=names,
        permission_context=context,
    )


def _engine(
    provider: SequenceProvider,
    registry: ToolRegistry,
    guard: object | None,
    *,
    approval_provider: object | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        registry,
        principal=_principal(),
        approval_provider=approval_provider,  # pyright: ignore[reportArgumentType]
        skill_contribution_guard=guard,  # pyright: ignore[reportArgumentType]
    )


def _call(name: str, call_id: str = "call-1") -> ToolCall:
    return ToolCall(call_id=call_id, name=name, arguments={"value": 7})


def _payload(item: Any) -> dict[str, Any]:
    """Narrow a tool result payload for assertions; it is a JSON value."""
    return cast("dict[str, Any]", item.result)


class _RevokingApprovalProvider:
    """Approves, but revokes the pinned skill while the engine waits."""

    def __init__(self, registry: SkillRegistry, package: Any) -> None:
        self.registry = registry
        self.package = package
        self.calls = 0

    async def request_approval(self, request: Any) -> ApprovalDecision:
        self.calls += 1
        _revoke(self.registry, self.package)
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED,
            authorization_sha256=request.authorization_sha256,
        )


# ---------------------------------------------------------------------------
# Revocation before dispatch.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_revoked_during_model_call_prevents_dependent_handler() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    skills = _registry(package)
    host = _Host(tools=frozenset({"demo.echo"}))
    guard = _guard(skills, host, package)

    def revoke_then_call(request: ModelRequest) -> ModelResponse:
        _revoke(skills, package)
        return _tool_response(request, (_call("demo.echo"),))

    provider = SequenceProvider([revoke_then_call, _text_response])
    result = await _engine(provider, tools, guard).run(_config(("demo.echo",)))

    assert invoked == []
    assert result.state == RunState.COMPLETED
    assert result.tool_results and result.tool_results[0].is_error
    assert _payload(result.tool_results[0])["error_code"] == "tool_not_permitted"
    assert _payload(result.tool_results[0])["policy_reason"] == PolicyReason.POLICY_RESTRICTED.value


@pytest.mark.asyncio
async def test_skill_guard_is_rechecked_before_unbound_dispatch_claim() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    class LateDenialGuard:
        calls = 0

        def authorize_dispatch(
            self, *, principal: Principal, tool_name: str
        ) -> PolicyDecision | None:
            self.calls += 1
            if self.calls < 4:
                return None
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.POLICY_RESTRICTED)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    provider = SequenceProvider(
        [lambda request: _tool_response(request, (_call("demo.echo"),)), _text_response]
    )
    result = await _engine(provider, tools, LateDenialGuard()).run(_config(("demo.echo",)))

    assert invoked == []
    assert _payload(result.tool_results[0])["error_code"] == "tool_authorization_stale"


@pytest.mark.asyncio
async def test_revoked_during_approval_wait_prevents_dispatch() -> None:
    invoked: list[int] = []

    def write(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.write", write, scopes=WRITE_SCOPES))
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.write",))
    skills = _registry(package)
    host = _Host(
        policy=PolicyContext(granted_scopes=WRITE_SCOPES),
        tools=frozenset({"demo.write"}),
    )
    guard = _guard(skills, host, package)
    approval = _RevokingApprovalProvider(skills, package)
    context = PolicyContext(
        granted_scopes=WRITE_SCOPES,
        approval_required_scopes=WRITE_SCOPES,
    )
    provider = SequenceProvider(
        [
            lambda request: _tool_response(request, (_call("demo.write"),)),
            _text_response,
        ]
    )
    result = await _engine(provider, tools, guard, approval_provider=approval).run(
        _config(("demo.write",), context=context)
    )

    assert approval.calls == 1
    assert invoked == []
    failure = result.tool_results[0]
    assert failure.is_error
    assert _payload(failure)["error_code"] == "tool_approval_mismatched"
    assert "approval no longer matches" in str(_payload(failure)["message"])


@pytest.mark.asyncio
async def test_pinned_dependency_revocation_denies_the_root_contribution() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    dependency = _package(skill_id="delta", version="1.0.0")
    root = _package(
        skill_id="alpha",
        version="1.0.0",
        tools=("demo.echo",),
        dependencies=({"skill_id": "delta", "version": "1.0.0"},),
    )
    skills = _registry(root, dependency)
    host = _Host(tools=frozenset({"demo.echo"}))
    guard = _guard(skills, host, root)
    assert guard.contributed_tools == frozenset({"demo.echo"})

    def revoke_dependency_then_call(request: ModelRequest) -> ModelResponse:
        _revoke(skills, dependency)
        return _tool_response(request, (_call("demo.echo"),))

    provider = SequenceProvider([revoke_dependency_then_call, _text_response])
    result = await _engine(provider, tools, guard).run(_config(("demo.echo",)))

    assert invoked == []
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"


# ---------------------------------------------------------------------------
# Base run permissions are preserved and only narrowed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unrelated_allowed_tool_still_runs_after_revocation() -> None:
    echoed: list[int] = []
    pinged: list[int] = []

    def echo(arguments: Input) -> Output:
        echoed.append(arguments.value)
        return Output(value=arguments.value)

    def ping(arguments: Input) -> Output:
        pinged.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    tools.register(_tool("demo.ping", ping))
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    skills = _registry(package)
    host = _Host(tools=frozenset({"demo.echo"}))
    guard = _guard(skills, host, package)

    def revoke_then_call(request: ModelRequest) -> ModelResponse:
        _revoke(skills, package)
        return _tool_response(
            request,
            (_call("demo.echo", "call-1"), _call("demo.ping", "call-2")),
        )

    provider = SequenceProvider([revoke_then_call, _text_response])
    result = await _engine(provider, tools, guard).run(_config(("demo.echo", "demo.ping")))

    assert echoed == []
    assert pinged == [7]
    by_name = {item.name: item for item in result.tool_results}
    assert by_name["demo.echo"].is_error
    assert not by_name["demo.ping"].is_error


@pytest.mark.asyncio
async def test_no_guard_preserves_configured_dispatch() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    provider = SequenceProvider(
        [
            lambda request: _tool_response(request, (_call("demo.echo"),)),
            _text_response,
        ]
    )
    result = await _engine(provider, tools, None).run(_config(("demo.echo",)))

    assert invoked == [7]
    assert not result.tool_results[0].is_error


@pytest.mark.asyncio
async def test_missing_live_authority_fails_closed_without_dispatch() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    skills = _registry(package)
    host = _Host(tools=frozenset({"demo.echo"}))
    guard = _guard(skills, host, package)

    def break_then_call(request: ModelRequest) -> ModelResponse:
        host.policy_error = RuntimeError("SYNTHETIC_LIVE_AUTHORITY_FAILURE")
        return _tool_response(request, (_call("demo.echo"),))

    provider = SequenceProvider([break_then_call, _text_response])
    result = await _engine(provider, tools, guard).run(_config(("demo.echo",)))

    assert invoked == []
    assert _payload(result.tool_results[0])["error_code"] == "tool_not_permitted"
    assert _payload(result.tool_results[0])["policy_reason"] == PolicyReason.POLICY_RESTRICTED.value


@pytest.mark.asyncio
async def test_skill_contribution_cannot_grant_or_escalate_tool_access() -> None:
    invoked: list[int] = []

    def write(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.write", write, scopes=WRITE_SCOPES))

    class AllowEverythingGuard:
        def authorize_dispatch(self, *, principal: Principal, tool_name: str) -> PolicyDecision:
            return PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)

    provider = SequenceProvider(
        [lambda request: _tool_response(request, (_call("demo.write"),)), _text_response]
    )
    result = await _engine(provider, tools, AllowEverythingGuard()).run(
        _config(("demo.write",), context=PolicyContext(granted_scopes=frozenset()))
    )

    # Run policy still denies the missing scope; the guard's allow is ignored.
    assert invoked == []
    assert _payload(result.tool_results[0])["policy_reason"] == PolicyReason.MISSING_SCOPE.value


@pytest.mark.asyncio
async def test_skill_contribution_never_overrides_the_run_tool_allowlist() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))

    class AllowEverythingGuard:
        def authorize_dispatch(self, *, principal: Principal, tool_name: str) -> PolicyDecision:
            return PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)

    provider = SequenceProvider(
        [lambda request: _tool_response(request, (_call("demo.echo"),)), _text_response]
    )
    result = await _engine(provider, tools, AllowEverythingGuard()).run(_config(()))

    assert invoked == []
    assert _payload(result.tool_results[0])["error_code"] == "tool_not_permitted"


# ---------------------------------------------------------------------------
# Explicit opt-in only.
# ---------------------------------------------------------------------------


def test_guard_requires_the_exact_pinned_contribution() -> None:
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    skills = _registry(package)
    host = _Host(tools=frozenset({"demo.echo"}))

    with pytest.raises(SkillError):
        PinnedSkillDispatchGuard(
            registry=skills,
            principal=_principal(),
            selections=(_pin(skills, package, host),),
            runtime_version=RUNTIME,
            policy_provider=lambda: PolicyContext(),
            available_tools_provider=lambda: frozenset(),
        )
    with pytest.raises(SkillSupplementInvalidError):
        PinnedSkillDispatchGuard(
            registry=object(),  # pyright: ignore[reportArgumentType]
            principal=_principal(),
            selections=(),
            runtime_version=RUNTIME,
            policy_provider=lambda: PolicyContext(),
            available_tools_provider=lambda: frozenset(),
        )


def test_engine_refuses_a_malformed_guard() -> None:
    with pytest.raises(TypeError):
        AgentExecutionEngine(
            ModelGateway(ProviderRegistry()),
            ToolRegistry(),
            skill_contribution_guard=object(),  # pyright: ignore[reportArgumentType]
        )


# ---------------------------------------------------------------------------
# Deferred metadata index: dispatch checks perform zero loader reads.
# ---------------------------------------------------------------------------


class _RecordingLoader:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self.calls: list[tuple[object, frozenset[str]]] = []

    def load(
        self, holder: SkillPackageHolder, manifest: Any, paths: frozenset[str]
    ) -> dict[str, bytes]:
        self.calls.append((holder.token, frozenset(paths)))
        return {path: self._files[path] for path in paths}


def _deferred_registry(package: Any, loader: _RecordingLoader) -> SkillRegistry:
    registry = SkillRegistry(verifier=_AllowVerifier(), package_loader=loader)
    registry.index_candidate(
        _principal(),
        SkillPackageIndex(
            manifest=package.manifest,
            package_digest=package.package_digest,
            holder=SkillPackageHolder(token=package.manifest.skill_id),
            instruction_sha256=package.instructions.sha256,
            instruction_size_bytes=package.instructions.size_bytes,
        ),
    )
    registry.approve(
        _principal(),
        SkillReviewAuthority(reviewer_ref="reviewer-1", policy_ref="policy:skills"),
        package.manifest.skill_id,
        package.manifest.version,
        expected_package_digest=package.package_digest,
    )
    return registry


def _metadata_pin(registry: SkillRegistry, package: Any, host: _Host) -> SkillResourceSelection:
    manifest = package.manifest
    resolution = registry.resolve_metadata(
        _principal(),
        host.policy,
        manifest.skill_id,
        manifest.version,
        runtime_version=RUNTIME,
        available_tools=host.tools,
    )
    return SkillResourceSelection(
        skill_id=manifest.skill_id,
        version=manifest.version,
        package_digest=package.package_digest,
        manifest_digest=manifest.digest,
        resolution_digest=resolution.resolution_digest,
        paths=("SKILL.md",),
    )


def test_deferred_guard_construction_and_revocation_read_zero_bytes() -> None:
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    loader = _RecordingLoader(
        {"SKILL.md": package.instructions.content}
        | {resource.path: resource.content for resource in package.resources}
    )
    skills = _deferred_registry(package, loader)
    host = _Host(tools=frozenset({"demo.echo"}))
    pin = _metadata_pin(skills, package, host)

    guard = PinnedSkillDispatchGuard(
        registry=skills,
        principal=_principal(),
        selections=(pin,),
        runtime_version=RUNTIME,
        policy_provider=host.policy_provider,
        available_tools_provider=host.tools_provider,
    )
    assert loader.calls == []
    assert guard.contributed_tools == frozenset({"demo.echo"})
    assert guard.authorize_dispatch(principal=_principal(), tool_name="demo.echo") is None
    assert loader.calls == []

    _revoke(skills, package)
    denied = guard.authorize_dispatch(principal=_principal(), tool_name="demo.echo")
    assert denied is not None
    assert denied.effect is PolicyEffect.DENY
    assert loader.calls == []


@pytest.mark.asyncio
async def test_deferred_package_engine_dispatch_reads_zero_bytes() -> None:
    invoked: list[int] = []

    def echo(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tools = ToolRegistry()
    tools.register(_tool("demo.echo", echo))
    package = _package(skill_id="alpha", version="1.0.0", tools=("demo.echo",))
    loader = _RecordingLoader(
        {"SKILL.md": package.instructions.content}
        | {resource.path: resource.content for resource in package.resources}
    )
    skills = _deferred_registry(package, loader)
    host = _Host(tools=frozenset({"demo.echo"}))
    guard = PinnedSkillDispatchGuard(
        registry=skills,
        principal=_principal(),
        selections=(_metadata_pin(skills, package, host),),
        runtime_version=RUNTIME,
        policy_provider=host.policy_provider,
        available_tools_provider=host.tools_provider,
    )
    provider = SequenceProvider(
        [lambda request: _tool_response(request, (_call("demo.echo"),)), _text_response]
    )
    result = await _engine(provider, tools, guard).run(_config(("demo.echo",)))

    assert invoked == [7]
    assert not result.tool_results[0].is_error
    assert loader.calls == []
