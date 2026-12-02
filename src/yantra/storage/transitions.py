"""Typed persistence transition and safe-checkpoint contract.

Implements the declarative half of dream_build.md 12.1, 12.3-12.4 and 13.1:

* one CAS-guarded :class:`TransitionRequest` binds the authenticated
  owner/tenant, the session and run, the state versions the caller expects and
  produces, one ordered event, an optional checkpoint and an idempotency key;
* the request carries a canonical digest over its exact normalized content, so
  a repeated key with identical content may replay the committed result while a
  changed payload must conflict (12.4);
* structural coherence, version increments, state-machine legality, terminal
  state semantics, event ordering and checkpoint boundaries are enforced at
  construction time;
* :class:`PersistenceCapabilities` models the negotiated backend surface from
  12.1 and fails closed for a backend that cannot commit atomic transitions or
  whose schema version is expired or unknown.

This module is a pure contract. It performs no I/O, opens no database and
implements no backend. Actual compare-and-set on ``state_version``, unique
``(run_id, seq)`` ordering, idempotent receipt replay and rollback remain
obligations of every durable adapter (memory, SQLite and the optional
Prisma/PostgreSQL service). Existing ``yantra.storage.base.Storage`` method
signatures are unchanged; an adapter opts in by also implementing
:class:`PersistenceTransitionPort`.

Canonical encoding is bounded and versioned through
:mod:`yantra.core.serialization`; timestamps are normalized to UTC for the
digest so the same instant digests identically regardless of offset spelling.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Final, Protocol, Self, cast, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from yantra.core.errors import (
    InvalidStateTransitionError,
    StorageConflictError,
    StorageError,
)
from yantra.core.events import ExecutionEvent
from yantra.core.identity import BoundedIdentifier, Principal
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
    canonical_json_dumps,
    canonical_json_loads,
)
from yantra.core.states import RunState, is_terminal_state, validate_transition

# Versioned payload contract covered by every request digest.
TRANSITION_REQUEST_SCHEMA_VERSION: Final = "yantra.persistence-transition.v1"
# Oldest persistence schema whose transition guarantees this client accepts.
MIN_SUPPORTED_BACKEND_SCHEMA_VERSION: Final = 1
# Newest persistence schema this client understands; anything newer is unknown.
SUPPORTED_BACKEND_SCHEMA_VERSION: Final = 1

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# Opaque, scheme-prefixed reference (for example ``artifact:sha256:...``). No
# whitespace, no absolute paths: the contract never interprets the target.
_OPAQUE_REFERENCE = re.compile(r"^[a-z][a-z0-9+.-]{0,31}:[A-Za-z0-9_.:/-]{1,479}$")


class PersistenceTransitionError(StorageError):
    """A persistence request is structurally invalid or unsupported."""

    code = "persistence_transition_error"


class PersistenceCapabilityError(PersistenceTransitionError):
    """The negotiated backend cannot provide a required persistence guarantee."""

    code = "persistence_capability_error"


class PersistenceSchemaError(PersistenceTransitionError):
    """The backend schema version is expired or unknown to this client."""

    code = "persistence_schema_error"


class IdempotencyConflictError(StorageConflictError):
    """An idempotency key was replayed with a different canonical request."""

    code = "idempotency_conflict"


def _require_timezone_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value


class TransitionCheckpoint(BaseModel):
    """Opaque, typed reference to a safe-boundary checkpoint (12.3, 13.1).

    The contract validates that the reference describes the boundary this
    commit produces; it never opens or interprets the referenced state. A
    checkpoint captures definition refs, state, approved observations,
    remaining reservations and the event cursor, so it must not point at a
    partial model stream or an in-flight external call.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_id: UUID
    run_id: UUID
    state_version: int = Field(strict=True, ge=0, le=2**63 - 1)
    event_cursor: int = Field(strict=True, ge=0, le=2**63 - 1)
    digest: str = Field(pattern=_SHA256_HEX.pattern)
    state_ref: str | None = Field(default=None, pattern=_OPAQUE_REFERENCE.pattern)

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the bounded JSON view covered by the request digest."""
        return {
            "checkpoint_id": str(self.checkpoint_id),
            "run_id": str(self.run_id),
            "state_version": self.state_version,
            "event_cursor": self.event_cursor,
            "digest": self.digest,
            "state_ref": self.state_ref,
        }


def _event_document(event: ExecutionEvent) -> dict[str, JsonValue]:
    """Return the event as normalized JSON with a UTC instant for the digest."""
    document = cast("dict[str, JsonValue]", event.model_dump(mode="json"))
    document["occurred_at"] = event.occurred_at.astimezone(UTC).isoformat()
    return document


class TransitionRequest(BaseModel):
    """One atomic run-state transition with its event and optional checkpoint.

    The request is the sole input to ``PersistenceTransitionPort.transition``.
    Every field is covered by :attr:`request_digest`, so a backend can store
    the digest beside the committed result and replay it only for a byte-equal
    canonical request. The caller-supplied ``expected_version`` and
    ``current_state`` are what a backend must compare-and-set against; the
    contract itself is pure.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = TRANSITION_REQUEST_SCHEMA_VERSION
    owner_id: UUID
    tenant_id: UUID
    session_id: UUID
    run_id: UUID
    current_state: RunState
    next_state: RunState
    expected_version: int = Field(strict=True, ge=0, le=2**63 - 1)
    next_version: int = Field(strict=True, ge=1, le=2**63 - 1)
    expected_event_sequence: int = Field(strict=True, ge=1, le=2**63 - 1)
    event: ExecutionEvent
    checkpoint: TransitionCheckpoint | None = None
    idempotency_key: BoundedIdentifier

    @classmethod
    def for_principal(
        cls,
        principal: Principal,
        *,
        session_id: UUID,
        run_id: UUID,
        current_state: RunState,
        next_state: RunState,
        expected_version: int,
        next_version: int,
        expected_event_sequence: int,
        event: ExecutionEvent,
        idempotency_key: str,
        checkpoint: TransitionCheckpoint | None = None,
    ) -> TransitionRequest:
        """Bind the authenticated principal instead of caller-supplied identity."""
        return cls(
            owner_id=principal.owner_id,
            tenant_id=principal.tenant_id,
            session_id=session_id,
            run_id=run_id,
            current_state=current_state,
            next_state=next_state,
            expected_version=expected_version,
            next_version=next_version,
            expected_event_sequence=expected_event_sequence,
            event=event,
            checkpoint=checkpoint,
            idempotency_key=idempotency_key,
        )

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_supported(cls, value: str) -> str:
        if value != TRANSITION_REQUEST_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported transition schema version; expected "
                f"{TRANSITION_REQUEST_SCHEMA_VERSION!r}"
            )
        return value

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        self._check_versions()
        self._check_states()
        self._check_event_binding()
        self._check_checkpoint()
        return self

    def _check_versions(self) -> None:
        if self.next_version != self.expected_version + 1:
            raise ValueError("next_version must be exactly expected_version + 1")
        if self.expected_version == 0 and self.current_state != RunState.CREATED:
            raise ValueError("version 0 is only coherent with the created state")

    def _check_states(self) -> None:
        if is_terminal_state(self.current_state):
            raise InvalidStateTransitionError(
                f"terminal state {self.current_state.value} never transitions"
            )
        # Raises InvalidStateTransitionError for an undocumented edge.
        validate_transition(self.current_state, self.next_state)

    def _check_event_binding(self) -> None:
        if self.event.run_id != self.run_id:
            raise ValueError("event belongs to a different run")
        if self.event.session_id != self.session_id:
            raise ValueError("event belongs to a different session")
        if self.event.sequence != self.expected_event_sequence:
            raise ValueError("event sequence does not match the expected cursor")

    def _check_checkpoint(self) -> None:
        checkpoint = self.checkpoint
        if checkpoint is None:
            return
        if checkpoint.run_id != self.run_id:
            raise ValueError("checkpoint belongs to a different run")
        if checkpoint.state_version != self.next_version:
            raise ValueError("checkpoint must describe the committed state version")
        if checkpoint.event_cursor != self.expected_event_sequence:
            raise ValueError("checkpoint cursor must match the committed event sequence")

    def require_principal(self, principal: Principal) -> None:
        """Raise unless this request binds the authenticated owner and tenant."""
        if (self.owner_id, self.tenant_id) != (principal.owner_id, principal.tenant_id):
            raise PersistenceTransitionError(
                "transition request does not bind the authenticated principal"
            )

    def canonical_document(self) -> dict[str, JsonValue]:
        """Return the bounded, deterministic JSON document for this request."""
        return {
            "schema_version": self.schema_version,
            "owner_id": str(self.owner_id),
            "tenant_id": str(self.tenant_id),
            "session_id": str(self.session_id),
            "run_id": str(self.run_id),
            "current_state": self.current_state.value,
            "next_state": self.next_state.value,
            "expected_version": self.expected_version,
            "next_version": self.next_version,
            "expected_event_sequence": self.expected_event_sequence,
            "event": _event_document(self.event),
            "checkpoint": None if self.checkpoint is None else self.checkpoint.canonical_document(),
            "idempotency_key": self.idempotency_key,
        }

    @property
    def request_digest(self) -> str:
        """Return the canonical digest an adapter stores and replays against."""
        return transition_request_digest(self)


def transition_request_digest(request: TransitionRequest) -> str:
    """Return the SHA-256 digest over the request's canonical encoding."""
    return canonical_json_digest(
        request.canonical_document(), schema_version=TRANSITION_REQUEST_SCHEMA_VERSION
    )


def encode_transition_request(request: TransitionRequest) -> str:
    """Encode a request as bounded canonical JSON for durable storage or transport."""
    return canonical_json_dumps(
        request.canonical_document(), schema_version=TRANSITION_REQUEST_SCHEMA_VERSION
    )


def decode_transition_request(value: str | bytes) -> TransitionRequest:
    """Decode a stored request, rejecting unknown schemas and malformed input."""
    payload = canonical_json_loads(value)
    if not isinstance(payload, dict):
        raise CanonicalJSONError("transition request must be a JSON object")
    if "schema_version" not in payload:
        raise CanonicalJSONError("transition request is missing its schema version")
    return TransitionRequest.model_validate(payload)


class TransitionResult(BaseModel):
    """The committed outcome returned by an adapter for one transition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    session_id: UUID
    run_id: UUID
    state: RunState
    version: int = Field(strict=True, ge=1, le=2**63 - 1)
    event_sequence: int = Field(strict=True, ge=1, le=2**63 - 1)
    checkpoint_id: UUID | None = None
    idempotency_key: BoundedIdentifier
    request_digest: str = Field(pattern=_SHA256_HEX.pattern)
    replayed: bool = False
    committed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("committed_at")
    @classmethod
    def committed_at_is_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value)

    @classmethod
    def from_request(
        cls,
        request: TransitionRequest,
        *,
        replayed: bool = False,
        committed_at: datetime | None = None,
    ) -> TransitionResult:
        """Derive the result an adapter must return for this request."""
        return cls(
            owner_id=request.owner_id,
            session_id=request.session_id,
            run_id=request.run_id,
            state=request.next_state,
            version=request.next_version,
            event_sequence=request.event.sequence,
            checkpoint_id=None if request.checkpoint is None else request.checkpoint.checkpoint_id,
            idempotency_key=request.idempotency_key,
            request_digest=request.request_digest,
            replayed=replayed,
            committed_at=committed_at or datetime.now(UTC),
        )


def resolve_idempotent_replay(
    request: TransitionRequest, stored: TransitionResult
) -> TransitionResult:
    """Return the original committed result or raise a typed conflict.

    Implements 12.4: a repeated persistence request key may return the original
    result only when the canonical request is unchanged; any mismatch is a
    conflict and must never be treated as a fresh commit.
    """
    if stored.idempotency_key != request.idempotency_key:
        raise StorageConflictError("stored result belongs to a different idempotency key")
    if (
        stored.request_digest != request.request_digest
        or stored.owner_id != request.owner_id
        or stored.session_id != request.session_id
        or stored.run_id != request.run_id
        or stored.version != request.next_version
    ):
        raise IdempotencyConflictError(
            "idempotency key was reused with a different canonical request"
        )
    return stored.model_copy(update={"replayed": True})


class PersistenceCapabilities(BaseModel):
    """Negotiated backend surface from 12.1; every guarantee is explicit.

    Defaults are ``False`` so an adapter must opt in to each guarantee. Memory
    mode reports ``atomic_transitions=True`` with ``durable=False``; the two
    are separate conditions because consequential external writes require a
    verified durable journal, not merely an in-process lock.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    durable: bool = False
    atomic_transitions: bool = False
    durable_effect_journal: bool = False
    keyword_search: bool = False
    vector_search: bool = False
    distributed_leases: bool = False
    schema_version: int = Field(ge=0)

    @property
    def transitions_supported(self) -> bool:
        """Return whether atomic domain transitions and a known schema are present."""
        return (
            self.atomic_transitions
            and MIN_SUPPORTED_BACKEND_SCHEMA_VERSION
            <= self.schema_version
            <= SUPPORTED_BACKEND_SCHEMA_VERSION
        )

    def require_compatible_schema(self) -> None:
        """Raise unless the backend schema is neither expired nor unknown."""
        if self.schema_version < MIN_SUPPORTED_BACKEND_SCHEMA_VERSION:
            raise PersistenceSchemaError(
                "backend schema version is older than the supported minimum"
            )
        if self.schema_version > SUPPORTED_BACKEND_SCHEMA_VERSION:
            raise PersistenceSchemaError(
                "backend schema version is newer than this client supports"
            )

    def require_transition_support(self) -> None:
        """Raise unless this backend can commit atomic run-state transitions."""
        if not self.atomic_transitions:
            raise PersistenceCapabilityError("backend does not support atomic domain transitions")
        self.require_compatible_schema()


@runtime_checkable
class PersistenceTransitionPort(Protocol):
    """Async capability and transition boundary implemented by durable adapters.

    Adapters keep the existing :class:`yantra.storage.base.Storage` methods and
    add this narrow port. ``transition`` must validate the request against the
    authenticated principal, compare-and-set ``expected_version`` and
    ``current_state``, append ``event`` at the next unique sequence, store the
    optional checkpoint and the request digest in one transaction, and return
    the committed :class:`TransitionResult`.
    """

    async def capabilities(self) -> PersistenceCapabilities:
        """Report the guarantees and schema version this backend provides."""
        ...

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        """Commit one atomic transition or raise a typed conflict/schema error."""
        ...


__all__ = [
    "IdempotencyConflictError",
    "MIN_SUPPORTED_BACKEND_SCHEMA_VERSION",
    "PersistenceCapabilityError",
    "PersistenceCapabilities",
    "PersistenceSchemaError",
    "PersistenceTransitionError",
    "PersistenceTransitionPort",
    "SUPPORTED_BACKEND_SCHEMA_VERSION",
    "TRANSITION_REQUEST_SCHEMA_VERSION",
    "TransitionCheckpoint",
    "TransitionRequest",
    "TransitionResult",
    "decode_transition_request",
    "encode_transition_request",
    "resolve_idempotent_replay",
    "transition_request_digest",
]
