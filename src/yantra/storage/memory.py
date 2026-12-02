"""Async in-memory storage adapter with isolated state and atomic transitions.

The adapter keeps the legacy session/message/event surface unchanged and adds
the :class:`~yantra.storage.transitions.PersistenceTransitionPort` on the same
principal-bound views. One store-wide :class:`asyncio.Lock` covers the owner
check, the compare-and-set on the run state version, the state update, the
ordered event append, the optional safe checkpoint and the idempotency receipt,
so two writers that expect the same version can never both commit.

This is explicitly ephemeral. The lock makes a transition atomic inside one
event loop only; nothing here is a durable journal, so a process restart loses
committed state and offers no crash-recovery guarantee (dream_build.md 12.1).
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import ExecutionEvent
from yantra.core.identity import Principal
from yantra.core.messages import Message
from yantra.core.states import RunState
from yantra.storage.base import SessionRecord
from yantra.storage.transitions import (
    SUPPORTED_BACKEND_SCHEMA_VERSION,
    PersistenceCapabilities,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
    resolve_idempotent_replay,
)

# Idempotency receipts are scoped to one authenticated owner identity, so
# reusing a key for a different run or payload is a conflict rather than a
# silently misassociated replay.
_ReceiptKey = tuple[UUID, UUID, str]


class _StoreState:
    """Mutable state shared by every principal-bound view of one store."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.sessions: dict[UUID, SessionRecord] = {}
        self.messages: dict[UUID, list[Message]] = {}
        self.events: dict[UUID, list[ExecutionEvent]] = {}
        self.session_scopes: dict[UUID, tuple[UUID, UUID]] = {}
        self.run_sessions: dict[UUID, UUID] = {}
        self.run_sequences: dict[UUID, list[ExecutionEvent]] = {}
        self.event_ids: set[UUID] = set()
        # State and version committed by the last accepted transition.
        self.run_states: dict[UUID, tuple[RunState, int]] = {}
        # Original committed result per owner idempotency key.
        self.transition_receipts: dict[_ReceiptKey, TransitionResult] = {}
        self.checkpoints: dict[UUID, TransitionCheckpoint] = {}


class _PrincipalBoundOperations:
    """Storage operations authorized against the view's host-supplied principal."""

    _state: _StoreState
    _principal: Principal

    def _authorize(self, session_id: UUID) -> None:
        """Raise the same not-found result for an absent or foreign session."""
        scope = self._state.session_scopes.get(session_id)
        expected = (self._principal.owner_id, self._principal.tenant_id)
        if scope != expected:
            raise RecordNotFoundError(f"session {session_id} was not found")

    async def create_session(self, session: SessionRecord) -> None:
        """Create a session owned by the bound principal or raise a storage conflict."""
        async with self._state.lock:
            if session.session_id in self._state.sessions:
                raise StorageConflictError(f"session {session.session_id} already exists")
            self._state.sessions[session.session_id] = session.model_copy(deep=True)
            self._state.messages[session.session_id] = []
            self._state.events[session.session_id] = []
            self._state.session_scopes[session.session_id] = (
                self._principal.owner_id,
                self._principal.tenant_id,
            )

    async def get_session(self, session_id: UUID) -> SessionRecord:
        """Return a session owned by the bound principal or raise RecordNotFoundError."""
        async with self._state.lock:
            self._authorize(session_id)
            return self._state.sessions[session_id].model_copy(deep=True)

    async def append_message(self, session_id: UUID, message: Message) -> None:
        """Append one immutable message to a session owned by the bound principal."""
        async with self._state.lock:
            self._authorize(session_id)
            self._state.messages[session_id].append(message.model_copy(deep=True))

    async def list_messages(self, session_id: UUID) -> tuple[Message, ...]:
        """Return messages in append order for a session owned by the bound principal."""
        async with self._state.lock:
            self._authorize(session_id)
            return tuple(
                message.model_copy(deep=True) for message in self._state.messages[session_id]
            )

    def _append_event_locked(self, event: ExecutionEvent) -> None:
        """Append one event in sequence order; the caller holds the store lock.

        Every validation runs before the first mutation, so a rejected append
        leaves the shared event ordering untouched.
        """
        if event.event_id in self._state.event_ids:
            raise StorageConflictError(f"event {event.event_id} already exists")

        known_session = self._state.run_sessions.get(event.run_id)
        if known_session is not None and known_session != event.session_id:
            raise StorageConflictError("a run cannot be associated with multiple sessions")

        run_events = self._state.run_sequences.get(event.run_id, [])
        expected_sequence = len(run_events) + 1
        if event.sequence != expected_sequence:
            raise StorageConflictError(
                f"run {event.run_id} expected event sequence {expected_sequence}, "
                f"received {event.sequence}"
            )

        stored_event = event.model_copy(deep=True)
        self._state.run_sessions[event.run_id] = event.session_id
        self._state.run_sequences.setdefault(event.run_id, []).append(stored_event)
        self._state.events[event.session_id].append(stored_event)
        self._state.event_ids.add(event.event_id)

    async def append_event(self, event: ExecutionEvent) -> None:
        """Append the next per-run event sequence for a session owned by the principal."""
        async with self._state.lock:
            self._authorize(event.session_id)
            self._append_event_locked(event)

    async def list_events(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        after_sequence: int = 0,
    ) -> tuple[ExecutionEvent, ...]:
        """List events for a session owned by the bound principal in append order."""
        if after_sequence < 0:
            raise ValueError("after_sequence cannot be negative")
        async with self._state.lock:
            self._authorize(session_id)
            return tuple(
                event.model_copy(deep=True)
                for event in self._state.events[session_id]
                if (run_id is None or event.run_id == run_id) and event.sequence > after_sequence
            )

    async def capabilities(self) -> PersistenceCapabilities:
        """Report memory-mode guarantees: atomic in-process, never durable."""
        return PersistenceCapabilities(
            durable=False,
            atomic_transitions=True,
            durable_effect_journal=False,
            keyword_search=False,
            vector_search=False,
            distributed_leases=False,
            schema_version=SUPPORTED_BACKEND_SCHEMA_VERSION,
        )

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        """Commit one atomic run-state transition under the store-wide lock.

        The same lock covers the principal check, the owner-scoped session
        check, the run/session binding, the compare-and-set on
        ``expected_version`` and ``current_state``, the ordered event append,
        the optional checkpoint and the idempotency receipt. A request that
        fails any check before the commit point mutates nothing, so a stale or
        illegal transition can never leave a half-applied state.

        A repeated request with the same key and canonical digest returns the
        original committed result with ``replayed=True``; the same key with a
        different digest raises :class:`IdempotencyConflictError` (12.4).
        """
        request = request.model_copy(deep=True)
        request.require_principal(self._principal)
        receipt_key: _ReceiptKey = (
            request.owner_id,
            request.tenant_id,
            request.idempotency_key,
        )
        async with self._state.lock:
            self._authorize(request.session_id)

            stored = self._state.transition_receipts.get(receipt_key)
            if stored is not None:
                return resolve_idempotent_replay(request, stored)

            bound_session = self._state.run_sessions.get(request.run_id)
            if bound_session is not None and bound_session != request.session_id:
                raise StorageConflictError("a run cannot be associated with multiple sessions")

            current = self._state.run_states.get(request.run_id)
            observed_state, observed_version = (RunState.CREATED, 0) if current is None else current
            if (
                request.expected_version != observed_version
                or request.current_state != observed_state
            ):
                raise StorageConflictError(
                    f"run state conflict: expected version {request.expected_version} in state "
                    f"{request.current_state.value}, current version {observed_version} in state "
                    f"{observed_state.value}"
                )

            checkpoint = request.checkpoint
            if checkpoint is not None and checkpoint.checkpoint_id in self._state.checkpoints:
                raise StorageConflictError(f"checkpoint {checkpoint.checkpoint_id} already exists")

            # Build the response before mutating so a validation failure cannot
            # leave the state, event log, checkpoint and receipt disagreeing.
            result = TransitionResult.from_request(request)
            self._append_event_locked(request.event)
            if checkpoint is not None:
                self._state.checkpoints[checkpoint.checkpoint_id] = checkpoint.model_copy(deep=True)
            self._state.run_states[request.run_id] = (request.next_state, request.next_version)
            self._state.transition_receipts[receipt_key] = result
            return result

    async def get_checkpoint(self, session_id: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        """Return a committed checkpoint for a session owned by the principal."""
        async with self._state.lock:
            self._authorize(session_id)
            checkpoint = self._state.checkpoints.get(checkpoint_id)
            if checkpoint is None or self._state.run_sessions.get(checkpoint.run_id) != session_id:
                raise RecordNotFoundError(f"checkpoint {checkpoint_id} was not found")
            return checkpoint.model_copy(deep=True)


class InMemoryStorage(_PrincipalBoundOperations):
    """Non-durable storage implementation for local use and deterministic tests.

    The default instance is bound to an instance-private principal, so it only
    sees records created through its own view. Host code may call
    `bind_principal` to obtain a view bound to an authenticated principal; model
    output and resource metadata must never be used as the source of identity.

    Mode capabilities are explicit: transitions are atomic inside this process,
    but nothing survives the process and no crash-recovery journal exists.
    """

    def __init__(self) -> None:
        self._state = _StoreState()
        self._principal = Principal.local_instance()

    def bind_principal(self, principal: Principal) -> BoundInMemoryStorage:
        """Return a view of this same store bound to a host-supplied principal.

        This is a host-only entry point: expose it to trusted application code,
        never to a model-facing tool or an untrusted resource. Views share the
        global duplicate-ID, event-sequence and transition invariants of this
        store.
        """
        return BoundInMemoryStorage(self._state, principal)


class BoundInMemoryStorage(_PrincipalBoundOperations):
    """A storage view that only accesses records of one host-supplied principal."""

    def __init__(self, state: _StoreState, principal: Principal) -> None:
        self._state = state
        self._principal = principal

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this view was bound to."""
        return self._principal


__all__ = ["BoundInMemoryStorage", "InMemoryStorage"]
