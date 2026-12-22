"""Public asynchronous Python SDK facade over the YANTRA runtime.

Implements the embedded runtime surface described by ``dream_build.md``
§23.1 and §23.3: one owner-scoped runtime over an existing
:class:`~yantra.runtime.engine.AgentExecutionEngine` and storage port,
sessions, typed asynchronous completion, durable event-cursor streaming,
cancellation, and trusted approval resolution.

Trust boundary
--------------
``RuntimeConfig`` holds live, host-constructed components (engine or factory,
storage, trusted principal, optional approval store/provider). The SDK never
reads credentials or environment variables and never accepts model output as
identity. Every session, start, attach and approval resolution checks the
caller's host-supplied principal against the runtime/session owner and tenant.

Event stream
------------
Start runs are host-backed so the engine commits ordered per-run transition
events through storage before advancing. ``RunHandle.events()`` is a durable
cursor iterator: every poll asks storage for events strictly after the last
yielded sequence, each event is returned as a redacted dictionary, and the
iterator returns after a terminal event. ``RunHandle.cursor`` (and
``YantraRuntime.attach``) allow a client to reconnect without starting a new
run. Event payloads are metadata only and are redacted before exposed.

Approval resolution
-------------------
:class:`PendingApprovalProvider` is a trusted in-process ``ApprovalProvider``
whose pending requests are completed by
:meth:`YantraRuntime.resolve_approval`. The resolver verifies the caller's
principal and the exact preview digest (``approval_preview_digest``) before
constructing the bound ``ApprovalDecision``. It is never registered as a model
tool.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal, cast
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, YantraError
from yantra.core.events import ExecutionEvent, RunTransitionEvent
from yantra.core.identity import Principal
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import is_terminal_state
from yantra.observability.logging import _redact_value  # pyright: ignore[reportPrivateUsage]
from yantra.runtime.engine import AgentExecutionEngine, CancellationToken
from yantra.runtime.host import LocalHost
from yantra.runtime.models import AgentRunConfig, AgentRunResult
from yantra.storage.base import SessionRecord, Storage
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalProvider,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalStore,
    approval_preview_digest,
)

_TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})


class SdkError(YantraError):
    """Base class for public SDK facade failures."""

    code = "sdk_error"


class SdkConfigurationError(SdkError):
    """The SDK was composed or called with an incoherent configuration."""

    code = "sdk_configuration_error"


class SdkAuthorizationError(SdkError):
    """A caller principal is not authorized for this runtime or session."""

    code = "sdk_authorization_error"


class SdkApprovalError(SdkError):
    """A trusted approval could not be resolved or did not match its binding."""

    code = "sdk_approval_error"


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    """Live, host-constructed components for one embedded YANTRA runtime.

    Exactly one of ``engine`` or ``engine_factory`` must be supplied. When a
    factory is used the runtime owns the resulting engine and closes it on
    context exit. ``storage`` must be bound to the same owner/tenant scope as
    ``principal``; host-backed runs additionally require the adapter's atomic
    transition surface so durable events can be committed. ``owns_storage``
    opts into calling the adapter's ``close()`` on runtime shutdown. The
    optional approval store/provider are already-constructed trusted objects;
    they are never created from environment variables or credentials by the
    SDK.
    """

    storage: Storage
    principal: Principal
    engine: AgentExecutionEngine | None = None
    engine_factory: Callable[[], AgentExecutionEngine] | None = None
    approval_store: ApprovalStore | None = None
    approval_provider: ApprovalProvider | None = None
    owns_engine: bool = False
    owns_storage: bool = False
    poll_interval_seconds: float = 0.05

    def __post_init__(self) -> None:
        if not isinstance(self.principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("runtime config requires a trusted principal")
        if self.engine is None and self.engine_factory is None:
            raise SdkConfigurationError("runtime config requires an engine or an engine factory")
        if self.engine is not None and self.engine_factory is not None:
            raise SdkConfigurationError(
                "runtime config accepts either an engine or an engine factory, not both"
            )
        interval = self.poll_interval_seconds
        if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
            raise SdkConfigurationError("poll_interval_seconds must be a finite positive duration")


class PendingApprovalProvider:
    """Trusted in-process ``ApprovalProvider`` resolved by the host runtime.

    ``request_approval`` registers the trusted request and waits for trusted
    application code to call :meth:`YantraRuntime.resolve_approval`. A request
    is removed as soon as the engine stops awaiting it (completion, denial,
    cancellation or deadline), so no stale pending entry survives a run.
    """

    def __init__(self) -> None:
        self._pending: dict[UUID, tuple[ApprovalRequest, asyncio.Future[ApprovalDecision]]] = {}

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        future: asyncio.Future[ApprovalDecision] = asyncio.get_running_loop().create_future()
        if request.request_id in self._pending:
            raise SdkApprovalError("approval request identifier is already pending")
        self._pending[request.request_id] = (request, future)
        try:
            return await future
        finally:
            self._pending.pop(request.request_id, None)

    def resolve(
        self,
        approval_id: UUID,
        *,
        principal: Principal,
        expected_digest: str,
        decision: str,
    ) -> ApprovalDecision:
        """Resolve one pending request after verifying principal and preview digest."""
        entry = self._pending.get(approval_id)
        if entry is None:
            raise SdkApprovalError("no pending approval matches the identifier")
        request, future = entry
        if future.done():
            raise SdkApprovalError("approval was already resolved")
        if request.owner_id is not None and (
            request.owner_id != principal.owner_id
            or request.tenant_id != principal.tenant_id
            or request.instance_id != principal.instance_id
        ):
            raise SdkAuthorizationError("approver principal does not match the approval request")
        preview = request.preview
        if preview is None:
            raise SdkApprovalError("approval request has no bound preview digest")
        digest = approval_preview_digest(preview)
        if expected_digest != digest:
            raise SdkApprovalError("approval preview digest does not match")
        if decision == "approve":
            status = ApprovalStatus.APPROVED
        elif decision == "deny":
            status = ApprovalStatus.DENIED
        else:
            raise SdkApprovalError("decision must be 'approve' or 'deny'")
        resolved = ApprovalDecision(
            request_id=request.request_id,
            status=status,
            authorization_sha256=request.authorization_sha256,
            approver_principal_id=principal.owner_id,
            approver_tenant_id=principal.tenant_id,
            approver_instance_id=principal.instance_id,
            execution_id=request.invocation_id,
            preview_sha256=digest,
        )
        future.set_result(resolved)
        return resolved


class _StorageHost:
    """Minimal host view over an already-constructed storage port.

    The engine's host-backed run path needs only ``principal`` and
    ``storage``; durability/recovery optional surfaces stay absent and fail
    closed exactly as for a host composed without them.
    """

    def __init__(self, principal: Principal, storage: Storage) -> None:
        self.principal = principal
        self.storage = storage


def _redacted_event(event: ExecutionEvent) -> dict[str, object]:
    """Return one event as a JSON-safe, redacted dictionary."""
    payload = event.model_dump(mode="json")
    return cast(dict[str, object], _redact_value(payload))


def _is_terminal_event(event: ExecutionEvent) -> bool:
    """Return whether an event ends the run's ordered event stream."""
    if isinstance(event, RunTransitionEvent):
        return is_terminal_state(event.state)
    return event.event_type in _TERMINAL_EVENT_TYPES


class RunHandle:
    """Handle for one started or attached run.

    ``result()`` awaits the local engine task for a started run. ``cancel()``
    sets the run's cooperative cancellation token. ``events()`` yields
    redacted event dictionaries after the current cursor, updating ``cursor``
    as each event is consumed; a terminal event ends the iterator. An attached
    handle has no local task and never starts a new run.
    """

    def __init__(
        self,
        *,
        run_id: UUID,
        session_id: UUID,
        principal: Principal,
        storage: Storage,
        token: CancellationToken,
        poll_interval_seconds: float,
        cursor: int = 0,
    ) -> None:
        self.run_id = run_id
        self.session_id = session_id
        self.principal = principal
        self._storage = storage
        self._token = token
        self._poll_interval_seconds = poll_interval_seconds
        self._task: asyncio.Task[AgentRunResult] | None = None
        self._cursor = cursor

    @property
    def cursor(self) -> int:
        """Return the last event sequence consumed (or the attach cursor)."""
        return self._cursor

    @property
    def done(self) -> bool:
        """Return whether a started run's local task has finished."""
        task = self._task
        return task is not None and task.done()

    def _bind_task(self, task: asyncio.Task[AgentRunResult]) -> None:
        self._task = task

    def cancel(self) -> None:
        """Request cooperative cancellation of this run."""
        self._token.cancel()

    async def result(self) -> AgentRunResult:
        """Await and return the typed run result for a started run."""
        task = self._task
        if task is None:
            raise SdkError("an attached run handle does not carry a local result")
        return await asyncio.shield(task)

    async def events(self, from_cursor: int | None = None) -> AsyncIterator[dict[str, object]]:
        """Yield redacted events strictly after the cursor, stopping at terminal."""
        cursor = self._cursor if from_cursor is None else from_cursor
        if type(cursor) is not int or cursor < 0:
            raise SdkError("event cursor must be a non-negative integer")
        self._cursor = cursor
        while True:
            batch = await self._storage.list_events(
                self.session_id, run_id=self.run_id, after_sequence=cursor
            )
            for event in batch:
                cursor = event.sequence
                self._cursor = cursor
                yield _redacted_event(event)
                if _is_terminal_event(event):
                    return
            task = self._task
            if task is not None:
                if task.done() and not batch:
                    return
            elif not batch:
                return
            await asyncio.sleep(self._poll_interval_seconds)


class SessionsAPI:
    """Owner-scoped session creation over the runtime's storage port."""

    def __init__(self, runtime: YantraRuntime) -> None:
        self._runtime = runtime

    async def create(self, *, principal: Principal) -> SessionRecord:
        """Create a session owned by ``principal`` in the runtime namespace."""
        self._runtime._require_open()  # pyright: ignore[reportPrivateUsage]
        self._runtime._authorize_principal(principal)  # pyright: ignore[reportPrivateUsage]
        session = SessionRecord()
        await self._runtime._config.storage.create_session(session)  # pyright: ignore[reportPrivateUsage]
        self._runtime._record_session(session.session_id, principal)  # pyright: ignore[reportPrivateUsage]
        return session


def _build_run_config(agent: object, session_id: UUID, objective: str | None) -> AgentRunConfig:
    """Build a validated run config from an explicit config or agent definition."""
    if isinstance(agent, AgentRunConfig):
        if agent.session_id != session_id:
            raise SdkConfigurationError("run config session must match the requested session")
        if objective is not None and not objective.strip():
            raise SdkConfigurationError("objective must not be empty")
        return agent
    model = getattr(agent, "model", None)
    if not isinstance(model, str) or not model.strip():
        raise SdkConfigurationError("agent definition must provide a model")
    if objective is None or not objective.strip():
        raise SdkConfigurationError("objective is required when starting from an agent definition")
    max_steps = 8
    max_tool_calls = 16
    timeout_seconds = 300.0
    tool_names: tuple[str, ...] = ()
    budget = getattr(agent, "budget", None)
    budget_steps = getattr(budget, "max_steps", None)
    if isinstance(budget_steps, int) and not isinstance(budget_steps, bool) and budget_steps > 0:
        max_steps = budget_steps
    steps_attr = getattr(agent, "max_steps", None)
    if isinstance(steps_attr, int) and not isinstance(steps_attr, bool) and steps_attr > 0:
        max_steps = steps_attr
    calls_attr = getattr(agent, "max_tool_calls", None)
    if isinstance(calls_attr, int) and not isinstance(calls_attr, bool) and calls_attr >= 0:
        max_tool_calls = calls_attr
    timeout_attr = getattr(agent, "timeout_seconds", None)
    if (
        isinstance(timeout_attr, (int, float))
        and not isinstance(timeout_attr, bool)
        and math.isfinite(timeout_attr)
        and timeout_attr > 0
    ):
        timeout_seconds = float(timeout_attr)
    tools_attr = getattr(agent, "tool_names", None)
    if tools_attr is None:
        tools_attr = getattr(agent, "tools", None)
    if isinstance(tools_attr, (frozenset, set, tuple, list)):
        tool_items = cast(Iterable[object], tools_attr)
        tool_names = tuple(sorted(str(item) for item in tool_items))
    messages = (Message(role=MessageRole.USER, content=(TextContent(text=objective),)),)
    return AgentRunConfig(
        model=model,
        messages=messages,
        max_steps=max_steps,
        max_tool_calls=max_tool_calls,
        timeout_seconds=timeout_seconds,
        tool_names=tool_names,
        session_id=session_id,
    )


class YantraRuntime:
    """Owner-scoped embedded YANTRA runtime context manager.

    Use ``async with YantraRuntime(config) as runtime:``. Entering binds or
    creates the engine and verifies its principal; exiting cancels active
    runs, awaits them, and closes owned components. The runtime exposes
    ``sessions``, ``start``, ``attach`` and ``resolve_approval``.
    """

    def __init__(self, config: RuntimeConfig) -> None:
        self._config = config
        self._engine: AgentExecutionEngine | None = config.engine
        self._owns_engine = config.owns_engine or config.engine is None
        self._opened = False
        self._closed = False
        self._sessions = SessionsAPI(self)
        self._session_owners: dict[UUID, tuple[UUID, UUID]] = {}
        self._handles: dict[UUID, RunHandle] = {}
        self._tasks: set[asyncio.Task[AgentRunResult]] = set()

    @property
    def sessions(self) -> SessionsAPI:
        """Return the runtime's owner-scoped sessions API."""
        return self._sessions

    @property
    def principal(self) -> Principal:
        """Return the trusted runtime principal."""
        return self._config.principal

    async def __aenter__(self) -> YantraRuntime:
        if self._closed:
            raise SdkError("runtime is closed")
        if self._opened:
            raise SdkError("runtime is already open")
        engine = self._engine
        if engine is None:
            factory = self._config.engine_factory
            if factory is None:
                raise SdkConfigurationError("runtime requires an engine or engine factory")
            engine = factory()
            self._engine = engine
        if not isinstance(engine, AgentExecutionEngine):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("engine factory must return an AgentExecutionEngine")
        if engine.principal != self._config.principal:
            raise SdkConfigurationError("engine principal must match the runtime principal")
        self._opened = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Cancel active runs, await them, and close owned components once."""
        if self._closed:
            return
        self._closed = True
        self._opened = False
        handles = list(self._handles.values())
        for handle in handles:
            handle.cancel()
        tasks = list(self._tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        engine = self._engine
        if engine is not None and self._owns_engine:
            await engine.aclose()
        if self._config.owns_storage:
            close = getattr(self._config.storage, "close", None)
            if close is not None:
                if not callable(close):
                    raise SdkConfigurationError("storage close must be callable")
                outcome = close()
                if inspect.isawaitable(outcome):
                    await cast(Awaitable[None], outcome)

    async def start(
        self,
        agent: object,
        *,
        principal: Principal,
        session: UUID | SessionRecord,
        objective: str | None = None,
    ) -> RunHandle:
        """Start a host-backed run for an authorized owner and return its handle."""
        self._require_open()
        self._authorize_principal(principal)
        session_id = session.session_id if isinstance(session, SessionRecord) else session
        if not isinstance(session_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("session must be a SessionRecord or UUID")
        await self._authorize_session(session_id, principal)
        engine = self._require_engine()
        config = _build_run_config(agent, session_id, objective)
        token = CancellationToken()
        handle = RunHandle(
            run_id=config.run_id,
            session_id=session_id,
            principal=principal,
            storage=self._config.storage,
            token=token,
            poll_interval_seconds=self._config.poll_interval_seconds,
        )
        host = _StorageHost(self._config.principal, self._config.storage)
        task: asyncio.Task[AgentRunResult] = asyncio.create_task(
            engine.run(config, cancellation=token, host=cast(LocalHost, host))
        )
        self._tasks.add(task)
        task.add_done_callback(lambda _done: self._task_finished(task))
        handle._bind_task(task)  # pyright: ignore[reportPrivateUsage]
        self._handles[config.run_id] = handle
        return handle

    async def attach(
        self,
        run_id: UUID,
        session: UUID | SessionRecord,
        from_cursor: int = 0,
        *,
        principal: Principal | None = None,
    ) -> RunHandle:
        """Re-create an event iterator for an existing run without starting it."""
        self._require_open()
        actor = principal if principal is not None else self._config.principal
        self._authorize_principal(actor)
        if type(from_cursor) is not int or from_cursor < 0:
            raise SdkConfigurationError("from_cursor must be a non-negative integer")
        session_id = session.session_id if isinstance(session, SessionRecord) else session
        if not isinstance(session_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("session must be a SessionRecord or UUID")
        await self._authorize_session(session_id, actor)
        return RunHandle(
            run_id=run_id,
            session_id=session_id,
            principal=actor,
            storage=self._config.storage,
            token=CancellationToken(),
            poll_interval_seconds=self._config.poll_interval_seconds,
            cursor=from_cursor,
        )

    async def read_events(
        self,
        run_id: UUID,
        session: UUID | SessionRecord,
        *,
        from_cursor: int = 0,
        limit: int = 256,
        principal: Principal | None = None,
    ) -> tuple[dict[str, object], ...]:
        """Read one non-blocking, redacted page of durable events after a cursor."""
        self._require_open()
        actor = principal if principal is not None else self._config.principal
        self._authorize_principal(actor)
        if not isinstance(run_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("run_id must be a UUID")
        if type(from_cursor) is not int or from_cursor < 0:
            raise SdkConfigurationError("from_cursor must be a non-negative integer")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise SdkConfigurationError("limit must be an integer between 1 and 256")
        session_id = session.session_id if isinstance(session, SessionRecord) else session
        if not isinstance(session_id, UUID):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkConfigurationError("session must be a SessionRecord or UUID")
        await self._authorize_session(session_id, actor)
        batch = await self._config.storage.list_events(
            session_id, run_id=run_id, after_sequence=from_cursor
        )
        return tuple(_redacted_event(event) for event in batch[:limit])

    async def resolve_approval(
        self,
        approval_id: UUID,
        *,
        principal: Principal,
        expected_digest: str,
        decision: Literal["approve", "deny"],
    ) -> ApprovalDecision:
        """Resolve one pending trusted approval after principal and digest checks."""
        self._require_open()
        self._authorize_principal(principal)
        provider = self._approval_provider()
        if not isinstance(provider, PendingApprovalProvider):
            raise SdkApprovalError(
                "configured approval provider does not support runtime resolution"
            )
        return provider.resolve(
            approval_id,
            principal=principal,
            expected_digest=expected_digest,
            decision=decision,
        )

    def _approval_provider(self) -> ApprovalProvider | None:
        if self._config.approval_provider is not None:
            return self._config.approval_provider
        engine = self._engine
        return None if engine is None else engine.approval_provider

    def _require_open(self) -> None:
        if not self._opened or self._closed:
            raise SdkError("runtime must be open through 'async with YantraRuntime(config)'")

    def _require_engine(self) -> AgentExecutionEngine:
        engine = self._engine
        if engine is None:
            raise SdkConfigurationError("runtime has no bound engine")
        return engine

    def _authorize_principal(self, principal: Principal) -> None:
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise SdkAuthorizationError("a trusted principal is required")
        expected = (self._config.principal.owner_id, self._config.principal.tenant_id)
        observed = (principal.owner_id, principal.tenant_id)
        if observed != expected:
            raise SdkAuthorizationError("principal is not authorized for this runtime")

    async def _authorize_session(self, session_id: UUID, principal: Principal) -> None:
        scope = (principal.owner_id, principal.tenant_id)
        recorded = self._session_owners.get(session_id)
        if recorded is not None and recorded != scope:
            raise SdkAuthorizationError("session belongs to another principal")
        try:
            await self._config.storage.get_session(session_id)
        except RecordNotFoundError as exc:
            raise SdkAuthorizationError("session is not available for this principal") from exc

    def _record_session(self, session_id: UUID, principal: Principal) -> None:
        self._session_owners[session_id] = (principal.owner_id, principal.tenant_id)

    def _task_finished(self, task: asyncio.Task[AgentRunResult]) -> None:
        self._tasks.discard(task)
        if not task.cancelled():
            # Retrieve any failure so an unobserved handle never leaks a warning;
            # awaiting result() still raises the same exception.
            task.exception()
