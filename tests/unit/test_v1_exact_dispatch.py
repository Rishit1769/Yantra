"""Red-first engine regressions for exact-grant dispatch binding."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, ValidationError

from yantra.core.contracts import ProviderCapabilities
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, format_run_result
from yantra.runtime.engine import ExactGrantResolution
from yantra.tools import (
    ApprovalDecision,
    ApprovalStatus,
    DeterministicApprovalProvider,
    ExecutionMode,
    PolicyContext,
    SideEffect,
    ToolDefinition,
    ToolExecutor,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.execution import (
    ExactDispatchBinding,
    ExecutionAuthorizationAuthority,
    canonical_json_digest,
    verify_execution_authorization,
)
from yantra.tools.executor import _EngineToolExecutor
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactGrant,
    ExactGrantEvaluator,
    ExactPolicyDecision,
    GrantProposal,
    GrantRequest,
    GrantSource,
    PolicyDecision,
    PolicyEffect,
    PolicyReason,
    ResourceKind,
    TrustedAuthority,
    default_effect_policy,
)

EPOCH = 7
PRINCIPAL = UUID("00000000-0000-4000-8000-000000000001")
OTHER_PRINCIPAL = UUID("00000000-0000-4000-8000-000000000002")
POLICY = default_effect_policy()
FILE_RESOURCE = CanonicalResource(kind=ResourceKind.FILE, identifier="/workspace/notes.txt")
OTHER_FILE = CanonicalResource(kind=ResourceKind.FILE, identifier="/workspace/other.txt")
MAIL_DRAFT = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-7f3")
READ_SCOPES = frozenset({"filesystem.read"})
WRITE_SCOPES = frozenset({"filesystem.write"})
DRAFT_SCOPES = frozenset({"mail.draft.create"})


class Input(BaseModel):
    value: int


class Output(BaseModel):
    value: int


class SequenceProvider:
    provider_id = "exact-test"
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


def principal(owner_id: UUID = PRINCIPAL) -> Principal:
    return Principal(
        owner_id=owner_id,
        tenant_id=uuid4(),
        instance_id=uuid4(),
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def definition(
    handler: Callable[[Input], Output],
    *,
    name: str = "secure.read",
    version: int = 1,
    scopes: frozenset[str] = READ_SCOPES,
    side_effect: SideEffect = SideEffect.READ_ONLY,
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        version=version,
        input_model=Input,
        output_model=Output,
        executor=handler,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=scopes,
        risk_level=ToolRiskLevel.LOW,
        side_effect=side_effect,
    )


def config(
    *,
    names: tuple[str, ...],
    context: PolicyContext | None = None,
    allow_legacy: bool = False,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="exact-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=3,
        tool_names=names,
        permission_context=context,
        allow_legacy_unscoped_tools=allow_legacy,
    )


def grant(
    source: GrantSource,
    effect: EffectClass,
    *,
    resource: CanonicalResource,
    account: str | None,
    scopes: frozenset[str],
    epoch: int = EPOCH,
    tool_name: str | None = None,
    tool_version: int | None = None,
) -> ExactGrant:
    return ExactGrant(
        source=source,
        effect_class=effect,
        resource=resource,
        account=account,
        scopes=scopes,
        epoch=epoch,
        tool_name=tool_name,
        tool_version=tool_version,
    )


def proposal(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    effect: EffectClass = EffectClass.READ,
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = READ_SCOPES,
    boundary: str | None = None,
    tool_version: int | None = None,
    arguments_sha256: str | None = None,
) -> GrantProposal:
    return GrantProposal(
        tool_name=tool.name,
        tool_version=tool.version if tool_version is None else tool_version,
        effect_class=effect,
        required_scopes=scopes,
        resource=resource,
        account=account,
        required_boundary=boundary,
        arguments_sha256=(
            canonical_json_digest(arguments) if arguments_sha256 is None else arguments_sha256
        ),
    )


def resolution(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    effect: EffectClass = EffectClass.READ,
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = READ_SCOPES,
    boundary: str | None = None,
    epoch: int = EPOCH,
    grant_epoch: int | None = None,
    principal_id: UUID = PRINCIPAL,
    durable_journal: bool = True,
    suggested: GrantProposal | None = None,
) -> ExactGrantResolution:
    """Build a trusted resolution whose grants match the described proposal."""
    unbound = suggested or proposal(
        tool,
        arguments,
        effect=effect,
        resource=resource,
        account=account,
        scopes=scopes,
        boundary=boundary,
    )
    sources = [GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL]
    if effect in {EffectClass.EXTERNAL_WRITE, EffectClass.DESTRUCTIVE}:
        sources.append(GrantSource.TASK)
    if effect is EffectClass.EXTERNAL_WRITE or account is not None:
        sources.append(GrantSource.CONNECTOR)
    grants = tuple(
        grant(
            source,
            effect,
            resource=resource,
            account=account,
            scopes=scopes,
            epoch=EPOCH if grant_epoch is None else grant_epoch,
            tool_name=tool.name if source is GrantSource.TOOL else None,
            tool_version=tool.version if source is GrantSource.TOOL else None,
        )
        for source in sources
    )
    return ExactGrantResolution(
        proposal=unbound,
        authority=TrustedAuthority(
            principal_id=principal_id,
            policy_version=POLICY.version,
            revocation_epoch=epoch,
            effect_policy=POLICY,
            grants=grants,
            durable_effect_journal=durable_journal,
        ),
    )


class StaticResolver:
    def __init__(self, resolved: ExactGrantResolution | None) -> None:
        self.resolved = resolved
        self.calls = 0

    def resolve(self, **_: object) -> ExactGrantResolution | None:
        self.calls += 1
        return self.resolved


class ScriptedResolver:
    """Return resolutions from a list; repeat the last entry once exhausted."""

    def __init__(self, *resolved: ExactGrantResolution | None) -> None:
        self.script = list(resolved)
        self.calls = 0

    def resolve(self, **_: object) -> ExactGrantResolution | None:
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        return self.script[index]


class RaisingResolver:
    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, **_: object) -> ExactGrantResolution | None:
        self.calls += 1
        raise RuntimeError("SYNTHETIC_RESOLVER_FAILURE")


def make_engine(
    provider: SequenceProvider,
    registry: ToolRegistry,
    resolver: object,
    *,
    active: Principal | None = None,
    approval_provider: object | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        registry,
        principal=active or principal(),
        approval_provider=approval_provider,  # pyright: ignore[reportArgumentType]
        exact_grant_resolver=resolver,  # pyright: ignore[reportArgumentType]
    )


def call(name: str = "secure.read", arguments: dict[str, Any] | None = None) -> ToolCall:
    return ToolCall(call_id="call-1", name=name, arguments=arguments or {"value": 7})


# --- Allow, absence and identity binding -----------------------------------------


@pytest.mark.asyncio
async def test_exact_allow_dispatches_once_without_model_visible_claim_material() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    resolver = StaticResolver(resolution(tool, {"value": 7}))
    provider = SequenceProvider((call(),))
    result = await make_engine(provider, registry, resolver).run(
        config(names=(tool.name,), context=PolicyContext(granted_scopes=READ_SCOPES))
    )
    assert invoked == [7]
    assert result.tool_results[0].result == {"value": 7}
    assert "tool_dispatched" in [entry.event for entry in result.trace]
    assert resolver.calls >= 1
    rendered = format_run_result(result)
    assert canonical_json_digest({"value": 7}) not in rendered
    assert [schema.name for schema in provider.requests[0].tools] == [tool.name]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resolver", "reason"),
    [
        (StaticResolver(None), "missing_binding"),
        (RaisingResolver(), "invalid_policy"),
    ],
)
async def test_absent_or_failed_resolution_never_falls_back_to_legacy_allow(
    resolver: object, reason: str
) -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    result = await make_engine(SequenceProvider((call(),)), registry, resolver).run(
        config(names=(tool.name,), context=PolicyContext(granted_scopes=READ_SCOPES))
    )
    assert invoked == []
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
    assert result.tool_results[0].result["policy_reason"] == reason


@pytest.mark.asyncio
async def test_wrong_owner_authority_is_denied() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    resolver = StaticResolver(resolution(tool, {"value": 7}, principal_id=OTHER_PRINCIPAL))
    result = await make_engine(SequenceProvider((call(),)), registry, resolver).run(
        config(names=(tool.name,), context=PolicyContext(granted_scopes=READ_SCOPES))
    )
    assert invoked == []
    assert result.tool_results[0].result["policy_reason"] == "missing_binding"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["version", "scopes", "arguments", "account"])
async def test_mismatched_proposal_facts_are_denied(variant: str) -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    if variant == "version":
        resolver = StaticResolver(
            resolution(tool, {"value": 7}, suggested=proposal(tool, {"value": 7}, tool_version=2))
        )
    elif variant == "scopes":
        resolver = StaticResolver(
            resolution(
                tool,
                {"value": 7},
                suggested=proposal(tool, {"value": 7}, scopes=READ_SCOPES | WRITE_SCOPES),
            )
        )
    elif variant == "arguments":
        resolver = StaticResolver(
            resolution(
                tool,
                {"value": 7},
                suggested=proposal(tool, {"value": 8}),
            )
        )
    else:
        # A different selected account is not covered by the resolved grants.
        resolver = StaticResolver(
            resolution(
                tool,
                {"value": 7},
                account="acct-a",
                suggested=proposal(tool, {"value": 7}, account="acct-b"),
            )
        )
    result = await make_engine(SequenceProvider((call(),)), registry, resolver).run(
        config(names=(tool.name,), context=PolicyContext(granted_scopes=READ_SCOPES))
    )
    assert invoked == []
    assert result.tool_results[0].result["policy_reason"] == "missing_binding"


# --- Legacy ceiling and approval -------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_scope_denial_is_not_widened_by_exact_allow() -> None:
    invoked = 0

    def handler(arguments: Input) -> Output:
        nonlocal invoked
        invoked += 1
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    resolver = StaticResolver(resolution(tool, {"value": 7}))
    result = await make_engine(SequenceProvider((call(),)), registry, resolver).run(
        config(
            names=(tool.name,),
            context=PolicyContext(granted_scopes=frozenset({"network.request"})),
        )
    )
    assert invoked == 0
    assert result.tool_results[0].result["policy_reason"] == "missing_scope"
    assert resolver.calls == 0


@pytest.mark.asyncio
async def test_legacy_approval_requirement_survives_an_exact_allow() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    context = PolicyContext(
        granted_scopes=READ_SCOPES,
        approval_required_scopes=READ_SCOPES,
    )
    missing = await make_engine(
        SequenceProvider((call(),)),
        registry,
        StaticResolver(resolution(tool, {"value": 7})),
    ).run(config(names=(tool.name,), context=context))
    assert invoked == []
    assert missing.tool_results[0].result["error_code"] == "tool_approval_required"

    approved = await make_engine(
        SequenceProvider((call(),)),
        registry,
        StaticResolver(resolution(tool, {"value": 7})),
        approval_provider=DeterministicApprovalProvider(approved_tools=frozenset({tool.name})),
    ).run(config(names=(tool.name,), context=context))
    assert invoked == [7]
    assert "approval_consumed" in [entry.event for entry in approved.trace]


@pytest.mark.asyncio
async def test_sensitive_overwrite_requires_trusted_approval_and_binds_the_exact_decision() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(
        handler,
        name="secure.overwrite",
        scopes=WRITE_SCOPES,
        side_effect=SideEffect.REVERSIBLE,
    )
    registry = ToolRegistry()
    registry.register(tool)
    resolved = resolution(
        tool,
        {"value": 7},
        effect=EffectClass.LOCAL_OVERWRITE,
        scopes=WRITE_SCOPES,
    )
    assert resolved.authority is not None
    context = PolicyContext(granted_scopes=WRITE_SCOPES)
    unapproved = await make_engine(
        SequenceProvider((call(tool.name),)), registry, StaticResolver(resolved)
    ).run(config(names=(tool.name,), context=context))
    assert invoked == []
    assert unapproved.tool_results[0].result["error_code"] == "tool_approval_required"

    captured: list[object] = []

    class RecordingApprovalProvider:
        async def request_approval(self, request: object) -> ApprovalDecision:
            captured.append(request)
            return ApprovalDecision(
                request_id=request.request_id,  # pyright: ignore[reportAttributeAccessIssue]
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,  # pyright: ignore[reportAttributeAccessIssue]
            )

    approved = await make_engine(
        SequenceProvider((call(tool.name),)),
        registry,
        StaticResolver(resolved),
        approval_provider=RecordingApprovalProvider(),
    ).run(config(names=(tool.name,), context=context))
    assert invoked == [7]
    assert len(captured) == 1
    binding = captured[0].exact_binding  # pyright: ignore[reportAttributeAccessIssue]
    assert isinstance(binding, ExactDispatchBinding)
    assert binding.decision.effect is PolicyEffect.APPROVAL_REQUIRED
    assert binding.authority_epoch == EPOCH
    assert "approval_consumed" in [entry.event for entry in approved.trace]


@pytest.mark.asyncio
async def test_live_epoch_change_while_waiting_for_approval_fails_closed() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(
        handler,
        name="secure.overwrite",
        scopes=WRITE_SCOPES,
        side_effect=SideEffect.REVERSIBLE,
    )
    registry = ToolRegistry()
    registry.register(tool)
    state = {"epoch": EPOCH}

    class AdvancingResolver:
        def resolve(self, **_: object) -> ExactGrantResolution:
            return resolution(
                tool,
                {"value": 7},
                effect=EffectClass.LOCAL_OVERWRITE,
                scopes=WRITE_SCOPES,
                epoch=state["epoch"],
            )

    class AdvancingApprovalProvider:
        async def request_approval(self, request: object) -> ApprovalDecision:
            state["epoch"] = EPOCH + 1
            return ApprovalDecision(
                request_id=request.request_id,  # pyright: ignore[reportAttributeAccessIssue]
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,  # pyright: ignore[reportAttributeAccessIssue]
            )

    result = await make_engine(
        SequenceProvider((call(tool.name),)),
        registry,
        AdvancingResolver(),
        approval_provider=AdvancingApprovalProvider(),
    ).run(
        config(
            names=(tool.name,),
            context=PolicyContext(granted_scopes=WRITE_SCOPES),
        )
    )
    assert invoked == []
    assert result.tool_results[0].result["error_code"] == "tool_approval_mismatched"


@pytest.mark.asyncio
async def test_rebinding_after_the_last_recheck_blocks_the_claim() -> None:
    invoked = 0

    def handler(arguments: Input) -> Output:
        nonlocal invoked
        invoked += 1
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    allow = resolution(tool, {"value": 7})
    rebound = resolution(tool, {"value": 7}, resource=OTHER_FILE)
    resolver = ScriptedResolver(allow, allow, rebound)
    result = await make_engine(SequenceProvider((call(),)), registry, resolver).run(
        config(names=(tool.name,), context=PolicyContext(granted_scopes=READ_SCOPES))
    )
    assert invoked == 0
    assert result.tool_results[0].result["error_code"] == "tool_authorization_stale"


# --- Durability gate -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("journal", [True, False])
async def test_external_write_fails_closed_without_durable_dispatch(journal: bool) -> None:
    invoked = 0

    def handler(arguments: Input) -> Output:
        nonlocal invoked
        invoked += 1
        return Output(value=arguments.value)

    tool = definition(
        handler,
        name="mail.draft",
        scopes=DRAFT_SCOPES,
        side_effect=SideEffect.IRREVERSIBLE,
    )
    registry = ToolRegistry()
    registry.register(tool)
    resolved = resolution(
        tool,
        {"value": 7},
        effect=EffectClass.EXTERNAL_WRITE,
        resource=MAIL_DRAFT,
        account="acct-a",
        scopes=DRAFT_SCOPES,
        durable_journal=journal,
    )
    approvals: list[object] = []

    class RecordingApprovalProvider:
        async def request_approval(self, request: object) -> ApprovalDecision:
            approvals.append(request)
            return ApprovalDecision(
                request_id=request.request_id,  # pyright: ignore[reportAttributeAccessIssue]
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,  # pyright: ignore[reportAttributeAccessIssue]
            )

    result = await make_engine(
        SequenceProvider((call(tool.name),)),
        registry,
        StaticResolver(resolved),
        approval_provider=RecordingApprovalProvider(),
    ).run(
        config(
            names=(tool.name,),
            context=PolicyContext(granted_scopes=DRAFT_SCOPES),
        )
    )
    assert invoked == 0
    assert approvals == []
    assert result.tool_results[0].result["error_code"] == "tool_not_permitted"
    assert result.tool_results[0].result["policy_reason"] == "durability_unavailable"


# --- Claims, replay and direct execution ----------------------------------------


def exact_binding(tool: ToolDefinition, arguments: dict[str, Any]) -> ExactDispatchBinding:
    unbound = proposal(tool, arguments)
    authority = resolution(tool, arguments).authority
    decision: ExactPolicyDecision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=unbound), authority
    )
    assert decision.effect is PolicyEffect.ALLOW
    return ExactDispatchBinding(
        principal_id=authority.principal_id,
        policy_version=decision.policy_version,
        authority_epoch=authority.revocation_epoch,
        proposal=unbound,
        decision=decision,
    )


def test_binding_rejects_a_decision_from_another_proposal() -> None:
    tool = definition(lambda arguments: Output(value=arguments.value))
    binding = exact_binding(tool, {"value": 7})
    payload = binding.model_dump(mode="python")
    payload["proposal"] = proposal(tool, {"value": 8})
    with pytest.raises(ValidationError):
        ExactDispatchBinding.model_validate(payload)


@pytest.mark.asyncio
async def test_direct_executor_without_claim_and_claim_replay_still_fail() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    arguments = {"value": 7}
    direct = await ToolExecutor(registry).execute(call(arguments=arguments))
    assert direct.result["error_code"] == "tool_not_permitted"
    assert invoked == []

    authority = ExecutionAuthorizationAuthority()
    executor = _EngineToolExecutor(registry, authority._verifier_key())
    binding = exact_binding(tool, arguments)
    allowed = PolicyDecision(effect=PolicyEffect.ALLOW, reason=PolicyReason.ALLOWED)
    token = authority.issue(
        run_id=uuid4(),
        call_id="call-1",
        definition=tool,
        arguments_sha256=canonical_json_digest(arguments),
        decision=allowed,
        approval_granted=False,
        exact_binding=binding,
    )
    assert verify_execution_authorization(
        token,
        authority._verifier_key(),
        run_id=token.run_id,
        call_id=token.call_id,
        definition=tool,
        arguments_sha256=canonical_json_digest(arguments),
    )
    first = await executor.execute(
        call(arguments=arguments),
        authorization=allowed,
        execution_authorization=token,
        run_id=token.run_id,
        expected_definition=tool,
    )
    assert first.is_error is False
    assert invoked == [7]
    replay = await executor.execute(
        call(arguments=arguments),
        authorization=allowed,
        execution_authorization=token,
        run_id=token.run_id,
        expected_definition=tool,
    )
    assert replay.is_error is True
    assert replay.result["error_code"] == "tool_not_permitted"
    assert invoked == [7]
