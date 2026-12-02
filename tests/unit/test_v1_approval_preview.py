"""Red-first regressions for the process-local trusted approval preview contract."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, Field, ValidationError

from yantra.core.contracts import ProviderCapabilities
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent, ToolCall
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, format_run_result
from yantra.runtime.admission import AdmissionScheduler, ResourceVector
from yantra.runtime.engine import ExactGrantResolution
from yantra.tools import (
    ApprovalDecision,
    ApprovalStatus,
    DeterministicApprovalProvider,
    ExecutionMode,
    InMemoryApprovalStore,
    PolicyContext,
    SideEffect,
    ToolDefinition,
    ToolExecutionBoundaryMode,
    ToolExecutor,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.approvals import (
    MAX_APPROVAL_PREVIEW_ARGUMENTS,
    MAX_APPROVAL_PREVIEW_TEXT,
    ApprovalPreview,
    ApprovalRequest,
    approval_preview_digest,
    compose_approval_preview,
)
from yantra.tools.execution import (
    ExactDispatchBinding,
    ExecutionResult,
    InProcessExecutionBoundary,
    canonical_json_digest,
)
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactGrant,
    ExactGrantEvaluator,
    GrantProposal,
    GrantRequest,
    GrantSource,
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
WRITE_SCOPES = frozenset({"filesystem.write"})
DRAFT_SCOPES = frozenset({"demo.concat"})
MARKER = "SYNTHETIC-PRIVATE-APPROVAL-MARKER"


class Input(BaseModel):
    value: int
    note: str = ""


class Output(BaseModel):
    value: int


class ConcatInput(BaseModel):
    left: str
    right: str


class ConcatOutput(BaseModel):
    value: str


class SequenceProvider:
    provider_id = "approval-test"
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


class RecordingBoundary(InProcessExecutionBoundary):
    """Capture the execution identifier the signed claim carries."""

    def __init__(self) -> None:
        self.invocations: list[UUID] = []

    async def execute(
        self,
        definition: ToolDefinition,
        arguments: Any,
        *,
        invocation_id: UUID,
        timeout_seconds: float | None,
    ) -> ExecutionResult:
        self.invocations.append(invocation_id)
        return await super().execute(
            definition,
            arguments,
            invocation_id=invocation_id,
            timeout_seconds=timeout_seconds,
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
    name: str = "secure.overwrite",
    version: int = 3,
    risk: ToolRiskLevel = ToolRiskLevel.HIGH,
) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        version=version,
        input_model=Input,
        output_model=Output,
        executor=handler,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=WRITE_SCOPES,
        risk_level=risk,
        side_effect=SideEffect.REVERSIBLE,
    )


def worker_definition() -> ToolDefinition:
    return ToolDefinition(
        name="worker.concat",
        input_model=ConcatInput,
        output_model=ConcatOutput,
        execution_boundary=ToolExecutionBoundaryMode.SUBPROCESS,
        worker_handler_id="yantra.demo.concat",
        permission_scopes=DRAFT_SCOPES,
        risk_level=ToolRiskLevel.HIGH,
        side_effect=SideEffect.READ_ONLY,
    )


def config(
    *,
    names: tuple[str, ...],
    context: PolicyContext | None = None,
    timeout_seconds: float = 3,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="approval-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="run"),)),),
        max_steps=3,
        max_tool_calls=4,
        timeout_seconds=timeout_seconds,
        tool_names=names,
        permission_context=context,
    )


def grant(
    source: GrantSource,
    effect: EffectClass,
    *,
    resource: CanonicalResource,
    account: str | None,
    scopes: frozenset[str],
    tool_name: str | None = None,
    tool_version: int | None = None,
) -> ExactGrant:
    return ExactGrant(
        source=source,
        effect_class=effect,
        resource=resource,
        account=account,
        scopes=scopes,
        epoch=EPOCH,
        tool_name=tool_name,
        tool_version=tool_version,
    )


def resolution(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    effect: EffectClass = EffectClass.LOCAL_OVERWRITE,
    resource: CanonicalResource = FILE_RESOURCE,
    account: str | None = None,
    scopes: frozenset[str] = WRITE_SCOPES,
    principal_id: UUID = PRINCIPAL,
) -> ExactGrantResolution:
    unbound = GrantProposal(
        tool_name=tool.name,
        tool_version=tool.version,
        effect_class=effect,
        required_scopes=scopes,
        resource=resource,
        account=account,
        arguments_sha256=canonical_json_digest(arguments),
    )
    sources = [GrantSource.OWNER, GrantSource.AGENT, GrantSource.TOOL]
    if account is not None:
        sources.append(GrantSource.CONNECTOR)
    grants = tuple(
        grant(
            source,
            effect,
            resource=resource,
            account=account,
            scopes=scopes,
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
            revocation_epoch=EPOCH,
            effect_policy=POLICY,
            grants=grants,
            durable_effect_journal=True,
        ),
    )


class StaticResolver:
    def __init__(self, resolved: ExactGrantResolution | None) -> None:
        self.resolved = resolved
        self.calls = 0

    def resolve(self, **_: object) -> ExactGrantResolution | None:
        self.calls += 1
        return self.resolved


class RecordingApprovalProvider:
    """Approve with an explicit approver identity, execution ID and preview digest."""

    def __init__(self, *, identity: bool = True, digest: bool = True) -> None:
        self.identity = identity
        self.digest = digest
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        assert request.preview is not None
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED,
            authorization_sha256=request.authorization_sha256,
            approver_principal_id=request.owner_id if self.identity else None,
            approver_tenant_id=request.tenant_id if self.identity else None,
            approver_instance_id=request.instance_id if self.identity else None,
            execution_id=request.execution_id,
            preview_sha256=(approval_preview_digest(request.preview) if self.digest else None),
        )


def make_engine(
    provider: SequenceProvider,
    tools: ToolRegistry | ToolExecutor,
    *,
    active: Principal | None = None,
    approval_provider: object | None = None,
    resolver: object | None = None,
    ttl: float = 60.0,
    **options: object,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        tools,
        principal=active or principal(),
        approval_provider=approval_provider,  # pyright: ignore[reportArgumentType]
        exact_grant_resolver=resolver,  # pyright: ignore[reportArgumentType]
        approval_ttl_seconds=ttl,
        **options,  # pyright: ignore[reportArgumentType]
    )


def call(name: str = "secure.overwrite", arguments: dict[str, Any] | None = None) -> ToolCall:
    return ToolCall(call_id="call-1", name=name, arguments=arguments or {"value": 7})


# --- Preview composition and exact validated values -------------------------------


@pytest.mark.asyncio
async def test_exact_approval_request_binds_preview_to_validated_invocation() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler, version=3)
    registry = ToolRegistry()
    registry.register(tool)
    boundary = RecordingBoundary()
    executor = ToolExecutor(registry)
    executor.in_process_boundary = boundary
    active = principal()
    approvals = RecordingApprovalProvider()
    resolved = resolution(
        tool,
        {"value": "007", "note": MARKER},
        account="acct-a",
    )

    provider = SequenceProvider((call(arguments={"value": "007", "note": MARKER}),))
    result = await make_engine(
        provider,
        executor,
        active=active,
        approval_provider=approvals,
        resolver=StaticResolver(resolved),
    ).run(config(names=(tool.name,), context=PolicyContext(granted_scopes=WRITE_SCOPES)))

    assert invoked == [7]
    assert len(approvals.requests) == 1
    request = approvals.requests[0]
    preview = request.preview
    assert isinstance(preview, ApprovalPreview)

    # Exact facts come from the trusted binding, not model text.
    assert preview.tool_name == tool.name
    assert preview.tool_version == 3
    assert preview.effect_class is EffectClass.LOCAL_OVERWRITE
    assert preview.resource_kind is ResourceKind.FILE
    assert preview.resource == "/workspace/notes.txt"
    assert preview.account == "acct-a"
    assert preview.policy_version == POLICY.version
    assert preview.authority_epoch == EPOCH
    assert preview.required_scopes == WRITE_SCOPES
    assert preview.proposal_digest == request.exact_binding.decision.proposal_digest

    # The preview renders the schema-validated snapshot the handler will run.
    rendered = {argument.name: argument.value for argument in preview.arguments}
    assert rendered["value"] == "7"
    assert rendered["note"] == MARKER

    # The same execution identifier is pinned through approval and the claim.
    assert preview.execution_id == request.invocation_id == request.execution_id
    assert preview.arguments_sha256 == request.arguments_sha256
    assert preview.expires_at == request.expires_at
    assert boundary.invocations == [request.execution_id]
    assert "approval_consumed" in [entry.event for entry in result.trace]

    # Neither the preview, its digest nor the approval record reaches the model
    # or the trace.
    rendered_result = format_run_result(result)
    digest = approval_preview_digest(preview)
    assert MARKER not in rendered_result
    assert digest not in rendered_result
    assert str(request.request_id) not in rendered_result
    assert request.authorization_sha256 not in rendered_result
    trace_text = "\n".join(repr(entry) for entry in result.trace)
    assert MARKER not in trace_text
    assert digest not in trace_text

    # The advertised schema carries no preview or authority metadata, and the
    # model-facing tool observation never receives the preview or its digest.
    assert [schema.name for schema in provider.requests[0].tools] == [tool.name]
    tool_payloads = [
        message.tool_result
        for message in provider.requests[-1].messages
        if message.role == MessageRole.TOOL
    ]
    assert tool_payloads
    assert MARKER not in repr(tool_payloads)
    assert digest not in repr(tool_payloads)


def test_preview_is_bounded_and_printable() -> None:
    class Wide(BaseModel):
        field_1: str = ""
        field_2: str = ""
        field_3: str = ""
        field_4: str = ""
        field_5: str = ""
        field_6: str = ""
        field_7: str = ""
        field_8: str = ""
        field_9: str = ""
        field_10: str = ""

    values = {f"field_{index}": "\x07" * 5 + "x" * 5000 for index in range(1, 11)}
    tool = definition(lambda arguments: Output(value=0))
    preview = compose_approval_preview(
        definition=tool,
        validated_arguments=Wide.model_validate(values),
        invocation_id=uuid4(),
        arguments_sha256="a" * 64,
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert len(preview.arguments) == MAX_APPROVAL_PREVIEW_ARGUMENTS
    for argument in preview.arguments:
        assert argument.value.isprintable()
        assert len(argument.value) <= MAX_APPROVAL_PREVIEW_TEXT
    assert preview.effect_class is None
    assert preview.consequences


def test_request_rejects_a_preview_bound_to_another_invocation() -> None:
    tool = definition(lambda arguments: Output(value=arguments.value))
    execution_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(minutes=1)
    preview = compose_approval_preview(
        definition=tool,
        validated_arguments=Input(value=7),
        invocation_id=execution_id,
        arguments_sha256="a" * 64,
        expires_at=expires_at,
    )
    payload = {
        "request_id": uuid4(),
        "run_id": uuid4(),
        "session_id": uuid4(),
        "invocation_id": uuid4(),
        "tool_name": tool.name,
        "definition_identity": id(tool),
        "required_scopes": WRITE_SCOPES,
        "risk_level": ToolRiskLevel.HIGH,
        "policy_effect": PolicyEffect.APPROVAL_REQUIRED,
        "policy_reason": PolicyReason.APPROVAL_REQUIRED,
        "arguments_sha256": "a" * 64,
        "authorization_sha256": "b" * 64,
        "expires_at": expires_at,
        "preview": preview,
    }
    with pytest.raises(ValidationError):
        ApprovalRequest.model_validate(payload)
    payload["invocation_id"] = execution_id
    payload["preview"] = preview.model_copy(update={"arguments_sha256": "c" * 64})
    with pytest.raises(ValidationError):
        ApprovalRequest.model_validate(payload)


# --- Approver identity, execution ID and digest binding ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    ["other_principal", "other_tenant", "other_execution", "wrong_digest"],
)
async def test_mismatched_approver_binding_is_denied(variant: str) -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()

    class MismatchedProvider:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            assert request.preview is not None
            decision = ApprovalDecision(
                request_id=request.request_id,
                status=ApprovalStatus.APPROVED,
                authorization_sha256=request.authorization_sha256,
                approver_principal_id=request.owner_id,
                approver_tenant_id=request.tenant_id,
                approver_instance_id=request.instance_id,
                execution_id=request.execution_id,
                preview_sha256=approval_preview_digest(request.preview),
            )
            if variant == "other_principal":
                return decision.model_copy(update={"approver_principal_id": OTHER_PRINCIPAL})
            if variant == "other_tenant":
                return decision.model_copy(update={"approver_tenant_id": uuid4()})
            if variant == "other_execution":
                return decision.model_copy(update={"execution_id": uuid4()})
            return decision.model_copy(update={"preview_sha256": "0" * 64})

    result = await make_engine(
        SequenceProvider((call(),)),
        registry,
        active=active,
        approval_provider=MismatchedProvider(),
        resolver=StaticResolver(resolution(tool, {"value": 7}, account="acct-a")),
    ).run(config(names=(tool.name,), context=PolicyContext(granted_scopes=WRITE_SCOPES)))

    assert invoked == []
    assert result.tool_results[0].result["error_code"] == "tool_approval_mismatched"
    outcomes = [entry.outcome for entry in result.trace if entry.event == "approval_mismatched"]
    assert outcomes == ["approver_binding"]


@pytest.mark.asyncio
async def test_matching_approver_identity_is_accepted() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler, risk=ToolRiskLevel.LOW)
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    approvals = RecordingApprovalProvider()
    result = await make_engine(
        SequenceProvider((call(),)),
        registry,
        active=active,
        approval_provider=approvals,
    ).run(
        config(
            names=(tool.name,),
            context=PolicyContext(
                granted_scopes=WRITE_SCOPES, approval_required_scopes=WRITE_SCOPES
            ),
        )
    )
    assert invoked == [7]
    assert result.tool_results[0].is_error is False


@pytest.mark.asyncio
async def test_legacy_approval_callback_without_identity_still_works() -> None:
    invoked: list[int] = []

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.value)
        return Output(value=arguments.value)

    tool = definition(handler, risk=ToolRiskLevel.LOW)
    registry = ToolRegistry()
    registry.register(tool)
    result = await make_engine(
        SequenceProvider((call(),)),
        registry,
        approval_provider=DeterministicApprovalProvider(approved_tools=frozenset({tool.name})),
    ).run(
        config(
            names=(tool.name,),
            context=PolicyContext(
                granted_scopes=WRITE_SCOPES, approval_required_scopes=WRITE_SCOPES
            ),
        )
    )
    assert invoked == [7]
    assert "approval_consumed" in [entry.event for entry in result.trace]


# --- Expiry immediately before the claim ------------------------------------------


class DelayingScheduler(AdmissionScheduler):
    """Hold the worker permit past the approval expiry before dispatch."""

    def __init__(self) -> None:
        super().__init__(ResourceVector(execution=1, worker_slots=1))
        self.delay = 0.15

    async def acquire(self, request):  # type: ignore[override]
        lease = await super().acquire(request)
        if request.demand.worker_slots:
            await asyncio.sleep(self.delay)
        return lease


@pytest.mark.asyncio
async def test_approval_expiry_is_rechecked_immediately_before_the_claim() -> None:
    tool = worker_definition()
    registry = ToolRegistry()
    registry.register(tool)
    scheduler = DelayingScheduler()
    approvals = DeterministicApprovalProvider(approved_tools=frozenset({tool.name}))
    result = await make_engine(
        SequenceProvider((call(tool.name, {"left": "a", "right": "b"}),)),
        registry,
        approval_provider=approvals,
        ttl=0.05,
        admission=scheduler,
        worker_admission=True,
    ).run(
        config(
            names=(tool.name,),
            timeout_seconds=3,
            context=PolicyContext(
                granted_scopes=DRAFT_SCOPES,
                approval_required_risks=frozenset({ToolRiskLevel.HIGH}),
            ),
        )
    )
    assert result.tool_results[0].result["error_code"] == "tool_authorization_stale"
    assert "approval_consumed" in [entry.event for entry in result.trace]
    assert (await scheduler.snapshot()).reserved.is_zero()


# --- Atomic single-use redemption with the extended bindings ----------------------


def test_store_redeems_extended_binding_once_and_rejects_mismatches() -> None:
    tool = definition(lambda arguments: Output(value=arguments.value))
    execution_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(minutes=1)
    preview = compose_approval_preview(
        definition=tool,
        validated_arguments=Input(value=7, note=MARKER),
        invocation_id=execution_id,
        arguments_sha256="a" * 64,
        expires_at=expires_at,
    )
    request = ApprovalRequest(
        request_id=uuid4(),
        run_id=uuid4(),
        session_id=uuid4(),
        invocation_id=execution_id,
        tool_name=tool.name,
        definition_identity=id(tool),
        required_scopes=WRITE_SCOPES,
        risk_level=ToolRiskLevel.HIGH,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256="a" * 64,
        authorization_sha256="b" * 64,
        expires_at=expires_at,
        owner_id=PRINCIPAL,
        tenant_id=uuid4(),
        instance_id=uuid4(),
        preview=preview,
    )
    store = InMemoryApprovalStore()
    decision = ApprovalDecision(
        request_id=request.request_id,
        status=ApprovalStatus.APPROVED,
        authorization_sha256=request.authorization_sha256,
        approver_principal_id=request.owner_id,
        approver_tenant_id=request.tenant_id,
        approver_instance_id=request.instance_id,
        execution_id=execution_id,
        preview_sha256=approval_preview_digest(preview),
    )

    store.register(request, tool)
    assert not store.consume(
        request,
        tool,
        decision.model_copy(update={"approver_principal_id": OTHER_PRINCIPAL}),
    )
    assert not store.consume(
        request, tool, decision.model_copy(update={"preview_sha256": "0" * 64})
    )
    assert not store.consume(request, tool, decision.model_copy(update={"execution_id": uuid4()}))
    assert store.consume(request, tool, decision)
    assert not store.consume(request, tool, decision)

    store.register(request, tool)
    assert store.consume(request, tool, decision)
    assert not store.consume(request, tool, decision)


def test_partial_approver_identity_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ApprovalDecision(
            request_id=uuid4(),
            status=ApprovalStatus.APPROVED,
            authorization_sha256="b" * 64,
            approver_principal_id=PRINCIPAL,
        )


# --- Exact binding helper reused by the preview digest test -----------------------


def test_preview_digest_binds_execution_and_expiry() -> None:
    tool = definition(lambda arguments: Output(value=arguments.value))
    execution_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(minutes=1)
    first = compose_approval_preview(
        definition=tool,
        validated_arguments=Input(value=7),
        invocation_id=execution_id,
        arguments_sha256="a" * 64,
        expires_at=expires_at,
    )
    assert approval_preview_digest(first) == approval_preview_digest(first.model_copy())
    assert approval_preview_digest(first) != approval_preview_digest(
        first.model_copy(update={"execution_id": uuid4()})
    )
    assert approval_preview_digest(first) != approval_preview_digest(
        first.model_copy(update={"expires_at": expires_at + timedelta(seconds=1)})
    )


def _binding(tool: ToolDefinition, arguments: dict[str, Any]) -> ExactDispatchBinding:
    unbound = GrantProposal(
        tool_name=tool.name,
        tool_version=tool.version,
        effect_class=EffectClass.READ,
        required_scopes=frozenset(),
        resource=FILE_RESOURCE,
        arguments_sha256="a" * 64,
    )
    decision = ExactGrantEvaluator().evaluate(
        GrantRequest(proposal=unbound),
        resolution(tool, arguments, effect=EffectClass.READ, scopes=frozenset()).authority,
    )
    return ExactDispatchBinding(
        principal_id=PRINCIPAL,
        policy_version=decision.policy_version,
        authority_epoch=EPOCH,
        proposal=unbound,
        decision=decision,
    )


def test_exact_preview_uses_binding_facts() -> None:
    tool = definition(lambda arguments: Output(value=arguments.value))
    binding = _binding(tool, {"value": 7})
    preview = compose_approval_preview(
        definition=tool,
        validated_arguments=Input(value=7),
        invocation_id=uuid4(),
        arguments_sha256=binding.proposal.arguments_sha256,
        expires_at=datetime.now(UTC) + timedelta(minutes=1),
        exact_binding=binding,
    )
    assert preview.effect_class is EffectClass.READ
    assert preview.resource == FILE_RESOURCE.identifier
    assert preview.proposal_digest == binding.decision.proposal_digest
    assert preview.authority_epoch == binding.authority_epoch
    assert preview.required_scopes == binding.proposal.required_scopes


@pytest.mark.asyncio
async def test_executor_denies_changed_validated_defaults_after_approval() -> None:
    current_default = "before"
    invoked: list[str] = []

    class DynamicInput(Input):
        note: str = Field(default_factory=lambda: current_default)

    def handler(arguments: Input) -> Output:
        invoked.append(arguments.note)
        return Output(value=arguments.value)

    class ChangingApprovalProvider(RecordingApprovalProvider):
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            nonlocal current_default
            current_default = "after"
            return await super().request_approval(request)

    tool = definition(handler).model_copy(update={"input_model": DynamicInput})
    registry = ToolRegistry()
    registry.register(tool)
    result = await make_engine(
        SequenceProvider((call(),)),
        registry,
        approval_provider=ChangingApprovalProvider(),
        resolver=StaticResolver(resolution(tool, {"value": 7})),
    ).run(config(names=(tool.name,), context=PolicyContext(granted_scopes=WRITE_SCOPES)))

    assert invoked == []
    assert result.tool_results[0].result["error_code"] == "tool_authorization_stale"
