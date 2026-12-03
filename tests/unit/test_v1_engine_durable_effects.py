"""Red-first engine fixtures for the trusted durable effect dispatch path.

These tests use a real temporary SQLite host with the measured emergency
reserve, a real single-writer effect journal, a fake trusted executor and a
scripted exact grant resolver. Nothing here contacts a provider or uses real
credentials. Only one exact controlled draft effect is proven.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
from yantra.runtime import (
    AgentExecutionEngine,
    AgentRunConfig,
    AgentRunResult,
    AgentTerminationReason,
    CancellationToken,
)
from yantra.runtime.durable_effects import ExecutorReceipt, SealedDispatch
from yantra.runtime.engine import ExactGrantResolution
from yantra.runtime.engine_durable_effects import (
    DurableEffectInvocation,
    PreparedEffectOperation,
)
from yantra.runtime.host import (
    LocalHost,
    LocalHostEffectConfig,
    LocalHostEffectSupport,
    LocalPersistenceMode,
)
from yantra.storage.disk_reserve import DiskReservePolicy, SpaceSample
from yantra.storage.effect_contract import (
    EffectBinding,
    EffectEvidence,
    EvidenceKind,
    ReceiptOutcome,
    UncertaintyReason,
)
from yantra.storage.effect_sql import TrustedAuthority as JournalAuthority
from yantra.storage.transitions import PersistenceCapabilities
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
from yantra.tools.approvals import ApprovalProvider, ApprovalRequest, approval_preview_digest
from yantra.tools.execution import canonical_json_digest
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    ExactGrant,
    GrantProposal,
    GrantSource,
    PolicyReason,
    ResourceKind,
    TrustedAuthority,
    default_effect_policy,
    proposal_digest,
)

OWNER = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT = UUID("00000000-0000-4000-8000-0000000000a2")
INSTANCE = UUID("00000000-0000-4000-8000-0000000000a3")
TASK = UUID("00000000-0000-4000-8000-0000000000a4")
HOLDER = UUID("00000000-0000-4000-8000-0000000000a8")
POLICY = "v1"
EPOCH = 4
ACCOUNT = "synthetic-account"
SCOPE = "mail.draft.create"
DRAFT_SCOPES = frozenset({SCOPE})
POLICY_MODEL = default_effect_policy()
RESOURCE = CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-0001")

MIB = 1024 * 1024
RESERVE = 1 * MIB
MARGIN = 1 * MIB
CHUNK = 64 * 1024
MAX_DEMAND = 4 * MIB


class Input(BaseModel):
    body: str


class Output(BaseModel):
    draft_id: str


class SequenceProvider:
    provider_id = "durable-test"
    capabilities = ProviderCapabilities(tool_calling=True, token_usage=True)

    def __init__(self, calls: Sequence[ToolCall]) -> None:
        self.calls = calls
        self.turns = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.turns += 1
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


class FixedAuthority:
    """Trusted host clock and authority source; held near the live clock."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def sample(self) -> JournalAuthority:
        return JournalAuthority(now=self.now, policy_version=POLICY, authority_epoch=EPOCH)


class VolumeModelProbe:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def __call__(self, path: str) -> SpaceSample:
        del path
        from yantra.storage.disk_reserve import DEFAULT_RESERVE_FILENAME

        present = (self.directory / DEFAULT_RESERVE_FILENAME).exists()
        available = 8 * MIB - (RESERVE if present else 0)
        return SpaceSample(
            available_bytes=max(0, available),
            device=int(os.stat(self.directory).st_dev),
        )


def reserve_config(directory: Path) -> object:
    from yantra.storage.sqlite import SQLiteReserveConfig

    return SQLiteReserveConfig(
        directory=directory,
        policy=DiskReservePolicy(
            reserve_bytes=RESERVE,
            safety_margin_bytes=MARGIN,
            write_chunk_bytes=CHUNK,
            max_demand_bytes=MAX_DEMAND,
        ),
        probe=VolumeModelProbe(directory),
        ordinary_demand_bytes=1 * MIB,
        critical_demand_bytes=1 * MIB,
    )


def principal() -> Principal:
    return Principal(
        owner_id=OWNER,
        tenant_id=TENANT,
        instance_id=INSTANCE,
        channel="local",
        policy_ref="local:none",
        trust_level=TrustLevel.STANDARD,
    )


def definition(handler: Callable[[Input], Output]) -> ToolDefinition:
    return ToolDefinition(
        name="mail.create_draft",
        version=1,
        input_model=Input,
        output_model=Output,
        executor=handler,
        execution_mode=ExecutionMode.SYNC,
        permission_scopes=DRAFT_SCOPES,
        risk_level=ToolRiskLevel.LOW,
        side_effect=SideEffect.IRREVERSIBLE,
    )


def call(body: str = "synthetic body") -> ToolCall:
    return ToolCall(call_id="call-1", name="mail.create_draft", arguments={"body": body})


def grant(source: GrantSource) -> ExactGrant:
    return ExactGrant(
        source=source,
        effect_class=EffectClass.EXTERNAL_WRITE,
        resource=RESOURCE,
        account=ACCOUNT,
        scopes=DRAFT_SCOPES,
        epoch=EPOCH,
        tool_name="mail.create_draft" if source is GrantSource.TOOL else None,
        tool_version=1 if source is GrantSource.TOOL else None,
    )


def proposal(tool: ToolDefinition, arguments: dict[str, Any]) -> GrantProposal:
    return GrantProposal(
        tool_name=tool.name,
        tool_version=tool.version,
        effect_class=EffectClass.EXTERNAL_WRITE,
        required_scopes=DRAFT_SCOPES,
        resource=RESOURCE,
        account=ACCOUNT,
        arguments_sha256=canonical_json_digest(arguments),
    )


def resolution(tool: ToolDefinition, arguments: dict[str, Any]) -> ExactGrantResolution:
    sources = (
        GrantSource.OWNER,
        GrantSource.AGENT,
        GrantSource.TOOL,
        GrantSource.TASK,
        GrantSource.CONNECTOR,
    )
    return ExactGrantResolution(
        proposal=proposal(tool, arguments),
        authority=TrustedAuthority(
            principal_id=OWNER,
            policy_version=POLICY,
            revocation_epoch=EPOCH,
            effect_policy=POLICY_MODEL,
            grants=tuple(grant(source) for source in sources),
            durable_effect_journal=True,
        ),
    )


class StaticResolver:
    def __init__(self, resolved: ExactGrantResolution) -> None:
        self.resolved = resolved

    def resolve(self, **_: object) -> ExactGrantResolution:
        return self.resolved


class ApprovingProvider:
    """Trusted approval provider that approves the exact request it is given."""

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        assert request.preview is not None
        return ApprovalDecision(
            request_id=request.request_id,
            status=ApprovalStatus.APPROVED,
            authorization_sha256=request.authorization_sha256,
            approver_principal_id=request.owner_id,
            approver_tenant_id=request.tenant_id,
            approver_instance_id=request.instance_id,
            execution_id=request.invocation_id,
            preview_sha256=approval_preview_digest(request.preview),
        )


class RecordingExecutor:
    """Trusted async executor that records the sealed dispatch it received."""

    def __init__(self, receipt: ExecutorReceipt) -> None:
        self._receipt = receipt
        self.calls: list[SealedDispatch] = []
        self.deadlines: list[float] = []

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        self.calls.append(dispatch)
        self.deadlines.append(deadline)
        return self._receipt


class Seam:
    """Trusted host seam backing the engine's durable dispatch path."""

    def __init__(self, executor: RecordingExecutor, authority: FixedAuthority) -> None:
        self._executor = executor
        self._authority = authority
        self.prepared: list[DurableEffectInvocation] = []

    def binding(
        self, *, principal: Principal, run_id: UUID, proposal: GrantProposal
    ) -> EffectBinding:
        return EffectBinding(
            owner_id=principal.owner_id,
            tenant_id=principal.tenant_id,
            run_id=run_id,
            task_id=TASK,
            account=proposal.account,
            policy_version=POLICY,
            authority_epoch=EPOCH,
        )

    def lease_holder_id(self) -> UUID:
        return HOLDER

    def utcnow(self) -> datetime:
        return self._authority.now

    def prepare(self, invocation: DurableEffectInvocation) -> PreparedEffectOperation:
        self.prepared.append(invocation)
        return PreparedEffectOperation(
            tool_name=invocation.tool_name,
            tool_version=invocation.tool_version,
            target=invocation.proposal.resource,
            invocation_id=invocation.invocation_id,
            proposal_digest=invocation.proposal_digest,
            arguments_sha256=invocation.arguments_sha256,
            executor=self._executor,
        )


def accepted_receipt(
    observed_at: datetime = datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
) -> ExecutorReceipt:
    return ExecutorReceipt(
        outcome=ReceiptOutcome.ACCEPTED,
        evidence=EffectEvidence(
            kind=EvidenceKind.PROVIDER_ACKNOWLEDGED,
            evidence_digest="c" * 64,
            observed_at=observed_at,
            provider_reference="provider-draft-1",
        ),
    )


def unknown_receipt(
    observed_at: datetime = datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
) -> ExecutorReceipt:
    return ExecutorReceipt(
        outcome=ReceiptOutcome.UNKNOWN,
        evidence=EffectEvidence(
            kind=EvidenceKind.DISPATCH_UNCERTAIN,
            evidence_digest="d" * 64,
            observed_at=observed_at,
            trusted_executor=True,
        ),
        uncertainty_reason=UncertaintyReason.OUTBOUND_ACCEPTANCE_UNKNOWN,
    )


def config() -> AgentRunConfig:
    return AgentRunConfig(
        model="durable-test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="draft it"),)),),
        max_steps=3,
        max_tool_calls=2,
        timeout_seconds=5,
        tool_names=("mail.create_draft",),
        permission_context=PolicyContext(granted_scopes=DRAFT_SCOPES),
        allow_legacy_unscoped_tools=False,
    )


def make_engine(
    provider: SequenceProvider,
    registry: ToolRegistry,
    resolver: StaticResolver,
    *,
    seam: Seam | None,
    active: Principal,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        registry,
        principal=active,
        approval_provider=cast(ApprovalProvider, ApprovingProvider()),
        exact_grant_resolver=cast(Any, resolver),
        durable_effect_dispatch=cast(Any, seam),
    )


async def open_host(tmp_path: Path, authority: FixedAuthority) -> LocalHost:
    return await LocalHost.open(
        principal=principal(),
        data_directory=tmp_path,
        effects=LocalHostEffectConfig(
            authority=authority,
            reserve=cast(Any, reserve_config(tmp_path)),
        ),
    )


@pytest.mark.asyncio
async def test_exactly_approved_draft_settles_only_after_abc(tmp_path: Path) -> None:
    direct_calls: list[dict[str, Any]] = []

    def handler(arguments: Input) -> Output:
        direct_calls.append(arguments.model_dump())
        return Output(draft_id="unexpected")

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    authority = FixedAuthority(datetime.now(UTC) - timedelta(seconds=1))
    provider = SequenceProvider((call(),))
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))
    executor = RecordingExecutor(accepted_receipt(observed_at=authority.now))

    host = await open_host(tmp_path, authority)
    try:
        seam = Seam(executor, authority)
        engine = make_engine(provider, registry, resolver, seam=seam, active=active)
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    assert result.tool_results
    observation = result.tool_results[0]
    assert observation.is_error is False
    assert observation.result == {"effect": "settled", "outcome": "accepted"}
    assert direct_calls == []  # the direct in-process handler never ran
    assert len(executor.calls) == 1
    dispatched = executor.calls[0]
    assert dispatched.target == RESOURCE
    assert dispatched.operation == "mail.create_draft"
    assert dispatched.proposal_digest == proposal_digest(
        proposal(tool, {"body": "synthetic body"}), POLICY
    )


@pytest.mark.asyncio
async def test_valid_unknown_receipt_is_error_shaped_and_not_success(tmp_path: Path) -> None:
    tool = definition(lambda arguments: Output(draft_id="unexpected"))
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    authority = FixedAuthority(datetime.now(UTC) - timedelta(seconds=1))
    provider = SequenceProvider((call(),))
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))
    executor = RecordingExecutor(unknown_receipt(observed_at=authority.now))

    host = await open_host(tmp_path, authority)
    try:
        seam = Seam(executor, authority)
        engine = make_engine(provider, registry, resolver, seam=seam, active=active)
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    assert_unknown_terminal(result)
    observation = result.tool_results[0]
    assert observation.is_error is True
    assert observation.result["error_code"] == "tool_effect_uncertain"  # type: ignore[index]
    assert observation.result["effect"] == "unknown"  # type: ignore[index]
    assert observation.result["outcome"] is None  # type: ignore[index]
    assert len(executor.calls) == 1


@pytest.mark.asyncio
async def test_capability_withdrawn_fails_closed_without_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = definition(lambda arguments: Output(draft_id="unexpected"))
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    authority = FixedAuthority(datetime.now(UTC) - timedelta(seconds=1))
    provider = SequenceProvider((call(),))
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))
    executor = RecordingExecutor(accepted_receipt())
    withdrawn = PersistenceCapabilities(
        durable=True,
        atomic_transitions=True,
        durable_effect_journal=False,
        schema_version=1,
    )

    async def capability(self: LocalHostEffectSupport) -> PersistenceCapabilities:
        del self
        return withdrawn

    monkeypatch.setattr(LocalHostEffectSupport, "capability", capability)
    host = await open_host(tmp_path, authority)
    try:
        seam = Seam(executor, authority)
        engine = make_engine(provider, registry, resolver, seam=seam, active=active)
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    observation = result.tool_results[0]
    assert observation.is_error is True
    assert observation.result["error_code"] == "tool_effect_unavailable"  # type: ignore[index]
    assert executor.calls == []
    assert seam.prepared == []


@pytest.mark.asyncio
async def test_mismatched_trusted_binding_never_dispatches(tmp_path: Path) -> None:
    direct_calls: list[int] = []

    def handler(arguments: Input) -> Output:
        direct_calls.append(1)
        return Output(draft_id="unexpected")

    class MismatchedSeam(Seam):
        def binding(
            self, *, principal: Principal, run_id: UUID, proposal: GrantProposal
        ) -> EffectBinding:
            return (
                super()
                .binding(principal=principal, run_id=run_id, proposal=proposal)
                .model_copy(update={"authority_epoch": EPOCH + 1})
            )

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    authority = FixedAuthority(datetime.now(UTC) - timedelta(seconds=1))
    provider = SequenceProvider((call(),))
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))
    executor = RecordingExecutor(accepted_receipt(observed_at=authority.now))

    host = await open_host(tmp_path, authority)
    try:
        seam = MismatchedSeam(executor, authority)
        engine = make_engine(provider, registry, resolver, seam=seam, active=active)
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    observation = result.tool_results[0]
    assert observation.is_error is True
    assert observation.result["error_code"] == "tool_effect_unavailable"  # type: ignore[index]
    assert executor.calls == []
    assert direct_calls == []


@pytest.mark.asyncio
async def test_no_durable_seam_fails_closed_before_approval_or_dispatch(tmp_path: Path) -> None:
    direct_calls: list[int] = []

    def handler(arguments: Input) -> Output:
        direct_calls.append(1)
        return Output(draft_id="unexpected")

    tool = definition(handler)
    registry = ToolRegistry()
    registry.register(tool)
    active = principal()
    provider = SequenceProvider((call(),))
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))

    host = await open_host(tmp_path, FixedAuthority(datetime.now(UTC) - timedelta(seconds=1)))
    try:
        engine = make_engine(provider, registry, resolver, seam=None, active=active)
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    observation = result.tool_results[0]
    assert observation.is_error is True
    assert observation.result["error_code"] == "tool_not_permitted"  # type: ignore[index]
    assert observation.result["policy_reason"] == PolicyReason.DURABILITY_UNAVAILABLE.value  # type: ignore[index]
    assert direct_calls == []


class BlockingExecutor(RecordingExecutor):
    """Executor that enters the boundary and never returns on its own."""

    def __init__(self) -> None:
        super().__init__(accepted_receipt())
        self.entered = asyncio.Event()

    async def execute(self, dispatch: SealedDispatch, *, deadline: float) -> ExecutorReceipt:
        self.calls.append(dispatch)
        self.entered.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def fixture(
    handler: Callable[[Input], Output] | None = None,
) -> tuple[ToolDefinition, ToolRegistry, StaticResolver, FixedAuthority]:
    tool = definition(handler or (lambda arguments: Output(draft_id="unexpected")))
    registry = ToolRegistry()
    registry.register(tool)
    resolver = StaticResolver(resolution(tool, {"body": "synthetic body"}))
    return tool, registry, resolver, FixedAuthority(datetime.now(UTC) - timedelta(seconds=1))


async def persisted_state(host: LocalHost, result: AgentRunResult) -> RunState:
    events = await host.storage.list_events(result.session_id, run_id=result.run_id)
    return events[-1].state


def assert_unknown_terminal(result: AgentRunResult) -> None:
    assert result.state is RunState.OUTCOME_UNKNOWN
    assert result.termination_reason is AgentTerminationReason.TOOL_FAILURE
    assert result.error_code == "tool_effect_uncertain"


@pytest.mark.asyncio
async def test_unknown_receipt_ends_run_without_sibling_or_model_turn(tmp_path: Path) -> None:
    _, registry, resolver, authority = fixture()
    sibling = ToolCall(call_id="call-2", name="mail.create_draft", arguments=call().arguments)
    provider = SequenceProvider((call(), sibling))
    executor = RecordingExecutor(unknown_receipt(observed_at=authority.now))

    host = await open_host(tmp_path, authority)
    try:
        engine = make_engine(
            provider, registry, resolver, seam=Seam(executor, authority), active=principal()
        )
        result = await engine.run_with_host(host, config())
        stored = await persisted_state(host, result)
    finally:
        await host.close()

    assert_unknown_terminal(result)
    assert stored is RunState.OUTCOME_UNKNOWN
    assert provider.turns == 1
    assert len(executor.calls) == 1
    assert len(result.tool_results) == 1


@pytest.mark.asyncio
async def test_cancellation_inside_executor_is_not_reported_as_cancelled(tmp_path: Path) -> None:
    _, registry, resolver, authority = fixture()
    executor = BlockingExecutor()
    token = CancellationToken()

    host = await open_host(tmp_path, authority)
    try:
        engine = make_engine(
            SequenceProvider((call(),)),
            registry,
            resolver,
            seam=Seam(executor, authority),
            active=principal(),
        )
        running = asyncio.create_task(engine.run_with_host(host, config(), cancellation=token))
        await asyncio.wait_for(executor.entered.wait(), timeout=5)
        token.cancel()
        result = await running
        stored = await persisted_state(host, result)
    finally:
        await host.close()

    assert_unknown_terminal(result)
    assert stored is RunState.OUTCOME_UNKNOWN
    assert len(executor.calls) == 1


@pytest.mark.asyncio
async def test_deadline_inside_executor_is_not_reported_as_safe_timeout(tmp_path: Path) -> None:
    _, registry, resolver, authority = fixture()
    executor = BlockingExecutor()

    host = await open_host(tmp_path, authority)
    try:
        engine = make_engine(
            SequenceProvider((call(),)),
            registry,
            resolver,
            seam=Seam(executor, authority),
            active=principal(),
        )
        result = await engine.run_with_host(
            host, config().model_copy(update={"timeout_seconds": 1.5})
        )
        stored = await persisted_state(host, result)
    finally:
        await host.close()

    assert_unknown_terminal(result)
    assert stored is RunState.OUTCOME_UNKNOWN
    assert len(executor.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("backing", ["no_host", "no_effects", "memory"])
async def test_host_without_durable_effects_denies_before_dispatch(
    tmp_path: Path, backing: str
) -> None:
    _, registry, resolver, authority = fixture()
    executor = RecordingExecutor(accepted_receipt())
    seam = Seam(executor, authority)
    engine = make_engine(
        SequenceProvider((call(),)), registry, resolver, seam=seam, active=principal()
    )

    if backing == "no_host":
        result = await engine.run(config())
    else:
        host = await LocalHost.open(
            principal=principal(),
            data_directory=tmp_path if backing == "no_effects" else None,
            mode=LocalPersistenceMode.SQLITE
            if backing == "no_effects"
            else LocalPersistenceMode.MEMORY,
        )
        try:
            result = await engine.run_with_host(host, config())
        finally:
            await host.close()

    observation = result.tool_results[0]
    assert observation.result["policy_reason"] == PolicyReason.DURABILITY_UNAVAILABLE.value  # type: ignore[index]
    assert seam.prepared == []
    assert executor.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wrong_target", "replaced_registration"])
async def test_unmatched_prepared_operation_never_dispatches(tmp_path: Path, fault: str) -> None:
    _, registry, resolver, authority = fixture()
    executor = RecordingExecutor(accepted_receipt(observed_at=authority.now))

    class FaultySeam(Seam):
        def prepare(self, invocation: DurableEffectInvocation) -> PreparedEffectOperation:
            operation = super().prepare(invocation)
            if fault == "wrong_target":
                return replace(
                    operation,
                    target=CanonicalResource(kind=ResourceKind.MAIL_DRAFT, identifier="draft-9999"),
                )
            registry.unregister("mail.create_draft")
            registry.register(definition(lambda arguments: Output(draft_id="replacement")))
            return operation

    host = await open_host(tmp_path, authority)
    try:
        engine = make_engine(
            SequenceProvider((call(),)),
            registry,
            resolver,
            seam=FaultySeam(executor, authority),
            active=principal(),
        )
        result = await engine.run_with_host(host, config())
    finally:
        await host.close()

    observation = result.tool_results[0]
    assert observation.result["error_code"] == "tool_effect_unavailable"  # type: ignore[index]
    assert executor.calls == []
    assert result.state is not RunState.OUTCOME_UNKNOWN
