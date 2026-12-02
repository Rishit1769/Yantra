"""Focused tests for host-backed run state and transition persistence.

Each test drives the real engine with an offline scripted provider. Durable
cases use an explicit temporary SQLite host; failure-ordering cases use a
bounded in-process stand-in so the failure point is exact.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import (
    ConfigurationError,
    ProviderError,
    ProviderTimeoutError,
    RecordNotFoundError,
    StorageConflictError,
)
from yantra.core.events import (
    RunTransitionEvent,
    deserialize_event,
    read_event_observation,
    serialize_event,
)
from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState, is_terminal_state
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import (
    DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS,
    AgentExecutionEngine,
    AgentRunConfig,
    AgentTerminationReason,
    CancellationToken,
    LocalHost,
    LocalHostClosedError,
    LocalPersistenceMode,
    RunSettlementUncertainError,
)
from yantra.runtime.admission import AdmissionScheduler, ResourceVector
from yantra.storage.base import SessionRecord
from yantra.storage.transitions import TransitionRequest, TransitionResult
from yantra.tools import ToolRegistry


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


def _config(
    *,
    run_id: UUID | None = None,
    session_id: UUID | None = None,
    timeout_seconds: float = 30.0,
) -> AgentRunConfig:
    return AgentRunConfig(
        model="test/model",
        messages=(_user_message(),),
        timeout_seconds=timeout_seconds,
        run_id=run_id or uuid4(),
        session_id=session_id or uuid4(),
    )


class _ScriptedProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=False, token_usage=True, cancellation=True)

    def __init__(self, text: str = "done") -> None:
        self._text = text
        self.calls: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return ModelResponse(
            request_id=request.request_id,
            provider_id="test",
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text=self._text),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )


class _WaitingProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=False, token_usage=True, cancellation=True)

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.calls = 0

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        self.started.set()
        await asyncio.sleep(30)
        raise AssertionError("the provider must be cancelled before it returns")


def _engine(
    provider: Any,
    *,
    principal: Principal | None = None,
    scheduler: AdmissionScheduler | None = None,
    settlement_allowance_seconds: float = DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        principal=principal,
        admission=scheduler,
        terminal_settlement_allowance_seconds=settlement_allowance_seconds,
    )


class _StubStorage:
    """In-process transition stand-in with a caller-selected failure point."""

    def __init__(self, *, fail_when: Callable[[TransitionRequest], bool]) -> None:
        self.sessions: dict[UUID, SessionRecord] = {}
        self.transitions: list[TransitionRequest] = []
        self._fail_when = fail_when

    async def get_session(self, session_id: UUID) -> SessionRecord:
        try:
            return self.sessions[session_id]
        except KeyError:
            raise RecordNotFoundError("session was not found") from None

    async def create_session(self, session: SessionRecord) -> None:
        self.sessions[session.session_id] = session

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        self.transitions.append(request)
        if self._fail_when(request):
            raise StorageConflictError("simulated persistence failure")
        return TransitionResult.from_request(request)


class _StalledStorage(_StubStorage):
    """Transition stand-in that can park a storage await until released."""

    def __init__(
        self,
        *,
        stall_session: bool = False,
        stall_transition: Callable[[TransitionRequest], bool] | None = None,
    ) -> None:
        super().__init__(fail_when=lambda request: False)
        self._stall_session = stall_session
        self._stall_transition = stall_transition
        self.session_entered = asyncio.Event()
        self.release_session = asyncio.Event()
        self.transition_entered = asyncio.Event()
        self.transition_cancelled = asyncio.Event()
        self.release_transition = asyncio.Event()

    async def get_session(self, session_id: UUID) -> SessionRecord:
        if self._stall_session:
            self.session_entered.set()
            await self.release_session.wait()
        return await super().get_session(session_id)

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        self.transitions.append(request)
        if self._stall_transition is not None and self._stall_transition(request):
            self.transition_entered.set()
            try:
                await self.release_transition.wait()
            except asyncio.CancelledError:
                self.transition_cancelled.set()
                raise
        return TransitionResult.from_request(request)


class _StubHost:
    def __init__(self, principal: Principal, storage: _StubStorage) -> None:
        self.principal = principal
        self.storage = storage
        self.closed = False


async def _durable_events(
    host: LocalHost, config: AgentRunConfig
) -> tuple[RunTransitionEvent, ...]:
    events = await host.storage.list_events(config.session_id, run_id=config.run_id)
    assert all(isinstance(event, RunTransitionEvent) for event in events)
    return tuple(event for event in events if isinstance(event, RunTransitionEvent))


def test_run_transition_event_round_trips_with_bounded_metadata() -> None:
    event = RunTransitionEvent(
        session_id=uuid4(),
        run_id=uuid4(),
        sequence=1,
        activity="run_queued",
        state=RunState.QUEUED,
    )
    restored = deserialize_event(serialize_event(event))
    assert restored == event
    observed = read_event_observation(serialize_event(event))
    assert observed.known is True
    assert observed.event_type == "run.transition"

    with pytest.raises(ValueError):
        RunTransitionEvent(
            session_id=uuid4(),
            run_id=uuid4(),
            sequence=1,
            activity="x" * 65,
            state=RunState.QUEUED,
        )


async def test_host_backed_run_persists_ordered_transitions_and_final_state(
    tmp_path: Path,
) -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    config = _config()
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        result = await engine.run_with_host(host, config)

        assert result.state is RunState.COMPLETED
        assert result.termination_reason is AgentTerminationReason.FINAL_RESPONSE
        assert len(provider.calls) == 1
        session = await host.storage.get_session(config.session_id)
        assert session.session_id == config.session_id

        events = await _durable_events(host, config)
        assert [event.sequence for event in events] == list(range(1, len(events) + 1))
        assert [(event.activity, event.state) for event in events] == [
            ("run_queued", RunState.QUEUED),
            ("run_started", RunState.RUNNING),
            ("model_waiting", RunState.WAITING_FOR_MODEL),
            ("model_received", RunState.RUNNING),
            ("run_completed", RunState.COMPLETED),
        ]
        assert events[-1].state is result.state
        # The durable sequence carries no prompt text or model output.
        for event in events:
            payload = event.model_dump_json()
            assert "hello" not in payload
            assert "done" not in payload
        # Diagnostic trace entries are not the durable event cursor.
        assert len(result.trace) > len(events)
        assert result.trace[-1].sequence > events[-1].sequence
    finally:
        await host.close()

    reopened = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        reopened_events = await _durable_events(reopened, config)
        assert [event.model_dump() for event in reopened_events] == [
            event.model_dump() for event in events
        ]
        assert reopened_events[-1].state is RunState.COMPLETED
    finally:
        await reopened.close()


async def test_legacy_direct_run_is_unchanged_without_a_host() -> None:
    provider = _ScriptedProvider()
    engine = _engine(provider)
    config = _config()

    result = await engine.run(config)

    assert result.state is RunState.COMPLETED
    assert len(provider.calls) == 1
    assert result.trace[0].event == "run_queued"
    assert [entry.state for entry in result.trace if entry.event == "run_queued"] == [
        RunState.QUEUED
    ]


async def test_run_accepts_an_explicit_host_keyword(tmp_path: Path) -> None:
    principal = _principal()
    engine = _engine(_ScriptedProvider(), principal=principal)
    config = _config()
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        result = await engine.run(config, host=host)
        assert result.state is RunState.COMPLETED
        assert len(await _durable_events(host, config)) == 5
    finally:
        await host.close()


async def test_memory_host_run_keeps_transitions_in_process_only() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    config = _config()
    host = await LocalHost.open(principal=principal, mode=LocalPersistenceMode.MEMORY)
    try:
        result = await engine.run_with_host(host, config)
        assert result.state is RunState.COMPLETED
        assert host.capabilities.durable is False
        events = await _durable_events(host, config)
        assert events[-1].state is RunState.COMPLETED
    finally:
        await host.close()

    second = await LocalHost.open(principal=principal, mode=LocalPersistenceMode.MEMORY)
    try:
        with pytest.raises(RecordNotFoundError):
            await second.storage.get_session(config.session_id)
    finally:
        await second.close()


async def test_closed_host_is_rejected_before_provider_invocation(tmp_path: Path) -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    await host.close()

    with pytest.raises(LocalHostClosedError):
        await engine.run_with_host(host, _config())
    assert provider.calls == []


async def test_mismatched_host_principal_is_rejected_before_provider() -> None:
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=_principal())
    storage = _StubStorage(fail_when=lambda request: False)
    host = _StubHost(_principal(), storage)

    with pytest.raises(ConfigurationError):
        await engine.run_with_host(host, _config())  # type: ignore[arg-type]
    assert provider.calls == []
    assert storage.transitions == []


async def test_startup_persistence_failure_blocks_the_provider() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    storage = _StubStorage(fail_when=lambda request: True)
    host = _StubHost(principal, storage)

    with pytest.raises(StorageConflictError):
        await engine.run_with_host(host, _config())  # type: ignore[arg-type]
    assert provider.calls == []
    assert len(storage.transitions) == 1


async def test_reused_run_id_is_rejected_by_cas_before_the_second_provider(
    tmp_path: Path,
) -> None:
    principal = _principal()
    run_id = uuid4()
    session_id = uuid4()
    config = _config(run_id=run_id, session_id=session_id)
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        first = await _engine(_ScriptedProvider(), principal=principal).run_with_host(host, config)
        assert first.state is RunState.COMPLETED
        events = await _durable_events(host, config)
        assert len(events) == 5

        second_provider = _ScriptedProvider()
        second_engine = _engine(second_provider, principal=principal)
        with pytest.raises(StorageConflictError):
            await second_engine.run_with_host(host, config)
        assert second_provider.calls == []
        assert len(await _durable_events(host, config)) == 5
    finally:
        await host.close()


async def test_foreign_principal_cannot_reuse_a_run_id(tmp_path: Path) -> None:
    owner = _principal()
    foreign = _principal()
    run_id = uuid4()
    host = await LocalHost.open(principal=owner, data_directory=tmp_path)
    try:
        await _engine(_ScriptedProvider(), principal=owner).run_with_host(
            host, _config(run_id=run_id)
        )
    finally:
        await host.close()

    foreign_host = await LocalHost.open(principal=foreign, data_directory=tmp_path)
    try:
        foreign_provider = _ScriptedProvider()
        with pytest.raises(StorageConflictError):
            await _engine(foreign_provider, principal=foreign).run_with_host(
                foreign_host, _config(run_id=run_id)
            )
        assert foreign_provider.calls == []
    finally:
        await foreign_host.close()


async def test_terminal_commit_failure_is_typed_and_releases_admission() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    scheduler = AdmissionScheduler(ResourceVector(execution=1))
    engine = _engine(provider, principal=principal, scheduler=scheduler)
    storage = _StubStorage(fail_when=lambda request: is_terminal_state(request.next_state))
    host = _StubHost(principal, storage)

    with pytest.raises(StorageConflictError):
        await engine.run_with_host(host, _config())  # type: ignore[arg-type]

    assert len(provider.calls) == 1
    assert storage.transitions[-1].next_state is RunState.COMPLETED
    snapshot = await scheduler.snapshot()
    assert snapshot.active_leases == 0
    assert snapshot.queued == 0
    assert snapshot.reserved == ResourceVector()


async def test_cancellation_persists_the_cancelled_terminal(tmp_path: Path) -> None:
    principal = _principal()
    provider = _WaitingProvider()
    engine = _engine(provider, principal=principal)
    config = _config()
    token = CancellationToken()
    host = await LocalHost.open(principal=principal, data_directory=tmp_path)
    try:
        task = asyncio.create_task(engine.run_with_host(host, config, cancellation=token))
        await provider.started.wait()
        token.cancel()
        result = await task

        assert result.state is RunState.CANCELLED
        assert result.termination_reason is AgentTerminationReason.CANCELLED
        events = await _durable_events(host, config)
        assert events[-1].activity == "run_cancelled"
        assert events[-1].state is RunState.CANCELLED
    finally:
        await host.close()


async def test_run_deadline_bounds_a_stalled_session_lookup() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    storage = _StalledStorage(stall_session=True)
    host = _StubHost(principal, storage)

    with pytest.raises(TimeoutError):
        await engine.run_with_host(host, _config(timeout_seconds=0.05))  # type: ignore[arg-type]

    assert storage.session_entered.is_set() is True
    assert provider.calls == []
    assert storage.transitions == []


async def test_run_deadline_bounds_a_stalled_nonterminal_transition() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal)
    storage = _StalledStorage(
        stall_transition=lambda request: not is_terminal_state(request.next_state)
    )
    host = _StubHost(principal, storage)

    with pytest.raises(RunSettlementUncertainError):
        await engine.run_with_host(host, _config(timeout_seconds=0.05))  # type: ignore[arg-type]
    await asyncio.wait_for(storage.transition_cancelled.wait(), timeout=5)

    assert provider.calls == []
    # Exactly one transition was attempted; no terminal commit follows the
    # unconfirmed version.
    assert [request.next_state for request in storage.transitions] == [RunState.QUEUED]


async def test_ambiguous_terminal_commit_is_typed_and_never_retried() -> None:
    principal = _principal()
    provider = _ScriptedProvider()
    engine = _engine(provider, principal=principal, settlement_allowance_seconds=0.05)
    storage = _StalledStorage(
        stall_transition=lambda request: is_terminal_state(request.next_state)
    )
    host = _StubHost(principal, storage)

    try:
        with pytest.raises(RunSettlementUncertainError):
            await engine.run_with_host(
                host,  # type: ignore[arg-type]
                _config(timeout_seconds=1.0),
            )
    finally:
        storage.release_transition.set()
        for _ in range(5):
            await asyncio.sleep(0)

    # The model call completed, but the unconfirmed commit is never reported as
    # success and is never followed by a second transition.
    assert len(provider.calls) == 1
    terminal_attempts = [
        request for request in storage.transitions if is_terminal_state(request.next_state)
    ]
    assert len(terminal_attempts) == 1
    assert terminal_attempts[0].next_state is RunState.COMPLETED


async def test_settlement_allowance_records_a_timeout_outcome_after_the_deadline() -> None:
    principal = _principal()
    provider = _WaitingProvider()
    engine = _engine(provider, principal=principal, settlement_allowance_seconds=1.0)
    storage = _StalledStorage(
        stall_transition=lambda request: is_terminal_state(request.next_state)
    )
    host = _StubHost(principal, storage)
    config = _config(timeout_seconds=0.05)

    task = asyncio.create_task(
        engine.run_with_host(host, config)  # type: ignore[arg-type]
    )
    try:
        await asyncio.wait_for(storage.transition_entered.wait(), timeout=5)
        assert storage.transitions[-1].next_state is RunState.FAILED
        storage.release_transition.set()
        result = await asyncio.wait_for(task, timeout=5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert result.state is RunState.FAILED
    assert result.termination_reason is AgentTerminationReason.TIMEOUT
    assert result.error_code == "run_timeout"


class _LeakyProviderError(ProviderError):
    code = "provider_private_fixture_value"


class _LeakyProvider(_ScriptedProvider):
    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise _LeakyProviderError("upstream rejected the request")


class _CanonicalFailureProvider(_ScriptedProvider):
    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise ProviderTimeoutError("provider did not answer")


async def test_durable_error_codes_are_bounded_and_sanitized() -> None:
    principal = _principal()
    leaky_storage = _StubStorage(fail_when=lambda request: False)
    leaky_host = _StubHost(principal, leaky_storage)

    leaky_result = await _engine(_LeakyProvider(), principal=principal).run_with_host(
        leaky_host,  # type: ignore[arg-type]
        _config(),
    )

    assert leaky_result.state is RunState.FAILED
    leaky_event = leaky_storage.transitions[-1].event
    assert isinstance(leaky_event, RunTransitionEvent)
    assert leaky_event.error_code == "run_error"
    assert _LeakyProviderError.code not in leaky_event.model_dump_json()

    canonical_storage = _StubStorage(fail_when=lambda request: False)
    canonical_host = _StubHost(principal, canonical_storage)

    canonical_result = await _engine(
        _CanonicalFailureProvider(), principal=principal
    ).run_with_host(
        canonical_host,  # type: ignore[arg-type]
        _config(),
    )

    assert canonical_result.termination_reason is AgentTerminationReason.PROVIDER_FAILURE
    canonical_event = canonical_storage.transitions[-1].event
    assert isinstance(canonical_event, RunTransitionEvent)
    assert canonical_event.error_code == "provider_timeout"
