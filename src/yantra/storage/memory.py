"""Async in-memory storage adapter with isolated state and event ordering checks."""

from __future__ import annotations

import asyncio
from uuid import UUID

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import ExecutionEvent
from yantra.core.identity import Principal
from yantra.core.messages import Message
from yantra.storage.base import SessionRecord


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

    async def append_event(self, event: ExecutionEvent) -> None:
        """Append the next per-run event sequence for a session owned by the principal."""
        async with self._state.lock:
            self._authorize(event.session_id)
            if event.event_id in self._state.event_ids:
                raise StorageConflictError(f"event {event.event_id} already exists")

            known_session = self._state.run_sessions.get(event.run_id)
            if known_session is not None and known_session != event.session_id:
                raise StorageConflictError("a run cannot be associated with multiple sessions")

            run_events = self._state.run_sequences.setdefault(event.run_id, [])
            expected_sequence = len(run_events) + 1
            if event.sequence != expected_sequence:
                raise StorageConflictError(
                    f"run {event.run_id} expected event sequence {expected_sequence}, "
                    f"received {event.sequence}"
                )

            self._state.run_sessions[event.run_id] = event.session_id
            stored_event = event.model_copy(deep=True)
            run_events.append(stored_event)
            self._state.events[event.session_id].append(stored_event)
            self._state.event_ids.add(event.event_id)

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


class InMemoryStorage(_PrincipalBoundOperations):
    """Non-durable storage implementation for local use and deterministic tests.

    The default instance is bound to an instance-private principal, so it only
    sees records created through its own view. Host code may call
    `bind_principal` to obtain a view bound to an authenticated principal; model
    output and resource metadata must never be used as the source of identity.
    """

    def __init__(self) -> None:
        self._state = _StoreState()
        self._principal = Principal.local_instance()

    def bind_principal(self, principal: Principal) -> BoundInMemoryStorage:
        """Return a view of this same store bound to a host-supplied principal.

        This is a host-only entry point: expose it to trusted application code,
        never to a model-facing tool or an untrusted resource. Views share the
        global duplicate-ID and event-sequence invariants of this store.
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
