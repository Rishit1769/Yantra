"""Red-first tests for the public Python SDK runtime facade (§23.1, §23.3).

All runs use the deterministic offline quickstart provider/tool wiring; no
test opens a network connection or reads credentials.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel

from yantra.core.contracts import ProviderCapabilities
from yantra.core.events import ExecutionEvent, RunCreatedEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState
from yantra.devtools.quickstart import (
    CalculatorInput,
    CalculatorOutput,
    OfflineQuickstartProvider,
)
from yantra.providers.base import ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import (
    AgentExecutionEngine,
    AgentRunConfig,
    AgentTerminationReason,
)
from yantra.sdk import (
    PendingApprovalProvider,
    RuntimeConfig,
    SdkApprovalError,
    SdkAuthorizationError,
    SdkError,
    YantraRuntime,
)
from yantra.storage.base import SessionRecord, Storage
from yantra.storage.memory import InMemoryStorage
from yantra.tools import (
    ApprovalRequest,
    ExecutionMode,
    PolicyEffect,
    PolicyReason,
    SideEffect,
    ToolDefinition,
    ToolRegistry,
    ToolRiskLevel,
)
from yantra.tools.approvals import approval_preview_digest, compose_approval_preview


def _principal() -> Principal:
    owner_id = uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _user_message(text: str = "hello") -> Message:
    return Message(role=MessageRole.USER, content=(TextContent(text=text),))


def _offline_engine(principal: Principal) -> tuple[AgentExecutionEngine, OfflineQuickstartProvider]:
    provider = OfflineQuickstartProvider()
    providers = ProviderRegistry()
    providers.register(provider, display_name="Offline demonstration", is_local=True)
    gateway = ModelGateway(providers, default_model="offline-demo/calculator")
    tools = ToolRegistry()

    def add(arguments: CalculatorInput) -> CalculatorOutput:
        return CalculatorOutput(total=arguments.left + arguments.right)

    tools.register(
        ToolDefinition(
            name="calculator.add",
            description="Add two integers.",
            input_model=CalculatorInput,
            output_model=CalculatorOutput,
            executor=add,
            execution_mode=ExecutionMode.SYNC,
            side_effect=SideEffect.READ_ONLY,
        )
    )
    return AgentExecutionEngine(gateway, tools, principal=principal), provider


def _engine_with_provider(principal: Principal, provider: object) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers, default_model="test/model"),
        ToolRegistry(),
        principal=principal,
    )


def _sequence(event: dict[str, object]) -> int:
    value = event["sequence"]
    assert isinstance(value, int)
    return value


def _run_config(session_id: UUID) -> AgentRunConfig:
    return AgentRunConfig(
        model="offline-demo/calculator",
        messages=(_user_message("Calculate 12 + 8 and explain the result."),),
        max_steps=3,
        max_tool_calls=1,
        timeout_seconds=5,
        tool_names=("calculator.add",),
        session_id=session_id,
    )


class _WaitingProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=False, token_usage=True, cancellation=True)

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.started.set()
        await asyncio.sleep(30)
        raise AssertionError("the provider must be cancelled before it returns")


class _TrackingStorage:
    """Delegating storage wrapper that records ownership close."""

    def __init__(self, inner: Storage) -> None:
        self._inner = inner
        self.closed = False

    async def create_session(self, session: SessionRecord) -> None:
        await self._inner.create_session(session)

    async def get_session(self, session_id: UUID) -> SessionRecord:
        return await self._inner.get_session(session_id)

    async def append_message(self, session_id: UUID, message: Message) -> None:
        await self._inner.append_message(session_id, message)

    async def list_messages(self, session_id: UUID) -> tuple[Message, ...]:
        return await self._inner.list_messages(session_id)

    async def append_event(self, event: ExecutionEvent) -> None:
        await self._inner.append_event(event)

    async def list_events(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        after_sequence: int = 0,
    ) -> tuple[ExecutionEvent, ...]:
        return await self._inner.list_events(
            session_id, run_id=run_id, after_sequence=after_sequence
        )

    async def transition(self, request: object) -> object:
        inner = cast(Any, self._inner)
        result: object = await inner.transition(request)
        return result

    async def close(self) -> None:
        self.closed = True


async def test_sdk_offline_cycle_streams_ordered_events_and_result() -> None:
    principal = _principal()
    engine, provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )

    async with YantraRuntime(config) as runtime:
        session = await runtime.sessions.create(principal=principal)
        handle = await runtime.start(
            agent=_run_config(session.session_id),
            principal=principal,
            session=session.session_id,
            objective="Review repository",
        )
        events = [event async for event in handle.events()]
        result = await handle.result()

        assert result.state is RunState.COMPLETED
        assert result.termination_reason is AgentTerminationReason.FINAL_RESPONSE
        assert result.output == "12 + 8 = 20. The sum is 20."
        assert len(provider.requests) == 2
        sequences = [_sequence(event) for event in events]
        assert sequences == list(range(1, len(events) + 1))
        assert events[-1]["event_type"] == "run.transition"
        assert events[-1]["state"] == "completed"
        assert handle.cursor == sequences[-1]


async def test_sdk_start_from_definition_uses_objective_and_tools() -> None:
    principal = _principal()
    engine, provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)

    class _Definition:
        model = "offline-demo/calculator"
        tools = frozenset({"calculator.add"})
        max_steps = 3
        max_tool_calls = 1
        timeout_seconds = 5

    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )
    async with YantraRuntime(config) as runtime:
        session = await runtime.sessions.create(principal=principal)
        handle = await runtime.start(
            agent=_Definition(),
            principal=principal,
            session=session.session_id,
            objective="Calculate 12 + 8.",
        )
        result = await handle.result()
        assert result.state is RunState.COMPLETED
        assert len(provider.requests) == 2
        message = provider.requests[0].messages[-1]
        assert message.role is MessageRole.USER
        assert any(
            isinstance(block, TextContent) and block.text == "Calculate 12 + 8."
            for block in message.content
        )


async def test_sdk_attach_from_cursor_yields_only_later_events_without_new_run() -> None:
    principal = _principal()
    engine, provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )

    async with YantraRuntime(config) as runtime:
        session = await runtime.sessions.create(principal=principal)
        handle = await runtime.start(
            agent=_run_config(session.session_id),
            principal=principal,
            session=session.session_id,
        )
        events = [event async for event in handle.events()]
        await handle.result()
        assert len(provider.requests) == 2

        attached = await runtime.attach(handle.run_id, session.session_id, 2, principal=principal)
        later = [event async for event in attached.events()]
        assert [_sequence(event) for event in later] == [
            _sequence(event) for event in events if _sequence(event) > 2
        ]
        assert attached.cursor == events[-1]["sequence"]
        assert len(provider.requests) == 2


async def test_sdk_cancel_produces_cancelled_terminal() -> None:
    principal = _principal()
    provider = _WaitingProvider()
    engine = _engine_with_provider(principal, provider)
    storage = InMemoryStorage().bind_principal(principal)
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )
    async with YantraRuntime(config) as runtime:
        session = await runtime.sessions.create(principal=principal)
        run_config = AgentRunConfig(
            model="test/model",
            messages=(_user_message(),),
            timeout_seconds=30,
            session_id=session.session_id,
        )
        handle = await runtime.start(
            agent=run_config, principal=principal, session=session.session_id
        )
        await provider.started.wait()
        handle.cancel()
        result = await handle.result()
        events = [event async for event in handle.events()]
        assert result.state is RunState.CANCELLED
        assert result.termination_reason is AgentTerminationReason.CANCELLED
        assert events[-1]["state"] == "cancelled"


def _approval_request(principal: Principal) -> ApprovalRequest:
    class _WriteInput(BaseModel):
        value: int

    class _WriteOutput(BaseModel):
        value: int

    def write(arguments: _WriteInput) -> _WriteOutput:
        return _WriteOutput(value=arguments.value)

    tool = ToolDefinition(
        name="demo.write",
        description="Write a value.",
        input_model=_WriteInput,
        output_model=_WriteOutput,
        executor=write,
        execution_mode=ExecutionMode.SYNC,
        side_effect=SideEffect.REVERSIBLE,
    )
    invocation_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(seconds=60)
    arguments_sha256 = "a" * 64
    validated = tool.validate_input({"value": 1})
    preview = compose_approval_preview(
        definition=tool,
        validated_arguments=validated,
        invocation_id=invocation_id,
        arguments_sha256=arguments_sha256,
        expires_at=expires_at,
    )
    return ApprovalRequest(
        request_id=uuid4(),
        run_id=uuid4(),
        session_id=uuid4(),
        invocation_id=invocation_id,
        tool_name=tool.name,
        definition_identity=id(tool),
        required_scopes=frozenset(),
        risk_level=ToolRiskLevel.LOW,
        policy_effect=PolicyEffect.APPROVAL_REQUIRED,
        policy_reason=PolicyReason.APPROVAL_REQUIRED,
        arguments_sha256=arguments_sha256,
        authorization_sha256="b" * 64,
        expires_at=expires_at,
        owner_id=principal.owner_id,
        tenant_id=principal.tenant_id,
        instance_id=principal.instance_id,
        preview=preview,
    )


async def test_sdk_resolve_approval_refuses_wrong_digest_and_principal() -> None:
    principal = _principal()
    foreign = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    broker = PendingApprovalProvider()
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        approval_provider=broker,
        poll_interval_seconds=0.01,
    )

    async with YantraRuntime(config) as runtime:
        request = _approval_request(principal)
        assert request.preview is not None
        digest = approval_preview_digest(request.preview)
        pending = asyncio.create_task(broker.request_approval(request))
        try:
            await asyncio.sleep(0)
            with pytest.raises(SdkApprovalError):
                await runtime.resolve_approval(
                    request.request_id,
                    principal=principal,
                    expected_digest="0" * 64,
                    decision="approve",
                )
            with pytest.raises(SdkAuthorizationError):
                await runtime.resolve_approval(
                    request.request_id,
                    principal=foreign,
                    expected_digest=digest,
                    decision="approve",
                )
            decision = await runtime.resolve_approval(
                request.request_id,
                principal=principal,
                expected_digest=digest,
                decision="approve",
            )
            assert await pending == decision
            assert decision.preview_sha256 == digest
            assert decision.approver_principal_id == principal.owner_id
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)


async def test_sdk_foreign_principal_is_refused_for_create_start_and_attach() -> None:
    principal = _principal()
    foreign = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )

    async with YantraRuntime(config) as runtime:
        with pytest.raises(SdkAuthorizationError):
            await runtime.sessions.create(principal=foreign)
        session = await runtime.sessions.create(principal=principal)
        with pytest.raises(SdkAuthorizationError):
            await runtime.start(
                agent=_run_config(session.session_id),
                principal=foreign,
                session=session.session_id,
            )
        with pytest.raises(SdkAuthorizationError):
            await runtime.attach(uuid4(), session.session_id, 0, principal=foreign)


async def test_sdk_context_exit_closes_owned_components() -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    closed: list[bool] = []

    async def fake_aclose() -> None:
        closed.append(True)

    engine.aclose = fake_aclose  # type: ignore[method-assign]
    storage = _TrackingStorage(InMemoryStorage().bind_principal(principal))
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine_factory=lambda: engine,
        owns_storage=True,
        poll_interval_seconds=0.01,
    )
    async with YantraRuntime(config) as runtime:
        await runtime.sessions.create(principal=principal)
    assert closed == [True]
    assert storage.closed is True
    with pytest.raises(SdkError):
        await runtime.sessions.create(principal=principal)


async def test_sdk_event_stream_redacts_sensitive_metadata() -> None:
    principal = _principal()
    engine, _provider = _offline_engine(principal)
    storage = InMemoryStorage().bind_principal(principal)
    config = RuntimeConfig(
        storage=storage,
        principal=principal,
        engine=engine,
        poll_interval_seconds=0.01,
    )
    async with YantraRuntime(config) as runtime:
        session = await runtime.sessions.create(principal=principal)
        run_id = uuid4()
        await storage.append_event(
            RunCreatedEvent(
                session_id=session.session_id,
                run_id=run_id,
                sequence=1,
                agent_id="sdk.test",
                metadata={"api_key": "must-not-leak", "note": "Bearer secret-token"},
            )
        )
        attached = await runtime.attach(run_id, session.session_id, 0, principal=principal)
        events = [event async for event in attached.events()]
        assert events[0]["metadata"] == {
            "api_key": "[REDACTED]",
            "note": "Bearer [REDACTED]",
        }
