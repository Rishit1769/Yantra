"""Bounded, provider-neutral asynchronous agent execution loop."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Protocol, TypeVar, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from yantra.context.assembly import (
    AssembledRequest,
    RuntimeContextSettings,
    assemble_host_request_context,
    assemble_request_context,
)
from yantra.context.errors import ContextCompilationError, ContextModelLimitUnavailableError
from yantra.core.contracts import TokenUsage
from yantra.core.errors import (
    ConfigurationError,
    ProviderError,
    RecordNotFoundError,
    StorageConflictError,
    StorageError,
    ToolNotFoundError,
    YantraError,
)
from yantra.core.events import RunTransitionEvent
from yantra.core.identity import Principal
from yantra.core.messages import Message, MessageRole, ToolCall, ToolResult
from yantra.core.states import RunState, is_terminal_state, validate_transition
from yantra.core.tools_schema import ProviderToolSchema
from yantra.providers.base import GenerationSettings
from yantra.providers.gateway import GatewayResponse, ModelGateway
from yantra.runtime.admission import (
    AdmissionDeadlineExceededError,
    AdmissionError,
    AdmissionLease,
    AdmissionRequest,
    AdmissionScheduler,
    ResourceVector,
)
from yantra.runtime.checkpoint_runtime import (
    CheckpointBoundaryObservation,
    CheckpointRuntimeError,
    LocalCheckpointRuntime,
)
from yantra.runtime.engine_durable_effects import (
    DurableEffectAuthority,
    DurableEffectDispatch,
    EffectDispatchTracker,
    run_durable_effect,
)
from yantra.runtime.host_capacity import HostCapacityController
from yantra.runtime.models import (
    AgentRunConfig,
    AgentRunResult,
    AgentStep,
    AgentTerminationReason,
    ExecutionTraceEntry,
)
from yantra.runtime.observer import RunObserver
from yantra.runtime.recovery import BudgetEnvelope
from yantra.runtime.supplements import (
    HostSupplementPort,
    SupplementPurpose,
    SupplementRequest,
    require_supplement_port,
    select_turn_supplements,
)
from yantra.storage.base import SessionRecord
from yantra.storage.transitions import TransitionRequest, TransitionResult
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalProvider,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
    InMemoryApprovalStore,
    approval_preview_digest,
    compose_approval_preview,
)
from yantra.tools.base import ToolDefinition
from yantra.tools.execution import (
    ExactDispatchBinding,
    ExecutionAuthorization,
    ExecutionAuthorizationAuthority,
    ExecutionLimits,
    ToolExecutionBoundaryMode,
    canonical_json_digest,
)
from yantra.tools.executor import ToolExecutor, _EngineToolExecutor  # pyright: ignore[reportPrivateUsage]
from yantra.tools.policy import (
    DefaultPolicyEvaluator,
    EffectClass,
    ExactGrantEvaluator,
    GrantCondition,
    GrantProposal,
    GrantRequest,
    PolicyContext,
    PolicyDecision,
    PolicyEffect,
    PolicyEvaluator,
    PolicyReason,
    PolicyRequest,
    TrustedAuthority,
)
from yantra.tools.registry import ToolRegistry
from yantra.tools.subprocess_boundary import SubprocessExecutionBoundary


class _NoopRunObserver:
    """Callback sink used when no observer was supplied to a run."""

    async def on_text_delta(self, text: str) -> None:
        return None

    async def on_reasoning_delta(self, text: str) -> None:
        return None

    async def on_message(self, message: Message) -> None:
        return None

    async def on_tool_started(self, call: ToolCall) -> None:
        return None

    async def on_tool_finished(self, call: ToolCall, result: ToolResult) -> None:
        return None


_NOOP_OBSERVER: RunObserver = _NoopRunObserver()


def _observer_or_noop(observer: RunObserver | None) -> RunObserver:
    """Return the observer or the shared no-op sink when none was supplied."""
    return _NOOP_OBSERVER if observer is None else observer


async def _record_message(observer: RunObserver, messages: list[Message], message: Message) -> None:
    """Append one message and deliver it to the observer in order."""
    messages.append(message)
    await observer.on_message(message)


async def _record_tool_result(
    observer: RunObserver,
    messages: list[Message],
    call: ToolCall,
    result: ToolResult,
) -> None:
    """Append one tool observation and notify the observer in order."""
    tool_message = Message(role=MessageRole.TOOL, content=(), tool_result=result)
    messages.append(tool_message)
    await observer.on_tool_finished(call, result)
    await observer.on_message(tool_message)


async def _execute_observed(
    observer: RunObserver,
    executor: ToolExecutor,
    call: ToolCall,
    *,
    authorization: PolicyDecision,
    execution_authorization: ExecutionAuthorization | None,
    run_id: UUID,
    expected_definition: ToolDefinition,
    timeout_seconds: float,
) -> ToolResult:
    """Notify immediately before execution; an observer failure prevents the call."""
    await observer.on_tool_started(call)
    return await executor.execute(
        call,
        authorization=authorization,
        execution_authorization=execution_authorization,
        run_id=run_id,
        expected_definition=expected_definition,
        timeout_seconds=timeout_seconds,
    )


_T = TypeVar("_T")

if TYPE_CHECKING:
    from yantra.runtime.host import HostStorage, LocalHost


class CancellationToken:
    """Cooperative cancellation signal for an explicit runtime cancellation."""

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()


class _CancellationRequested(Exception):
    pass


class _EffectUnresolved(_CancellationRequested):
    """Stop the run here; terminal settlement records the effect as unknown."""


class _RunEffectTracker(EffectDispatchTracker):
    __slots__ = ()

    def require_resolved(self) -> None:
        if self.unresolved:
            raise _EffectUnresolved


def _canonical_digest(value: object) -> str:
    return canonical_json_digest(value)


def _resolved_checkpoint_runtime(
    checkpoint_runtime: LocalCheckpointRuntime | None,
    host: LocalHost,
) -> LocalCheckpointRuntime | None:
    """Return the checkpoint runtime a persisted run may use.

    A host-backed run is the only caller. The runtime must be bound to the same
    trusted principal *and* to the exact open storage view this run commits
    through. A runtime composed for a different host — even one opened for the
    same principal — would write checkpoints the journal can never reload, so it
    is a host configuration error rather than a silent refusal.
    """
    if checkpoint_runtime is None:
        return None
    if checkpoint_runtime.principal != host.principal:
        raise ConfigurationError(
            "checkpoint runtime principal must match the host principal for persisted runs"
        )
    if checkpoint_runtime.storage is not cast(object, host.storage):
        raise ConfigurationError(
            "checkpoint runtime must share the exact local host storage view for persisted runs"
        )
    return checkpoint_runtime


def _checkpoint_observation(
    checkpoint_runtime: LocalCheckpointRuntime | None,
    *,
    pending_external_attempts: int,
    config: AgentRunConfig,
    total_usage: TokenUsage | None,
    usage_complete: bool,
    total_cost: Decimal | None,
    cost_known: bool,
) -> CheckpointBoundaryObservation | None:
    """Return the settled-boundary observation an opt-in run should checkpoint."""
    if checkpoint_runtime is None:
        return None
    return CheckpointBoundaryObservation(
        pending_external_attempts=pending_external_attempts,
        model_stream_open=False,
        remaining_budget=_remaining_budget(
            config, total_usage, total_cost, cost_known, usage_complete
        ),
    )


def _remaining_budget(
    config: AgentRunConfig,
    total_usage: TokenUsage | None,
    total_cost: Decimal | None,
    cost_known: bool,
    usage_complete: bool,
) -> BudgetEnvelope:
    """Return the remaining bounded budget a checkpoint may retain.

    A budget the run does not enforce is reported as "not retained" (``None``)
    rather than as an unbounded or zero allowance, so recovery can never
    mistake a missing limit for a measured one. A token budget whose spent usage
    is missing or incomplete is likewise reported as unknown: the unmeasured
    allowance is never claimed as remaining, because recovery may not allocate
    against a figure the run could not measure.
    """
    tokens: int | None = None
    if config.token_budget is not None and usage_complete:
        used = 0 if total_usage is None else total_usage.total_tokens
        tokens = max(0, config.token_budget - used)
    cost: Decimal | None = None
    if config.cost_budget_usd is not None and cost_known and total_cost is not None:
        cost = max(Decimal("0"), config.cost_budget_usd - total_cost)
    return BudgetEnvelope(tokens=tokens, cost_usd=cost)


def _authorization_digest(
    config: AgentRunConfig,
    definition: ToolDefinition,
    decision: PolicyDecision,
    exact_binding: ExactDispatchBinding | None = None,
) -> str:
    policy_context = config.permission_context
    context = None
    if policy_context is not None:
        context = {
            "granted_scopes": sorted(policy_context.granted_scopes),
            "denied_scopes": sorted(policy_context.denied_scopes),
            "approval_required_scopes": sorted(policy_context.approval_required_scopes),
            "approval_required_risks": sorted(
                risk.value for risk in policy_context.approval_required_risks
            ),
        }
    return _canonical_digest(
        {
            "allow_legacy_unscoped_tools": config.allow_legacy_unscoped_tools,
            "context": context,
            "decision": decision.model_dump(mode="json"),
            "definition_identity": id(definition),
            "exact_binding": (
                None if exact_binding is None else exact_binding.model_dump(mode="json")
            ),
            "permission_scopes": sorted(definition.permission_scopes),
            "risk_level": definition.risk_level.value,
            "side_effect": definition.side_effect.value,
            "tool_names": sorted(config.tool_names),
        }
    )


class ExactGrantResolution(BaseModel):
    """Trusted host resolution for one proposed invocation.

    The resolver supplies both halves of exact evaluation: the typed proposal
    derived from the authenticated invocation and the live authority that
    currently applies to the owner. The engine still checks identity bindings
    and evaluates the policy itself.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    proposal: GrantProposal
    authority: TrustedAuthority


class ExactGrantResolver(Protocol):
    """Trusted synchronous host hook for exact dispatch authorization.

    Implementations run inside the engine process, read current host stores and
    never receive model-supplied authority. Returning ``None`` means the host
    could not resolve an exact binding; configured exact mode then denies.
    """

    def resolve(
        self,
        *,
        principal: Principal,
        definition: ToolDefinition,
        arguments: BaseModel,
        arguments_sha256: str,
        run_id: UUID,
        call_id: str,
    ) -> ExactGrantResolution | None: ...


class SkillContributionGuard(Protocol):
    """Trusted host hook that can only narrow dispatch for a skill contribution.

    An explicit host composition installs a guard bound to one authenticated
    principal and one exact pinned skill graph. The engine asks it at every
    tool authorization point, including schema evaluation, reauthorization
    after an approval wait and the stale-dispatch check before an irreversible
    effect. A returned denial is final; ``None`` means no opinion; any other
    effect is ignored because a guard can never grant or escalate authority.
    """

    def authorize_dispatch(
        self, *, principal: Principal, tool_name: str
    ) -> PolicyDecision | None: ...


def _failure_reason(exc: BaseException) -> AgentTerminationReason:
    """Map a bounded loop failure to its public termination reason."""
    if isinstance(exc, ContextCompilationError):
        # A refused request is a budget/capacity outcome: the provider was never called.
        return AgentTerminationReason.TOKEN_BUDGET
    if isinstance(exc, ValueError):
        return AgentTerminationReason.INVALID_RESPONSE
    return AgentTerminationReason.TOOL_FAILURE


def _denied(reason: PolicyReason) -> PolicyDecision:
    return PolicyDecision(effect=PolicyEffect.DENY, reason=reason)


def _trusted_byte_count(name: str, value: object) -> int:
    """Validate a trusted nonnegative byte count, rejecting booleans."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a nonnegative integer")
    if value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


# A run's terminal settlement may use a short, fixed grace beyond the run
# deadline so a timeout or cooperative cancellation can still record an
# outcome on the writer. It is a persistence allowance, not extra run time: no
# provider, tool or approval work starts after the run deadline.
DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS: Final = 5.0
_MAX_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS: Final = 60.0

# Only runtime-defined codes are eligible for durable evidence. A provider
# subclass may attach arbitrary strings, including strings shaped like codes.
_DURABLE_ERROR_CODES: Final = frozenset(
    {
        "cost_budget_exhausted",
        "cost_budget_unverifiable",
        "duplicate_tool_call_id",
        "invalid_response",
        "max_steps",
        "provider_authentication_error",
        "provider_authorization_error",
        "provider_credential_error",
        "provider_error",
        "provider_invalid_request",
        "provider_model_unavailable",
        "provider_network_error",
        "provider_protocol_error",
        "provider_quota_exceeded",
        "provider_rate_limited",
        "provider_timeout",
        "provider_unavailable",
        "run_timeout",
        "token_budget_exhausted",
        "token_budget_unverifiable",
        "tool_budget_exhausted",
        "tool_effect_uncertain",
        "unsupported_capability",
    }
)


class RunSettlementUncertainError(StorageError):
    """A durable run transition did not confirm inside its bounded wait.

    The adapter may still commit the issued transition on its writer, so the
    run stops without adopting a new state and without attempting a second
    transition from an unconfirmed version. Recovery reads the durable record.
    """

    code = "run_settlement_uncertain"


def _durable_error_code(value: str | None) -> str | None:
    """Return a runtime-defined durable code or its generic fallback."""
    if value is None:
        return None
    if value not in _DURABLE_ERROR_CODES:
        return "run_error"
    return value


def _discard_transition_outcome(task: asyncio.Task[TransitionResult]) -> None:
    """Mark a detached commit outcome as observed.

    An already-running operation may still land on the writer after its asyncio
    wait is cancelled. Retrieve the wrapper outcome to avoid losing an exception.
    """
    if not task.cancelled():
        task.exception()


class _RunTransitionJournal:
    """Commit one host-backed run's state transitions before it progresses.

    The journal keeps its own durable cursor, separate from the engine's
    diagnostic trace sequence. A transition is recorded only after the storage
    port confirms it, so the engine never reports a state it did not persist.
    Every wait is bounded by the run's absolute monotonic deadline; terminal
    settlement gets one documented settlement allowance on top.
    """

    def __init__(
        self,
        storage: HostStorage,
        principal: Principal,
        config: AgentRunConfig,
        *,
        deadline: float,
        terminal_settlement_allowance: float,
        checkpoint_runtime: LocalCheckpointRuntime | None = None,
    ) -> None:
        self._storage = storage
        self._principal = principal
        self._session_id = config.session_id
        self._run_id = config.run_id
        self._deadline = deadline
        self._terminal_settlement_allowance = terminal_settlement_allowance
        self._checkpoint = checkpoint_runtime
        self._state: RunState = RunState.CREATED
        self._version: int = 0
        self._sequence: int = 0

    async def ensure_session(self) -> None:
        """Bind the run to a session owned by the trusted host principal.

        An existing session must already belong to this principal. A missing
        session is created once; a concurrent creation race is resolved by
        re-reading, so a foreign owner still fails closed through the storage
        adapter's owner scope.

        Lookup and creation are bounded by the run's absolute deadline, which
        starts before this call. A stalled backend therefore cannot consume the
        run's budget before any transition exists; the startup failure is a
        plain ``TimeoutError`` and no provider is dispatched.
        """
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            try:
                await self._storage.get_session(self._session_id)
                return
            except RecordNotFoundError:
                pass
            try:
                await self._storage.create_session(SessionRecord(session_id=self._session_id))
            except StorageConflictError:
                await self._storage.get_session(self._session_id)

    async def commit(
        self,
        next_state: RunState,
        activity: str,
        error_code: str | None,
        *,
        settlement: bool = False,
        checkpoint: CheckpointBoundaryObservation | None = None,
    ) -> bool:
        """Commit one CAS-guarded transition and its sanitized event.

        ``settlement`` marks a transition that is part of a terminal
        settlement sequence, so it may use the settlement allowance even though
        the intermediate state itself is not terminal.

        ``checkpoint`` asks the host-composed checkpoint runtime to persist
        bounded retained metadata for this exact boundary and bind it to the
        same commit. The write is bounded by the run deadline. A refused,
        failed or over-budget write leaves the transition on its ordinary
        un-checkpointed path and returns ``False``; the caller still commits,
        and no uncommitted checkpoint becomes visible.
        """
        sequence = self._sequence + 1
        request = TransitionRequest.for_principal(
            self._principal,
            session_id=self._session_id,
            run_id=self._run_id,
            current_state=self._state,
            next_state=next_state,
            expected_version=self._version,
            next_version=self._version + 1,
            expected_event_sequence=sequence,
            event=RunTransitionEvent(
                session_id=self._session_id,
                run_id=self._run_id,
                sequence=sequence,
                activity=activity,
                state=next_state,
                error_code=_durable_error_code(error_code),
            ),
            idempotency_key=f"run-transition:{self._run_id}:{sequence}",
        )
        checkpointed = False
        if checkpoint is not None:
            request, checkpointed = await self._attach_checkpoint(request, checkpoint)
        terminal = settlement or is_terminal_state(next_state)
        bound = self._deadline
        if terminal:
            # One documented settlement allowance lets a timeout or
            # cancellation still record its outcome on a busy writer.
            bound += self._terminal_settlement_allowance
        result = await self._commit_bounded(request, bound=bound, settlement=terminal)
        # Advance only after the adapter confirmed the commit. The local state
        # and durable version therefore cannot drift ahead of stored evidence.
        self._state = result.state
        self._version = result.version
        self._sequence = result.event_sequence
        return checkpointed

    async def _attach_checkpoint(
        self,
        request: TransitionRequest,
        observation: CheckpointBoundaryObservation,
    ) -> tuple[TransitionRequest, bool]:
        """Bind retained metadata to the request inside the run deadline.

        Once an opt-in runtime has selected this boundary, the checkpoint is
        part of the same commit: a refused attach, a failed protected write or
        an exhausted deadline fails closed with a typed storage or deadline
        error instead of silently committing the transition without the
        checkpoint. A non-opted-in run never reaches this method.
        """
        runtime = self._checkpoint
        if runtime is None:
            return request, False
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        try:
            async with asyncio.timeout(remaining):
                bound = await runtime.attach(request, observation=observation)
        except TimeoutError:
            raise
        except StorageError:
            # Already typed by the boundary/store; the journal re-raises it so
            # no ordinary transition is committed without its checkpoint.
            raise
        except Exception as exc:
            raise CheckpointRuntimeError(
                "the opted-in checkpoint could not be attached to the transition"
            ) from exc
        return bound, True

    async def _commit_bounded(
        self,
        request: TransitionRequest,
        *,
        bound: float,
        settlement: bool,
    ) -> TransitionResult:
        """Confirm one transition inside an absolute bound.

        The storage call runs in its own task. Cancel its wait at the bound to
        release any queue admission waiters. An already-running writer command
        may finish, so a commit that does not confirm in time raises
        :class:`RunSettlementUncertainError`, and the caller must not advance
        its version or issue another transition from it.
        """
        loop = asyncio.get_running_loop()
        remaining = bound - loop.time()
        if remaining <= 0:
            if not settlement:
                # Nothing was issued yet: the run deadline expired before this
                # transition, so the run may still settle terminally.
                raise TimeoutError
            raise RunSettlementUncertainError(
                "terminal settlement did not start inside its allowance"
            )
        commit: asyncio.Task[TransitionResult] = asyncio.ensure_future(
            self._storage.transition(request)
        )
        commit.add_done_callback(_discard_transition_outcome)
        try:
            try:
                done, _ = await asyncio.wait({commit}, timeout=remaining)
            except asyncio.CancelledError:
                if settlement and not commit.done():
                    await asyncio.wait({commit}, timeout=max(0.0, bound - loop.time()))
                raise
            if not done:
                raise RunSettlementUncertainError(
                    "transition unconfirmed at deadline; the writer may still commit it"
                )
            return commit.result()
        finally:
            if not commit.done():
                commit.cancel()


class AgentExecutionEngine:
    """Execute a bounded model/tool loop using an existing ``ModelGateway``."""

    def __init__(
        self,
        gateway: ModelGateway,
        tools: ToolRegistry | ToolExecutor,
        *,
        policy_evaluator: PolicyEvaluator | None = None,
        approval_provider: ApprovalProvider | None = None,
        approval_store: ApprovalStore | None = None,
        approval_ttl_seconds: float = 60.0,
        subprocess_boundary: SubprocessExecutionBoundary | None = None,
        execution_limits: ExecutionLimits | None = None,
        admission: AdmissionScheduler | None = None,
        admission_demand: ResourceVector | None = None,
        host_capacity: HostCapacityController | None = None,
        principal: Principal | None = None,
        retained_memory_bytes: int = 0,
        provider_admission: bool = False,
        worker_admission: bool = False,
        exact_grant_resolver: ExactGrantResolver | None = None,
        skill_contribution_guard: SkillContributionGuard | None = None,
        durable_effect_dispatch: DurableEffectDispatch | None = None,
        checkpoint_runtime: LocalCheckpointRuntime | None = None,
        context_settings: RuntimeContextSettings | None = None,
        supplement_port: HostSupplementPort | None = None,
        terminal_settlement_allowance_seconds: float = (
            DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS
        ),
    ) -> None:
        self.gateway = gateway
        if admission_demand is not None and admission_demand.is_zero():
            raise ValueError("admission_demand must reserve at least one resource")
        if admission_demand is not None and admission is None:
            raise ValueError("admission_demand requires an admission scheduler")
        if host_capacity is not None and admission is None:
            raise ValueError("host_capacity requires an admission scheduler")
        trusted_retained_memory = _trusted_byte_count(
            "retained_memory_bytes", retained_memory_bytes
        )
        if trusted_retained_memory > 0 and admission is None:
            raise ValueError("retained_memory_bytes requires an admission scheduler")
        if (provider_admission or worker_admission) and admission is None:
            raise ValueError("service admission requires an admission scheduler")
        if principal is not None and not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("principal must be a host-supplied Principal")
        self.admission = admission
        self.admission_demand = admission_demand or ResourceVector(execution=1)
        # Retained run state (message history, decoded context) is reserved
        # separately from the execution permit: it stays resident while the run
        # waits for a provider, tool or approval, and is settled only at the
        # run's final settlement.
        self.retained_memory_bytes = trusted_retained_memory
        # Service permits are explicit opt-ins; legacy callers keep the
        # execution-only ledger they had before.
        self.provider_admission = provider_admission
        self.worker_admission = worker_admission
        # An optional trusted host-capacity adapter; without one the engine is
        # deterministic and offline, exactly as before.
        self.host_capacity = host_capacity
        self._active_runs = 0
        self._maintenance_task: asyncio.Task[None] | None = None
        # One engine-local principal is reused for calls that do not supply a
        # trusted host principal, so legacy callers keep working unchanged.
        self.principal = principal or Principal.local_instance()
        self.__execution_authority = ExecutionAuthorizationAuthority()
        if isinstance(tools, ToolExecutor):
            selected_boundary = subprocess_boundary
            if selected_boundary is None and execution_limits is None:
                selected_boundary = tools.subprocess_boundary
            self.tool_executor = _EngineToolExecutor(
                tools.registry,
                self.__execution_authority._verifier_key(),  # pyright: ignore[reportPrivateUsage]
                subprocess_boundary=selected_boundary,
                execution_limits=execution_limits,
            )
            self.tool_executor.in_process_boundary = tools.in_process_boundary
        else:
            self.tool_executor = _EngineToolExecutor(
                tools,
                self.__execution_authority._verifier_key(),  # pyright: ignore[reportPrivateUsage]
                subprocess_boundary=subprocess_boundary,
                execution_limits=execution_limits,
            )
        self.policy_evaluator = policy_evaluator or DefaultPolicyEvaluator()
        self.exact_grant_resolver = exact_grant_resolver
        # An explicit, host-composed guard for one exact pinned skill
        # contribution. It can only deny; without one every authorization path
        # behaves exactly as before.
        if skill_contribution_guard is not None and not callable(
            getattr(skill_contribution_guard, "authorize_dispatch", None)
        ):
            raise TypeError("skill_contribution_guard must expose a callable authorize_dispatch")
        self.skill_contribution_guard = skill_contribution_guard
        # The single explicit host seam allowed to dispatch a consequential
        # effect through the durable A/B/C journal. Without it such calls fail
        # closed before dispatch; no other path widens durability.
        self.durable_effect_dispatch = durable_effect_dispatch
        # An explicit, host-composed checkpoint runtime. Without it a host run
        # commits exactly the transitions it committed before, with no
        # checkpoint rows and no artifact writes.
        if checkpoint_runtime is not None and not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
            checkpoint_runtime, LocalCheckpointRuntime
        ):
            raise TypeError("checkpoint_runtime must be a host-composed LocalCheckpointRuntime")
        self.checkpoint_runtime = checkpoint_runtime
        # Explicit opt-in to compiler-bounded model requests. Without it the
        # engine sends exactly the messages it sent before.
        if context_settings is not None and not isinstance(  # pyright: ignore[reportUnnecessaryIsInstance]
            context_settings, RuntimeContextSettings
        ):
            raise TypeError("context_settings must be host-composed RuntimeContextSettings")
        self.context_settings = context_settings
        # An explicit host port for already-authorized supplemental skill,
        # memory or summary records. Without one the engine performs no
        # retrieval of any kind; with one it looks up at most once per turn
        # and only when compiler-backed assembly is enabled.
        if supplement_port is not None:
            if context_settings is None:
                raise ValueError("supplement_port requires context_settings")
            supplement_port = require_supplement_port(supplement_port)
        self.supplement_port = supplement_port
        self.approval_provider = approval_provider
        self.approval_store = approval_store or InMemoryApprovalStore()
        if not 0 < approval_ttl_seconds <= 3600:
            raise ValueError("approval_ttl_seconds must be between 0 and 3600")
        self.approval_ttl_seconds = approval_ttl_seconds
        if not (
            0 < terminal_settlement_allowance_seconds <= _MAX_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS
        ):
            raise ValueError(
                "terminal_settlement_allowance_seconds must be greater than 0 and at most "
                f"{_MAX_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS:g}"
            )
        self.terminal_settlement_allowance_seconds = terminal_settlement_allowance_seconds

    async def run(
        self,
        config: AgentRunConfig,
        *,
        principal: Principal | None = None,
        cancellation: CancellationToken | None = None,
        host: LocalHost | None = None,
        observer: RunObserver | None = None,
    ) -> AgentRunResult:
        """Execute one bounded run.

        Without ``host`` this is the legacy in-memory execution path, unchanged.
        Supplying ``host`` routes through :meth:`run_with_host`, which persists
        every state transition before the run advances.
        """
        if host is not None:
            if principal is not None:
                raise ConfigurationError("a host-backed run takes its principal from the host")
            return await self.run_with_host(
                host, config, cancellation=cancellation, observer=observer
            )
        return await self._run(config, cancellation, principal=principal, observer=observer)

    async def run_with_host(
        self,
        host: LocalHost,
        config: AgentRunConfig,
        *,
        cancellation: CancellationToken | None = None,
        observer: RunObserver | None = None,
    ) -> AgentRunResult:
        """Execute one run whose state transitions are committed through a host.

        The host and the engine must share the trusted principal. The run is
        associated with ``config.session_id`` (created once if missing), and
        every state transition is an atomic CAS commit through the host's
        storage port before the engine observes the new state. Persistence
        failures therefore surface as typed storage errors before a provider or
        tool call can proceed, and a failed terminal commit aborts the run
        instead of returning a speculative success.

        The absolute monotonic deadline is taken here, before session
        association, and bounds the session lookup/create plus every nonterminal
        transition. Only terminal settlement may use the documented settlement
        allowance, so a timeout or cancellation can still record an outcome.
        """
        if host.principal != self.principal:
            raise ConfigurationError(
                "host principal must match the engine principal for persisted runs"
            )
        storage = host.storage
        deadline = asyncio.get_running_loop().time() + config.timeout_seconds
        # An opt-in checkpoint runtime is accepted only when this run is
        # host-backed and bound to the same principal and exact storage view; a
        # mismatched one is a host error.
        checkpoint_runtime = _resolved_checkpoint_runtime(self.checkpoint_runtime, host)
        journal = _RunTransitionJournal(
            storage,
            host.principal,
            config,
            deadline=deadline,
            terminal_settlement_allowance=self.terminal_settlement_allowance_seconds,
            checkpoint_runtime=checkpoint_runtime,
        )
        await journal.ensure_session()
        # Only this run's own host can prove a durable effect journal; a memory
        # host or one opened without effect support leaves consequential calls
        # denied before dispatch.
        from yantra.runtime.host import LocalHostEffectUnavailableError

        try:
            effect_authority: DurableEffectAuthority | None = host.effects
        except (AttributeError, LocalHostEffectUnavailableError):
            # An embedding host without an effect surface proves nothing either.
            effect_authority = None
        return await self._run(
            config,
            cancellation,
            principal=host.principal,
            journal=journal,
            deadline=deadline,
            effect_authority=effect_authority,
            checkpoint_runtime=checkpoint_runtime,
            observer=observer,
        )

    @property
    def host_capacity_diagnostics(self) -> dict[str, object] | None:
        """Return the latest sanitized capacity view, or ``None`` without a controller.

        Only measured dimensions, safe reason codes and the sampler's exception
        type name are exposed; no probe output or exception message is included.
        """
        controller = self.host_capacity
        if controller is None:
            return None
        snapshot = controller.latest
        if snapshot is None:
            return None
        diagnostics = snapshot.as_diagnostics()
        diagnostics["sample_count"] = controller.sample_count
        diagnostics["last_sample_error"] = controller.last_sample_error
        return diagnostics

    async def aclose(self) -> None:
        """Stop the shared capacity maintenance loop.

        An in-flight OS probe is owned and shielded by the controller, so it is
        never cancelled here; a later refresh can still reuse its sample.
        """
        task = self._maintenance_task
        self._maintenance_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _start_maintenance(self) -> None:
        """Start the one shared bounded capacity tick if it is not already live."""
        if self.host_capacity is None or self.admission is None:
            return
        current = self._maintenance_task
        if current is not None and not current.done():
            return
        self._maintenance_task = asyncio.get_running_loop().create_task(
            self._maintenance_loop(),
            name="yantra-host-capacity-maintenance",
        )

    async def _maintenance_loop(self) -> None:
        controller = self.host_capacity
        scheduler = self.admission
        if controller is None or scheduler is None:
            return
        interval = controller.policy.sample_interval_seconds
        while True:
            await asyncio.sleep(interval)
            try:
                snapshot = await controller.busy_tick(scheduler)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Capacity and ledger failures must never break a run; the
                # controller already degrades to conservative, reason-tagged
                # capacity on its own.
                continue
            if snapshot is None and self._active_runs == 0:
                return

    async def _stop_maintenance_if_idle(self) -> None:
        if self._active_runs > 0:
            return
        task = self._maintenance_task
        self._maintenance_task = None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _run(
        self,
        config: AgentRunConfig,
        cancellation: CancellationToken | None,
        *,
        principal: Principal | None = None,
        journal: _RunTransitionJournal | None = None,
        deadline: float | None = None,
        effect_authority: DurableEffectAuthority | None = None,
        checkpoint_runtime: LocalCheckpointRuntime | None = None,
        observer: RunObserver | None = None,
    ) -> AgentRunResult:
        observer = _observer_or_noop(observer)
        scheduler = self.admission
        scheduled = scheduler is not None
        # Scheduler-backed runs report the v1 stop-specific terminal; the
        # legacy embedded path keeps its historical FAILED result.
        budget_terminal = RunState.BUDGET_EXHAUSTED if scheduled else RunState.FAILED
        active_principal = principal if principal is not None else self.principal
        if not isinstance(active_principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError("principal must be a host-supplied Principal")
        state = RunState.CREATED
        trace: list[ExecutionTraceEntry] = []
        steps: list[AgentStep] = []
        tool_results: list[ToolResult] = []
        messages = list(config.messages)
        seen_call_ids: set[str] = set()
        total_usage: TokenUsage | None = None
        usage_complete = True
        total_cost: Decimal | None = Decimal("0")
        cost_known = True
        tool_count = 0
        # A host-backed run already took its absolute deadline before session
        # association; the legacy path starts the same deadline here.
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + config.timeout_seconds
        # True while a provider or tool effect may be in flight. A deadline
        # that interrupts such an attempt is ambiguous, so it is not settled as
        # DEADLINE_EXCEEDED; the effect journal owns that settlement later.
        effect_in_flight = False
        effect_tracker = _RunEffectTracker()
        durable_available = self._durable_available(effect_authority)

        async def set_state(
            target: RunState,
            *,
            event: str,
            error_code: str | None = None,
            settlement: bool = False,
            checkpoint_boundary: bool = False,
        ) -> None:
            nonlocal state
            validate_transition(state, target)
            # A host-backed run advances only after the transition commit is
            # confirmed; a failed commit raises before state or trace changes.
            # ``checkpoint_boundary`` marks the one settled point this loop may
            # checkpoint; a refused or failed write still commits the
            # transition and exposes no uncommitted checkpoint.
            checkpoint = (
                _checkpoint_observation(
                    checkpoint_runtime,
                    pending_external_attempts=int(effect_tracker.unresolved),
                    config=config,
                    total_usage=total_usage,
                    usage_complete=usage_complete,
                    total_cost=total_cost,
                    cost_known=cost_known,
                )
                if checkpoint_boundary
                else None
            )
            if journal is not None:
                await journal.commit(
                    target, event, error_code, settlement=settlement, checkpoint=checkpoint
                )
            state = target
            trace.append(
                ExecutionTraceEntry(
                    sequence=len(trace) + 1,
                    step_index=len(steps),
                    event=event,
                    state=state,
                    error_code=error_code,
                )
            )

        def add_trace(
            event: str,
            *,
            outcome: str | None = None,
            tool_name: str | None = None,
            call_id: str | None = None,
            usage: TokenUsage | None = None,
            error_code: str | None = None,
        ) -> None:
            trace.append(
                ExecutionTraceEntry(
                    sequence=len(trace) + 1,
                    step_index=len(steps),
                    event=event,
                    state=state,
                    outcome=outcome,
                    tool_name=tool_name,
                    call_id=call_id,
                    usage=usage,
                    error_code=error_code,
                )
            )

        async def terminal(
            target: RunState, event: str, *, error_code: str | None = None
        ) -> RunState:
            """Settle a terminal state and return the state actually recorded.

            READY has no direct failure edge in the v1 contract, so a run that
            fails before its first permit is first recorded as
            RESOURCE_BLOCKED (admitted but unable to run, then impossible).
            """
            if is_terminal_state(state):
                return state
            # However the run is ending, an effect that may have left the host
            # without a confirmed receipt can only be recorded as unknown.
            if effect_tracker.unresolved:
                target = RunState.OUTCOME_UNKNOWN
                event, error_code = "effect_outcome_unknown", "tool_effect_uncertain"
            if state != target:
                if state == RunState.READY and target == RunState.FAILED:
                    await set_state(
                        RunState.RESOURCE_BLOCKED,
                        event="admission_blocked",
                        error_code=error_code,
                        settlement=True,
                    )
                await set_state(target, event=event, error_code=error_code)
            return state

        lease: AdmissionLease | None = None
        retained_lease: AdmissionLease | None = None
        # Retained run state is reserved once, inside the first atomic grant,
        # then split into its own lease so later slices reacquire only the
        # active demand.
        retained_demand = (
            ResourceVector(memory_bytes=self.retained_memory_bytes)
            if self.retained_memory_bytes > 0
            else ResourceVector()
        )

        async def release_grant(held: AdmissionLease, *, failure_event: str) -> None:
            """Settle one lease under a bounded shield; idempotent by generation."""
            settlement = asyncio.ensure_future(held.release())
            try:
                await asyncio.shield(settlement)
            except asyncio.CancelledError:
                # Bounded shielded settlement: finish the release, then propagate.
                await asyncio.wait({settlement})
                raise
            except AdmissionError as exc:
                add_trace(failure_event, outcome=exc.code)

        async def acquire_service_lease(demand: ResourceVector, *, event: str) -> AdmissionLease:
            """Take one service permit, bounded by cancellation and the deadline.

            The permit covers only the actual service await; the caller owns it
            for that span and settles it before reacquiring the execution slice.
            """
            admitted = scheduler
            assert admitted is not None
            loop = asyncio.get_running_loop()
            if deadline <= loop.time():
                raise TimeoutError
            request = AdmissionRequest(
                task_id=uuid4(),
                root_id=config.run_id,
                owner_id=active_principal.owner_id,
                demand=demand,
                deadline=deadline,
            )

            granted: AdmissionLease | None = None

            async def reserve() -> None:
                nonlocal granted
                granted = await admitted.acquire(request)

            try:
                await self._await(reserve, cancellation, deadline=deadline)
                if cancellation is not None and cancellation.is_cancelled:
                    raise _CancellationRequested
                if deadline <= loop.time():
                    raise TimeoutError
            except AdmissionDeadlineExceededError as exc:
                raise TimeoutError(str(exc)) from exc
            except BaseException:
                if granted is not None:
                    await release_grant(granted, failure_event=f"{event}_release_failed")
                raise
            assert granted is not None
            add_trace(event, outcome="granted")
            return granted

        async def acquire_execution_lease() -> None:
            """Hold one atomic execution lease for the active slice.

            The lease is bound to this run's identity, the trusted host
            principal and the run deadline, so a queued slice can never
            outlive the deadline it was admitted under.
            """
            nonlocal lease, retained_lease
            admitted = scheduler
            # A run about to stop on an unresolved effect needs no further slice.
            if admitted is None or lease is not None or effect_tracker.unresolved:
                return
            loop = asyncio.get_running_loop()
            if deadline <= loop.time():
                raise TimeoutError
            # Retained state participates in the first atomic grant only; after
            # the split, an active reacquisition reserves just the slice.
            demand = (
                self.admission_demand
                if retained_lease is not None
                else self.admission_demand.plus(retained_demand)
            )
            request = AdmissionRequest(
                task_id=config.run_id,
                root_id=config.run_id,
                owner_id=active_principal.owner_id,
                demand=demand,
                deadline=deadline,
            )

            if scheduled and state == RunState.READY:
                # The scheduler admits immediately only when its queue is empty
                # and the demand fits the current effective capacity. Recording
                # the wait before it happens keeps the queued evidence ordered;
                # demand that can never fit is rejected instead of queued.
                capacity = await self._await(admitted.snapshot, cancellation, deadline=deadline)
                infeasible = bool(request.demand.exceeds(capacity.capacity))
                if not infeasible and (
                    capacity.queued > 0 or not request.demand.fits_within(capacity.available)
                ):
                    await set_state(RunState.RESOURCE_BLOCKED, event="resource_blocked")

            async def reserve() -> None:
                nonlocal lease
                lease = await admitted.acquire(request)

            try:
                await self._await(reserve, cancellation, deadline=deadline)
            except AdmissionDeadlineExceededError as exc:
                raise TimeoutError(str(exc)) from exc
            # Cancellation or the deadline may have raced the grant: a lease
            # stored by reserve is released by the run's finally block.
            if cancellation is not None and cancellation.is_cancelled:
                raise _CancellationRequested
            if deadline <= loop.time():
                raise TimeoutError
            if state == RunState.RESOURCE_BLOCKED:
                await set_state(RunState.READY, event="resource_available")
            add_trace("execution_lease_acquired", outcome="granted")
            if retained_lease is None and not retained_demand.is_zero():
                # Partition the trusted grant atomically inside the scheduler:
                # the ledger total is unchanged, so no transient capacity is
                # observable and no waiter is granted.
                granted = lease
                assert granted is not None
                active, retained = await admitted.split(
                    granted.lease_id,
                    granted.generation,
                    retained_task_id=uuid4(),
                    retained=retained_demand,
                )
                lease = active
                retained_lease = retained
                add_trace("retained_memory_lease_acquired", outcome="retained")

        async def release_execution_lease() -> None:
            """Drop the active execution lease before an external wait."""
            nonlocal lease
            held = lease
            if held is None:
                return
            lease = None
            add_trace("execution_lease_released", outcome="waiting")
            await release_grant(held, failure_event="execution_lease_release_failed")

        async def release_retained_lease() -> None:
            """Settle the retained-state reservation at final settlement only."""
            nonlocal retained_lease
            held = retained_lease
            if held is None:
                return
            retained_lease = None
            add_trace("retained_memory_lease_released", outcome="settled")
            await release_grant(held, failure_event="retained_memory_lease_release_failed")

        async def refresh_capacity() -> None:
            """Refresh host capacity before this run's first admission attempt.

            The caller's wait is deadline- and cancellation-bounded. The OS
            probe itself is shielded by the controller, so one in-flight sample
            stays shared instead of being cancelled by this caller.
            """
            controller = self.host_capacity
            if controller is None or scheduler is None:
                return
            await self._await(
                lambda: controller.on_admission(scheduler),
                cancellation,
                deadline=deadline,
            )

        async def settle_capacity() -> None:
            """Apply a fresh host sample after the final lease settlement.

            A cancelled or already-expired run does not wait for another probe,
            so cancellation and deadlines still return promptly.
            """
            controller = self.host_capacity
            if controller is None or scheduler is None:
                return
            run_task = asyncio.current_task()
            if run_task is not None and run_task.cancelling():
                return
            try:
                await self._await(
                    lambda: controller.on_completion(scheduler),
                    cancellation,
                    deadline=deadline,
                )
            except (TimeoutError, _CancellationRequested):
                return
            except Exception:
                # Diagnostics already carry a safe reason; a capacity refresh
                # failure never changes the run outcome.
                return

        if scheduled:
            await set_state(RunState.READY, event="run_ready")
        else:
            await set_state(RunState.QUEUED, event="run_queued")
        self._active_runs += 1
        self._start_maintenance()
        try:
            await refresh_capacity()
            await acquire_execution_lease()
            await set_state(RunState.RUNNING, event="run_started")
            for _ in range(config.max_steps):
                if cancellation is not None and cancellation.is_cancelled:
                    raise _CancellationRequested
                if deadline <= asyncio.get_running_loop().time():
                    raise TimeoutError
                if total_usage is not None and config.token_budget is not None:
                    if total_usage.total_tokens >= config.token_budget:
                        return self._result(
                            config,
                            await terminal(
                                budget_terminal,
                                "token_budget_exhausted",
                                error_code="token_budget_exhausted",
                            ),
                            AgentTerminationReason.TOKEN_BUDGET,
                            steps,
                            tool_results,
                            total_usage,
                            usage_complete,
                            total_cost if cost_known else None,
                            False,
                            trace,
                            "token_budget_exhausted",
                            "token budget exhausted",
                        )
                # One settled boundary per model turn: no invocation is
                # pending, no model stream is open and every prior effect is
                # resolved. The retained metadata is committed against exactly
                # this state/version/cursor before the provider is contacted.
                await set_state(
                    RunState.WAITING_FOR_MODEL,
                    event="model_waiting",
                    checkpoint_boundary=True,
                )
                await release_execution_lease()
                remaining_tokens = None
                if config.token_budget is not None:
                    remaining_tokens = (
                        config.token_budget
                        if total_usage is None
                        else max(1, config.token_budget - total_usage.total_tokens)
                    )

                async def request_model(
                    output_token_limit: int | None,
                    *,
                    context_limit: int | None = remaining_tokens,
                ) -> GatewayResponse:
                    return await self._generate_request(
                        config=config,
                        messages=messages,
                        principal=active_principal,
                        remaining_tokens=context_limit,
                        output_token_limit=output_token_limit,
                        step_index=len(steps),
                        observer=observer,
                    )

                provider_lease: AdmissionLease | None = None
                if self.provider_admission:
                    provider_lease = await acquire_service_lease(
                        ResourceVector(provider_requests=1),
                        event="provider_request_lease_acquired",
                    )
                try:
                    effect_in_flight = True
                    gateway_result = await self._await(
                        lambda output_token_limit=remaining_tokens: request_model(
                            output_token_limit
                        ),
                        cancellation,
                        deadline=deadline,
                    )
                    effect_in_flight = False
                finally:
                    if provider_lease is not None:
                        add_trace("provider_request_lease_released", outcome="settled")
                        await release_grant(
                            provider_lease,
                            failure_event="provider_request_lease_release_failed",
                        )
                if scheduled:
                    await set_state(RunState.READY, event="model_settled")
                await acquire_execution_lease()
                await set_state(RunState.RUNNING, event="model_received")
                response = gateway_result.response
                if response.message.role != MessageRole.ASSISTANT:
                    raise ValueError("model response was not an assistant message")
                steps.append(
                    AgentStep(
                        index=len(steps) + 1,
                        request_id=response.request_id,
                        response_message=response.message,
                        usage=response.usage,
                        estimated_cost_usd=gateway_result.estimated_cost_usd,
                        provider_reported_cost_usd=gateway_result.provider_reported_cost_usd,
                    )
                )
                await _record_message(observer, messages, response.message)
                if response.usage is None:
                    usage_complete = False
                    total_usage = None
                else:
                    total_usage = self._add_usage(total_usage, response.usage)
                response_cost = gateway_result.provider_reported_cost_usd
                if response_cost is None:
                    response_cost = gateway_result.estimated_cost_usd
                if response_cost is None:
                    cost_known = False
                elif cost_known:
                    total_cost = (total_cost or Decimal("0")) + response_cost
                add_trace(
                    "model_response",
                    outcome="tool_calls" if response.message.tool_calls else "text",
                    usage=response.usage,
                )
                if config.token_budget is not None and not usage_complete:
                    return self._result(
                        config,
                        await terminal(
                            RunState.FAILED,
                            "token_budget_unverifiable",
                            error_code="token_budget_unverifiable",
                        ),
                        AgentTerminationReason.TOKEN_BUDGET,
                        steps,
                        tool_results,
                        None,
                        False,
                        total_cost if cost_known else None,
                        False,
                        trace,
                        "token_budget_unverifiable",
                        "token budget cannot be verified because provider usage is missing",
                    )
                if config.cost_budget_usd is not None and not cost_known:
                    return self._result(
                        config,
                        await terminal(
                            RunState.FAILED,
                            "cost_budget_unverifiable",
                            error_code="cost_budget_unverifiable",
                        ),
                        AgentTerminationReason.COST_BUDGET,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        None,
                        False,
                        trace,
                        "cost_budget_unverifiable",
                        "cost budget cannot be verified from available gateway cost data",
                    )
                if (
                    config.token_budget is not None
                    and total_usage is not None
                    and (
                        total_usage.total_tokens > config.token_budget
                        or (
                            response.message.tool_calls
                            and total_usage.total_tokens >= config.token_budget
                        )
                    )
                ):
                    return self._result(
                        config,
                        await terminal(
                            budget_terminal,
                            "token_budget_exhausted",
                            error_code="token_budget_exhausted",
                        ),
                        AgentTerminationReason.TOKEN_BUDGET,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        total_cost if cost_known else None,
                        False,
                        trace,
                        "token_budget_exhausted",
                        "token budget exhausted",
                    )
                current_ids = [call.call_id for call in response.message.tool_calls]
                if len(current_ids) != len(set(current_ids)) or seen_call_ids.intersection(
                    current_ids
                ):
                    return self._result(
                        config,
                        await terminal(
                            RunState.FAILED,
                            "invalid_response",
                            error_code="duplicate_tool_call_id",
                        ),
                        AgentTerminationReason.INVALID_RESPONSE,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        total_cost if cost_known else None,
                        False,
                        trace,
                        "duplicate_tool_call_id",
                        "model response contained a duplicate tool-call identifier",
                    )
                if (
                    config.cost_budget_usd is not None
                    and cost_known
                    and (
                        total_cost > config.cost_budget_usd
                        or (response.message.tool_calls and total_cost >= config.cost_budget_usd)
                    )
                ):
                    return self._result(
                        config,
                        await terminal(
                            budget_terminal,
                            "cost_budget_exhausted",
                            error_code="cost_budget_exhausted",
                        ),
                        AgentTerminationReason.COST_BUDGET,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        total_cost,
                        True,
                        trace,
                        "cost_budget_exhausted",
                        "cost budget exhausted",
                    )
                if not response.message.tool_calls:
                    if not response.message.content:
                        raise ValueError(
                            "model response contained neither visible text nor tool calls"
                        )
                    return self._result(
                        config,
                        await terminal(RunState.COMPLETED, "run_completed"),
                        AgentTerminationReason.FINAL_RESPONSE,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        total_cost if cost_known else None,
                        config.cost_budget_usd is not None and cost_known,
                        trace,
                        None,
                        None,
                        final_message=response.message,
                    )
                if len(steps) >= config.max_steps:
                    break
                seen_call_ids.update(current_ids)
                if tool_count + len(response.message.tool_calls) > config.max_tool_calls:
                    return self._result(
                        config,
                        await terminal(
                            RunState.FAILED,
                            "tool_budget_exhausted",
                            error_code="tool_budget_exhausted",
                        ),
                        AgentTerminationReason.TOOL_FAILURE,
                        steps,
                        tool_results,
                        total_usage,
                        usage_complete,
                        total_cost if cost_known else None,
                        False,
                        trace,
                        "tool_budget_exhausted",
                        "maximum tool calls exceeded",
                    )
                await set_state(RunState.WAITING_FOR_TOOL, event="tools_waiting")
                for call in response.message.tool_calls:
                    if call.name not in config.tool_names:
                        decision = PolicyDecision(
                            effect=PolicyEffect.DENY, reason=PolicyReason.POLICY_RESTRICTED
                        )
                        result = ToolResult(
                            call_id=call.call_id,
                            name=call.name,
                            result={
                                "error_code": "tool_not_permitted",
                                "message": "tool is not enabled for this run",
                            },
                            is_error=True,
                        )
                    else:
                        definition: ToolDefinition | None = None
                        exact_binding: ExactDispatchBinding | None = None
                        try:
                            definition = self.tool_executor.registry.get(call.name)
                        except ToolNotFoundError:
                            decision = PolicyDecision(
                                effect=PolicyEffect.DENY,
                                reason=PolicyReason.INVALID_POLICY,
                            )
                        else:
                            decision, exact_binding = self._dispatch_authorization(
                                config,
                                active_principal,
                                definition,
                                call,
                                durable_available=durable_available,
                            )

                        async def execute_tool(
                            current_call: ToolCall = call,
                            current_decision: PolicyDecision = decision,
                            current_definition: ToolDefinition | None = definition,
                            current_binding: ExactDispatchBinding | None = exact_binding,
                        ) -> ToolResult:
                            if current_definition is None:
                                return await self.tool_executor.execute(
                                    current_call,
                                    authorization=current_decision,
                                )
                            if current_decision.effect == PolicyEffect.DENY:
                                return self.tool_executor.policy_failure(
                                    current_call,
                                    "tool_not_permitted",
                                    "tool is not authorized for this run",
                                    current_decision,
                                )
                            approved = False
                            approved_request: ApprovalRequest | None = None
                            approved_decision_object: ApprovalDecision | None = None
                            approved_arguments_digest: str | None = None
                            # A consequential effect is governed by the durable
                            # A/B/C journal and only the explicit host seam may
                            # dispatch it. A is the authoritative consumption, so
                            # the in-memory approval store is not consumed here.
                            durable_required = (
                                current_binding is not None
                                and GrantCondition.VERIFIED_DURABILITY
                                in current_binding.decision.conditions
                            )
                            if current_decision.effect == PolicyEffect.APPROVAL_REQUIRED:
                                approval_provider = self.approval_provider
                                if approval_provider is None:
                                    add_trace("approval_provider_failed", outcome="unavailable")
                                    return self.tool_executor.policy_failure(
                                        current_call,
                                        "tool_approval_required",
                                        "trusted approval is unavailable",
                                        current_decision,
                                    )
                                execution_id = uuid4()
                                try:
                                    args_digest = _canonical_digest(current_call.arguments)
                                    authorization_digest = _authorization_digest(
                                        config,
                                        current_definition,
                                        current_decision,
                                        current_binding,
                                    )
                                    # The preview is composed here, in trusted
                                    # host code, from the same validated
                                    # snapshot the executor will run.
                                    validated_arguments = current_definition.validate_input(
                                        current_call.model_copy(deep=True).arguments
                                    )
                                    validated_payload = validated_arguments.model_dump(mode="json")
                                    current_definition.check_input_bounds(validated_payload)
                                    approved_arguments_digest = _canonical_digest(validated_payload)
                                    expires_at = datetime.now(UTC) + timedelta(
                                        seconds=self.approval_ttl_seconds
                                    )
                                    preview = compose_approval_preview(
                                        definition=current_definition,
                                        validated_arguments=validated_arguments,
                                        invocation_id=execution_id,
                                        arguments_sha256=args_digest,
                                        expires_at=expires_at,
                                        exact_binding=current_binding,
                                    )
                                except (TypeError, ValueError, YantraError):
                                    add_trace("approval_mismatched", outcome="invalid_binding")
                                    return self.tool_executor.failure(
                                        current_call,
                                        "tool_approval_invalid",
                                        "approval request could not be bound safely",
                                    )
                                request = ApprovalRequest(
                                    request_id=uuid4(),
                                    run_id=config.run_id,
                                    session_id=config.session_id,
                                    invocation_id=execution_id,
                                    tool_name=current_definition.name,
                                    definition_identity=id(current_definition),
                                    required_scopes=current_definition.permission_scopes,
                                    risk_level=current_definition.risk_level,
                                    policy_effect=current_decision.effect,
                                    policy_reason=current_decision.reason,
                                    arguments_sha256=args_digest,
                                    authorization_sha256=authorization_digest,
                                    exact_binding=current_binding,
                                    expires_at=expires_at,
                                    owner_id=active_principal.owner_id,
                                    tenant_id=active_principal.tenant_id,
                                    instance_id=active_principal.instance_id,
                                    preview=preview,
                                )
                                self.approval_store.register(request, current_definition)
                                add_trace("approval_requested", outcome="pending")
                                try:
                                    provider_response = await self._await(
                                        lambda: approval_provider.request_approval(request),
                                        cancellation,
                                        deadline=deadline,
                                    )
                                    decision = ApprovalDecision.model_validate(provider_response)
                                    if decision.status != ApprovalStatus.APPROVED:
                                        add_trace("approval_denied", outcome="denied")
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_denied",
                                            "tool invocation was not approved",
                                        )
                                    if (
                                        decision.request_id != request.request_id
                                        or decision.authorization_sha256
                                        != request.authorization_sha256
                                    ):
                                        add_trace("approval_mismatched", outcome="response_binding")
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_mismatched",
                                            "approval response does not match this invocation",
                                        )
                                    if (
                                        (
                                            decision.approver_principal_id is not None
                                            and (
                                                decision.approver_principal_id
                                                != active_principal.owner_id
                                                or decision.approver_tenant_id
                                                != active_principal.tenant_id
                                                or decision.approver_instance_id
                                                != active_principal.instance_id
                                            )
                                        )
                                        or (
                                            decision.execution_id is not None
                                            and decision.execution_id != request.invocation_id
                                        )
                                        or (
                                            decision.preview_sha256 is not None
                                            and decision.preview_sha256
                                            != approval_preview_digest(preview)
                                        )
                                    ):
                                        add_trace("approval_mismatched", outcome="approver_binding")
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_mismatched",
                                            "approval decision does not bind this invocation",
                                        )
                                    add_trace("approval_granted", outcome="approved")
                                    if datetime.now(UTC) >= request.expires_at:
                                        add_trace("approval_expired", outcome="expired")
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_expired",
                                            "approval expired before tool dispatch",
                                        )
                                    if cancellation is not None and cancellation.is_cancelled:
                                        raise _CancellationRequested
                                    if asyncio.get_running_loop().time() >= deadline:
                                        raise TimeoutError
                                    reauthorized_decision, reauthorized_binding = (
                                        self._dispatch_authorization(
                                            config,
                                            active_principal,
                                            current_definition,
                                            current_call,
                                            durable_available=durable_available,
                                        )
                                    )
                                    if (
                                        current_definition
                                        is not self.tool_executor.registry.get(current_call.name)
                                        or reauthorized_decision != current_decision
                                        or reauthorized_binding != current_binding
                                        or _authorization_digest(
                                            config,
                                            current_definition,
                                            reauthorized_decision,
                                            reauthorized_binding,
                                        )
                                        != request.authorization_sha256
                                    ):
                                        add_trace(
                                            "approval_mismatched", outcome="revalidation_failed"
                                        )
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_mismatched",
                                            "approval no longer matches the authorized invocation",
                                        )
                                    if not durable_required and not self.approval_store.consume(
                                        request, current_definition, decision
                                    ):
                                        add_trace(
                                            "approval_replay_rejected", outcome="not_consumed"
                                        )
                                        return self.tool_executor.failure(
                                            current_call,
                                            "tool_approval_replay",
                                            "approval is expired, mismatched, or already consumed",
                                        )
                                    approved = True
                                    approved_request = request
                                    approved_decision_object = decision
                                    # A consumes the approval for a durable
                                    # effect; the in-memory store is not the
                                    # authority there.
                                    add_trace(
                                        "approval_consumed"
                                        if not durable_required
                                        else "approval_verified",
                                        outcome="approved" if not durable_required else "durable",
                                    )
                                    if cancellation is not None and cancellation.is_cancelled:
                                        add_trace(
                                            "approval_cancelled", outcome="consumed_before_dispatch"
                                        )
                                        raise _CancellationRequested
                                except (_CancellationRequested, TimeoutError):
                                    raise
                                except Exception:
                                    add_trace("approval_provider_failed", outcome="failed")
                                    return self.tool_executor.failure(
                                        current_call,
                                        "tool_approval_unavailable",
                                        "trusted approval could not be obtained",
                                    )
                                finally:
                                    self.approval_store.revoke(request.request_id)
                                    if (
                                        not approved
                                        and cancellation is not None
                                        and cancellation.is_cancelled
                                    ):
                                        add_trace("approval_cancelled", outcome="cancelled")
                            else:
                                # Re-check immediately; the registry remains authoritative.
                                reauthorized_decision, reauthorized_binding = (
                                    self._dispatch_authorization(
                                        config,
                                        active_principal,
                                        current_definition,
                                        current_call,
                                        durable_available=durable_available,
                                    )
                                )
                                if (
                                    reauthorized_decision != current_decision
                                    or reauthorized_binding != current_binding
                                ):
                                    return self.tool_executor.failure(
                                        current_call,
                                        "tool_not_permitted",
                                        "tool authorization changed before dispatch",
                                    )
                            try:
                                arguments_digest = _canonical_digest(current_call.arguments)
                            except (TypeError, ValueError):
                                return self.tool_executor.failure(
                                    current_call,
                                    "tool_invalid_serialization",
                                    "tool arguments cannot be serialized safely",
                                )
                            worker_lease: AdmissionLease | None = None

                            def dispatch_is_stale() -> bool:
                                """Re-check every bound fact immediately before the claim."""
                                # Exact bindings are re-resolved after approval
                                # and any scheduler or worker wait; approved
                                # invocations also recheck their expiry here,
                                # immediately before the claim is minted.
                                if (
                                    current_binding is None
                                    and worker_lease is None
                                    and approved_request is None
                                    and self.skill_contribution_guard is None
                                ):
                                    return False
                                try:
                                    registered = self.tool_executor.registry.get(current_call.name)
                                except ToolNotFoundError:
                                    return True
                                if registered is not current_definition:
                                    return True
                                try:
                                    observed_digest = _canonical_digest(current_call.arguments)
                                except (TypeError, ValueError):
                                    return True
                                if observed_digest != arguments_digest:
                                    return True
                                reauthorized_decision, reauthorized_binding = (
                                    self._dispatch_authorization(
                                        config,
                                        active_principal,
                                        current_definition,
                                        current_call,
                                        durable_available=durable_available,
                                    )
                                )
                                if (
                                    reauthorized_decision != current_decision
                                    or reauthorized_binding != current_binding
                                ):
                                    return True
                                return approved_request is not None and (
                                    datetime.now(UTC) >= approved_request.expires_at
                                    or approved_request.arguments_sha256 != arguments_digest
                                    or _authorization_digest(
                                        config,
                                        current_definition,
                                        reauthorized_decision,
                                        reauthorized_binding,
                                    )
                                    != approved_request.authorization_sha256
                                )

                            if durable_required and current_binding is not None:
                                # The single trusted path for a consequential
                                # effect: A/B/C plus the sealed executor. It never
                                # falls through to the direct tool executor.
                                def durable_is_current() -> bool:
                                    if dispatch_is_stale():
                                        return False
                                    try:
                                        snapshot = current_definition.validate_input(
                                            current_call.model_copy(deep=True).arguments
                                        )
                                        observed = _canonical_digest(
                                            snapshot.model_dump(mode="json")
                                        )
                                    except (TypeError, ValueError, YantraError):
                                        return False
                                    return observed == approved_arguments_digest

                                return await self._dispatch_durable_effect(
                                    effect_authority,
                                    principal=active_principal,
                                    definition=current_definition,
                                    call=current_call,
                                    binding=current_binding,
                                    approval_request=approved_request,
                                    approval_decision=approved_decision_object,
                                    approved_arguments_digest=approved_arguments_digest,
                                    still_current=durable_is_current,
                                    tracker=effect_tracker,
                                    run_id=config.run_id,
                                    deadline=deadline,
                                    cancellation=cancellation,
                                )
                            if (
                                self.worker_admission
                                and current_definition.execution_boundary
                                == ToolExecutionBoundaryMode.SUBPROCESS
                            ):
                                # A worker slot is taken only here: after trusted
                                # authorization/approval and immediately before
                                # the real dispatch.
                                worker_lease = await acquire_service_lease(
                                    ResourceVector(worker_slots=1),
                                    event="worker_slot_lease_acquired",
                                )
                            try:
                                if deadline <= asyncio.get_running_loop().time():
                                    raise TimeoutError

                                if dispatch_is_stale():
                                    return self.tool_executor.failure(
                                        current_call,
                                        "tool_authorization_stale",
                                        "tool authorization changed while waiting for a worker",
                                    )
                                execution_authorization = self.__execution_authority.issue(
                                    run_id=config.run_id,
                                    call_id=current_call.call_id,
                                    definition=current_definition,
                                    arguments_sha256=arguments_digest,
                                    decision=current_decision,
                                    approval_granted=approved,
                                    exact_binding=current_binding,
                                    validated_arguments_sha256=approved_arguments_digest,
                                    expires_at=(
                                        None
                                        if approved_request is None
                                        else approved_request.expires_at.timestamp()
                                    ),
                                    execution_id=(
                                        None
                                        if approved_request is None
                                        else approved_request.execution_id
                                    ),
                                )
                                add_trace(
                                    "tool_dispatched",
                                    outcome="approved" if approved else "authorized",
                                )
                                return await _execute_observed(
                                    observer,
                                    self.tool_executor,
                                    current_call,
                                    authorization=current_decision,
                                    execution_authorization=execution_authorization,
                                    run_id=config.run_id,
                                    expected_definition=current_definition,
                                    timeout_seconds=max(
                                        0.000001,
                                        deadline - asyncio.get_running_loop().time(),
                                    ),
                                )
                            finally:
                                if worker_lease is not None:
                                    add_trace("worker_slot_lease_released", outcome="settled")
                                    await release_grant(
                                        worker_lease,
                                        failure_event="worker_slot_lease_release_failed",
                                    )

                        await release_execution_lease()
                        effect_in_flight = True
                        result = await self._await(
                            execute_tool,
                            cancellation,
                            deadline=deadline,
                        )
                        effect_in_flight = False
                        await acquire_execution_lease()
                    tool_results.append(result)
                    tool_count += 1
                    await _record_tool_result(observer, messages, call, result)
                    add_trace(
                        "tool_result",
                        tool_name=call.name,
                        call_id=call.call_id,
                        outcome="error" if result.is_error else "success",
                    )
                    # No sibling tool call or further model turn may follow an
                    # effect whose outcome is not known.
                    effect_tracker.require_resolved()
                if scheduled:
                    await set_state(RunState.READY, event="tools_settled")
                await set_state(RunState.RUNNING, event="tools_completed")
            return self._result(
                config,
                await terminal(RunState.FAILED, "max_steps", error_code="max_steps"),
                AgentTerminationReason.MAX_STEPS,
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                "max_steps",
                "maximum model steps reached",
            )
        except _CancellationRequested:
            cancelled = await terminal(RunState.CANCELLED, "run_cancelled")
            return self._result(
                config,
                cancelled,
                AgentTerminationReason.CANCELLED,
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                "cancelled",
                "agent run was cancelled",
            )
        except TimeoutError:
            # A timeout with an attempt possibly in flight is an ambiguous
            # external effect; only a settled slice settles DEADLINE_EXCEEDED.
            timed_out = await terminal(
                RunState.DEADLINE_EXCEEDED
                if scheduled and not effect_in_flight
                else RunState.FAILED,
                "run_timeout",
                error_code="run_timeout",
            )
            return self._result(
                config,
                timed_out,
                AgentTerminationReason.TIMEOUT,
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                "run_timeout",
                "agent run exceeded its wall-clock timeout",
            )
        except ProviderError as exc:
            failed = await terminal(RunState.FAILED, "provider_failure", error_code=exc.code)
            return self._result(
                config,
                failed,
                AgentTerminationReason.PROVIDER_FAILURE,
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                exc.code,
                exc.message,
            )
        except (YantraError, ValueError) as exc:
            if journal is not None and isinstance(exc, StorageError):
                # A durable commit failed. Never classify it as a model/tool
                # failure or attempt a second terminal commit that can only fail.
                raise
            error_code = getattr(exc, "code", "invalid_response")
            failed = await terminal(RunState.FAILED, "invalid_response", error_code=error_code)
            return self._result(
                config,
                failed,
                _failure_reason(exc),
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                error_code,
                str(exc),
            )
        except Exception:
            add_trace("provider_failure", outcome="unexpected_error", error_code="provider_error")
            failed = await terminal(
                RunState.FAILED, "provider_failure", error_code="provider_error"
            )
            return self._result(
                config,
                failed,
                AgentTerminationReason.PROVIDER_FAILURE,
                steps,
                tool_results,
                total_usage,
                usage_complete,
                total_cost if cost_known else None,
                False,
                trace,
                "provider_error",
                "model gateway execution failed unexpectedly",
            )
        finally:
            try:
                # Every exit path releases the active slice first, then the
                # retained-state reservation; cancellation during a wait
                # leaves no reservation behind.
                try:
                    await release_execution_lease()
                finally:
                    await release_retained_lease()
                await settle_capacity()
            finally:
                self._active_runs -= 1
                await self._stop_maintenance_if_idle()

    async def _generate_request(
        self,
        *,
        config: AgentRunConfig,
        messages: Sequence[Message],
        principal: Principal,
        remaining_tokens: int | None,
        output_token_limit: int | None,
        step_index: int = 0,
        observer: RunObserver | None = None,
    ) -> GatewayResponse:
        """Send one request; with compilation enabled it is bounded first.

        Compilation failures raise a typed :class:`ContextCompilationError`
        before the gateway is contacted, so the caller's existing failure
        handling records the run without any provider call.
        """
        tool_schemas = self._schemas(config, principal)
        generation = GenerationSettings(max_output_tokens=output_token_limit)
        active_observer = _observer_or_noop(observer)

        async def send(
            request_messages: Sequence[Message],
            request_tools: tuple[ProviderToolSchema, ...],
            request_generation: GenerationSettings,
            estimated_input_tokens: int | None = None,
        ) -> GatewayResponse:
            if active_observer is _NOOP_OBSERVER:
                return await self.gateway.generate(
                    model=config.model,
                    messages=request_messages,
                    tools=request_tools,
                    generation=request_generation,
                    timeout_seconds=config.timeout_seconds,
                    estimated_input_tokens=estimated_input_tokens,
                )
            return await self.gateway.generate_streaming(
                model=config.model,
                messages=request_messages,
                tools=request_tools,
                generation=request_generation,
                timeout_seconds=config.timeout_seconds,
                estimated_input_tokens=estimated_input_tokens,
                on_text=active_observer.on_text_delta,
                on_reasoning=active_observer.on_reasoning_delta,
            )

        if self.context_settings is None:
            return await send(messages, tool_schemas, generation)
        assembled = await self._assemble_context(
            config,
            messages,
            tool_schemas,
            remaining_tokens,
            principal=principal,
            step_index=step_index,
        )
        reserved_output = assembled.compiled.reserved_output
        bounded_output = (
            reserved_output
            if output_token_limit is None
            else min(output_token_limit, reserved_output)
        )
        return await send(
            assembled.messages,
            assembled.tool_schemas,
            GenerationSettings(max_output_tokens=bounded_output),
            assembled.input_tokens,
        )

    async def _assemble_context(
        self,
        config: AgentRunConfig,
        messages: Sequence[Message],
        tool_schemas: Sequence[ProviderToolSchema],
        remaining_tokens: int | None,
        *,
        principal: Principal,
        step_index: int,
    ) -> AssembledRequest:
        """Compile the outgoing request from real model metadata, or fail closed.

        The capacity is the smaller of the model's declared context window and
        the run's remaining token budget. An unknown context window is refused
        rather than replaced by an invented provider limit. Host supplements,
        when an explicit port is composed, are selected only after capacity is
        known and before the provider is contacted.
        """
        settings = self.context_settings
        assert settings is not None
        description = await self.gateway.describe(config.model)
        window = description.context_window_tokens
        if window is None:
            raise ContextModelLimitUnavailableError(
                "the model context window is unknown; refusing an unbounded request"
            )
        capacity = window if remaining_tokens is None else min(window, remaining_tokens)
        reserved = settings.default_output_reserve_tokens
        if description.max_output_tokens is not None:
            reserved = min(reserved, description.max_output_tokens)
        port = self.supplement_port
        input_capacity = capacity - reserved - settings.safety_margin_tokens
        if port is None or input_capacity <= 0:
            return assemble_request_context(
                messages,
                model_context_tokens=capacity,
                reserved_output_tokens=reserved,
                tool_schemas=tool_schemas,
                required_tool_names=tuple(sorted(settings.required_tool_names)),
                settings=settings,
            )
        supplements = await select_turn_supplements(
            port,
            SupplementRequest(
                purpose=SupplementPurpose.AGENT_MODEL_TURN,
                owner_id=principal.owner_id,
                tenant_id=principal.tenant_id,
                instance_id=principal.instance_id,
                model=config.model,
                step_index=step_index,
                authorized_tool_names=tuple(schema.name for schema in tool_schemas),
                remaining_input_tokens=input_capacity,
                session_id=config.session_id,
            ),
        )
        return assemble_host_request_context(
            messages,
            principal=principal,
            supplements=supplements,
            model_context_tokens=capacity,
            reserved_output_tokens=reserved,
            tool_schemas=tool_schemas,
            required_tool_names=tuple(sorted(settings.required_tool_names)),
            settings=settings,
        )

    def _schemas(
        self, config: AgentRunConfig, principal: Principal
    ) -> tuple[ProviderToolSchema, ...]:
        definitions = self.tool_executor.registry.list()
        names = set(config.tool_names)
        definitions = tuple(tool for tool in definitions if tool.name in names)
        eligible: list[ProviderToolSchema] = []
        for tool in definitions:
            effect = self._authorize(config, tool, principal).effect
            if effect == PolicyEffect.ALLOW or (
                effect == PolicyEffect.APPROVAL_REQUIRED and self.approval_provider is not None
            ):
                eligible.append(tool.provider_schema())
        return tuple(eligible)

    def _authorize(
        self, config: AgentRunConfig, definition: ToolDefinition, principal: Principal
    ) -> PolicyDecision:
        """Apply run authority before consulting a policy that can only restrict it."""
        if definition.owner_id is not None and definition.owner_id != principal.owner_id:
            return _denied(PolicyReason.MISSING_BINDING)
        narrowed = self._skill_dispatch_narrowing(principal, definition.name)
        if narrowed is not None:
            return narrowed
        required = definition.permission_scopes
        context = config.permission_context
        if not required:
            if not config.allow_legacy_unscoped_tools:
                return PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason=PolicyReason.POLICY_RESTRICTED,
                )
            if context is None:
                context = PolicyContext()
        if context is None:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.MISSING_CONTEXT)
        if required & context.denied_scopes:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.EXPLICIT_DENY)
        if not required <= context.granted_scopes:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.MISSING_SCOPE)
        if required & context.approval_required_scopes:
            return PolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=PolicyReason.APPROVAL_REQUIRED,
            )
        if definition.risk_level in context.approval_required_risks:
            return PolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=PolicyReason.RISK_RESTRICTED,
            )
        request = PolicyRequest(
            tool_name=definition.name,
            required_scopes=required,
            risk_level=definition.risk_level,
        )
        try:
            candidate = self.policy_evaluator.evaluate(request, context)
        except Exception:
            return PolicyDecision(effect=PolicyEffect.DENY, reason=PolicyReason.EVALUATOR_ERROR)
        try:
            decision = PolicyDecision.model_validate(candidate)
        except Exception:
            return PolicyDecision(
                effect=PolicyEffect.DENY,
                reason=PolicyReason.INVALID_POLICY,
            )
        if (
            decision.effect == PolicyEffect.ALLOW
            and not required
            and config.permission_context is None
        ):
            return PolicyDecision(
                effect=PolicyEffect.ALLOW,
                reason=PolicyReason.LEGACY_UNSCOPED,
            )
        return decision

    def _skill_dispatch_narrowing(
        self, principal: Principal, tool_name: str
    ) -> PolicyDecision | None:
        """Ask the host's explicit skill guard, which may only deny.

        Failures and malformed returns fail closed. A non-denial is ignored:
        the guard can never add, approve or widen anything beyond the run's
        configured authority.
        """
        guard = self.skill_contribution_guard
        if guard is None:
            return None
        try:
            candidate = guard.authorize_dispatch(principal=principal, tool_name=tool_name)
        except Exception:
            return _denied(PolicyReason.INVALID_POLICY)
        if candidate is None:
            return None
        try:
            decision = PolicyDecision.model_validate(candidate)
        except Exception:
            return _denied(PolicyReason.INVALID_POLICY)
        if decision.effect is PolicyEffect.DENY:
            return decision
        return None

    def _durable_available(self, authority: DurableEffectAuthority | None) -> bool:
        """A consequential effect needs this run's durable host and a dispatch seam."""
        return authority is not None and self.durable_effect_dispatch is not None

    def _dispatch_authorization(
        self,
        config: AgentRunConfig,
        principal: Principal,
        definition: ToolDefinition,
        call: ToolCall,
        *,
        durable_available: bool,
    ) -> tuple[PolicyDecision, ExactDispatchBinding | None]:
        """Combine legacy run authority with optional exact grant resolution.

        Legacy scope policy and the run's tool-name allowlist remain a ceiling:
        they can only deny or escalate to approval, never widen an exact
        decision. Without a configured resolver the legacy decision is returned
        unchanged, preserving existing integrations.
        """
        legacy = self._authorize(config, definition, principal)
        resolver = self.exact_grant_resolver
        if resolver is None or legacy.effect is PolicyEffect.DENY:
            return legacy, None
        try:
            arguments = definition.validate_input(call.model_copy(deep=True).arguments)
            definition.check_input_bounds(arguments.model_dump(mode="json"))
            arguments_sha256 = _canonical_digest(call.arguments)
        except (TypeError, ValueError, YantraError):
            return _denied(PolicyReason.INVALID_POLICY), None
        try:
            resolution = resolver.resolve(
                principal=principal,
                definition=definition,
                arguments=arguments,
                arguments_sha256=arguments_sha256,
                run_id=config.run_id,
                call_id=call.call_id,
            )
            if resolution is None:
                return _denied(PolicyReason.MISSING_BINDING), None
            trusted = ExactGrantResolution.model_validate(resolution)
        except Exception:
            return _denied(PolicyReason.INVALID_POLICY), None
        proposal = trusted.proposal
        authority = trusted.authority
        if (
            authority.principal_id != principal.owner_id
            or proposal.tool_name != definition.name
            or proposal.tool_version != definition.version
            or proposal.required_scopes != definition.permission_scopes
            or proposal.arguments_sha256 != arguments_sha256
        ):
            return _denied(PolicyReason.MISSING_BINDING), None
        try:
            exact = ExactGrantEvaluator().evaluate(GrantRequest(proposal=proposal), authority)
        except Exception:
            return _denied(PolicyReason.EVALUATOR_ERROR), None
        if exact.effect is PolicyEffect.DENY:
            return _denied(exact.reason), None
        if proposal.effect_class is EffectClass.PRIVILEGED:
            # This engine can dispatch only the trusted in-process/fixed-worker paths.
            return _denied(PolicyReason.UNSAFE_BOUNDARY), None
        if GrantCondition.VERIFIED_DURABILITY in exact.conditions and not durable_available:
            # A consequential effect needs both this run's durable host and an
            # explicit dispatch seam; otherwise it is denied before approval.
            return _denied(PolicyReason.DURABILITY_UNAVAILABLE), None
        if (
            legacy.effect is PolicyEffect.APPROVAL_REQUIRED
            or exact.effect is PolicyEffect.APPROVAL_REQUIRED
        ):
            decision = PolicyDecision(
                effect=PolicyEffect.APPROVAL_REQUIRED,
                reason=(
                    exact.reason
                    if exact.effect is PolicyEffect.APPROVAL_REQUIRED
                    else legacy.reason
                ),
            )
        else:
            decision = PolicyDecision(effect=PolicyEffect.ALLOW, reason=exact.reason)
        binding = ExactDispatchBinding(
            principal_id=authority.principal_id,
            policy_version=exact.policy_version,
            authority_epoch=authority.revocation_epoch,
            proposal=proposal,
            decision=exact,
        )
        return decision, binding

    async def _dispatch_durable_effect(
        self,
        authority: DurableEffectAuthority | None,
        *,
        principal: Principal,
        definition: ToolDefinition,
        call: ToolCall,
        binding: ExactDispatchBinding,
        approval_request: ApprovalRequest | None,
        approval_decision: ApprovalDecision | None,
        approved_arguments_digest: str | None,
        still_current: Callable[[], bool],
        tracker: EffectDispatchTracker,
        run_id: UUID,
        deadline: float,
        cancellation: CancellationToken | None,
    ) -> ToolResult:
        """Dispatch one consequential effect through the trusted A/B/C seam.

        Fails closed without invoking the executor when the seam or host support
        is absent, the live capability is withdrawn, or any step contradicts the
        approved effect. ``tracker`` tells the run loop whether the effect may
        have left the host, whatever result or error comes back here.
        """

        def unavailable() -> ToolResult:
            return self.tool_executor.failure(
                call,
                "tool_effect_unavailable",
                "durable effect dispatch failed closed before a known outcome",
            )

        seam = self.durable_effect_dispatch
        if (
            seam is None
            or authority is None
            or approval_request is None
            or approval_decision is None
        ):
            return unavailable()
        try:
            validated = definition.validate_input(call.model_copy(deep=True).arguments)
            arguments = validated.model_dump(mode="json")
            if _canonical_digest(arguments) != approved_arguments_digest:
                return unavailable()
            outcome = await run_durable_effect(
                seam,
                authority,
                principal=principal,
                run_id=run_id,
                approval_request=approval_request,
                approval_decision=approval_decision,
                exact_binding=binding,
                arguments=arguments,
                still_current=still_current,
                tracker=tracker,
                deadline=deadline,
                cancellation=(None if cancellation is None else lambda: cancellation.is_cancelled),
                settlement_allowance_seconds=self.terminal_settlement_allowance_seconds,
            )
        except TimeoutError:
            raise
        except Exception:
            return unavailable()
        payload = outcome.as_tool_payload()
        if outcome.is_error:
            payload["error_code"] = outcome.error_code
            payload["message"] = outcome.message
        return ToolResult(
            call_id=call.call_id,
            name=definition.name,
            result=payload,
            is_error=outcome.is_error,
        )

    async def _await(
        self,
        operation: Callable[[], Awaitable[_T]],
        cancellation: CancellationToken | None,
        *,
        deadline: float,
    ) -> _T:
        if cancellation is not None and cancellation.is_cancelled:
            raise _CancellationRequested
        if deadline <= asyncio.get_running_loop().time():
            # Reject before the operation starts: no callback runs at an
            # already elapsed deadline.
            raise TimeoutError

        async def within_deadline() -> _T:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout(remaining):
                return await operation()

        task: asyncio.Task[_T] = asyncio.create_task(within_deadline())
        if cancellation is None:
            return await task
        cancel_task = asyncio.create_task(cancellation.wait())
        try:
            done, _ = await asyncio.wait({task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            if cancel_task in done and not task.done():
                raise _CancellationRequested
            return await task
        finally:
            owned_tasks = (task, cancel_task)
            for owned_task in owned_tasks:
                if not owned_task.done():
                    owned_task.cancel()
            await asyncio.gather(*owned_tasks, return_exceptions=True)

    @staticmethod
    def _add_usage(current: TokenUsage | None, new: TokenUsage) -> TokenUsage:
        if current is None:
            return new
        return TokenUsage(
            input_tokens=current.input_tokens + new.input_tokens,
            output_tokens=current.output_tokens + new.output_tokens,
            total_tokens=current.total_tokens + new.total_tokens,
            cached_input_tokens=(
                None
                if current.cached_input_tokens is None or new.cached_input_tokens is None
                else current.cached_input_tokens + new.cached_input_tokens
            ),
            reasoning_tokens=(
                None
                if current.reasoning_tokens is None or new.reasoning_tokens is None
                else current.reasoning_tokens + new.reasoning_tokens
            ),
        )

    @staticmethod
    def _result(
        config: AgentRunConfig,
        state: RunState,
        reason: AgentTerminationReason,
        steps: Sequence[AgentStep],
        tool_results: Sequence[ToolResult],
        usage: TokenUsage | None,
        usage_complete: bool,
        total_cost: Decimal | None,
        cost_enforced: bool,
        trace: Sequence[ExecutionTraceEntry],
        error_code: str | None,
        error_message: str | None,
        *,
        final_message: Message | None = None,
    ) -> AgentRunResult:
        if state is RunState.OUTCOME_UNKNOWN:
            # The recorded state is authoritative over whichever stop reached it.
            reason = AgentTerminationReason.TOOL_FAILURE
            error_code = "tool_effect_uncertain"
            error_message = "effect outcome is unresolved and requires reconciliation"
        return AgentRunResult(
            run_id=config.run_id,
            session_id=config.session_id,
            state=state,
            termination_reason=reason,
            final_message=final_message,
            steps=tuple(steps),
            tool_results=tuple(tool_results),
            usage=usage if usage_complete else None,
            usage_complete=usage_complete,
            total_cost_usd=total_cost,
            cost_budget_enforced=cost_enforced,
            error_code=error_code,
            error_message=error_message,
            trace=tuple(trace),
        )
