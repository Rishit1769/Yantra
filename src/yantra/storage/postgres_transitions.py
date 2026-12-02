"""Atomic transition port over the optional v1 persistence service.

This module is the small, typed bridge between the backend-neutral
:class:`yantra.storage.transitions.PersistenceTransitionPort` contract and the
optional Python wire client in :mod:`yantra.storage.postgres_client`. It adds no
route, no SQL, no migration and no engine: the TypeScript/Prisma service remains
the sole owner of PostgreSQL, and the default runtime never imports this module.

What the port guarantees, and what it does not
----------------------------------------------

* Owner and tenant always come from the host-supplied
  :class:`~yantra.core.identity.Principal` bound to the client. A request that
  does not bind that exact owner/tenant is refused before any network call.
* The backend is negotiated through the authenticated ``GET /v1/capabilities``
  route before any mutation. The route describes the guarantees the deployment
  actually implements — it is not a readiness probe — so a service that reports
  itself non-durable, non-atomic or on a schema this client does not know is
  refused *before* the write is sent and before a payload producer runs. There
  is no fallback and no silent downgrade.
* The request's run, session, current/next state, expected/next version, expected
  event cursor and event identity (id, sequence, type, occurred at) are sent
  unchanged. Nothing is shifted, synthesized or reinterpreted, and the returned
  result is re-verified against the request before it is mapped.
* The service's canonical request digest (dream_build.md 12.4) is computed by
  the service over the wire document. To make a changed canonical
  ``ExecutionEvent`` payload impossible to mistake for an identical replay, the
  event is referenced through a bounded payload reference that is bound to its
  canonical content: the default derivation is a SHA-256 content address over a
  versioned envelope containing the exact canonical event document, and an
  injected producer must preserve that binding. The port validates the produced
  reference's syntax and length and refuses an event it cannot represent.
* Outcomes are never guessed. A rejection the service reports is translated to
  a shared typed error; a time-out, transport failure or unusable reply raises
  :class:`PersistenceTransitionOutcomeUnknownError` carrying
  ``operation_may_have_committed`` so the caller reconciles by replaying the
  same idempotency key instead of duplicating work.

Deliberately out of scope: this is not a ``Storage`` implementation, does not
provide the durable effect journal, memory search or distributed leases, and
does not claim capability parity beyond the guarantees listed above
(dream_build.md 12.1, 12.9).

Run provisioning boundary
-------------------------

The service always creates a run together with its ``run.created`` admission
event at sequence 1 (``POST /v1/runs``). A shared local request may instead
begin with its first state event at sequence 1. Those are different durable
histories, so the port neither renumbers a local cursor nor fabricates an
admission event: a request whose ``expected_event_sequence`` is 1 is refused
locally. Provision the remote run through
:meth:`yantra.storage.postgres_client.PostgresServiceClient.create_run` and start
transitions at sequence 2 with the admission event already committed.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable
from datetime import UTC
from typing import Final, Protocol, cast
from uuid import UUID

from pydantic import JsonValue, ValidationError

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import ExecutionEvent
from yantra.core.identity import Principal
from yantra.core.serialization import CanonicalJSONError, canonical_json_digest
from yantra.storage.postgres_client import (
    PostgresAuthorizationError,
    PostgresClientError,
    PostgresConflictError,
    PostgresNotFoundError,
    PostgresProtocolError,
    PostgresRequestError,
    PostgresServerError,
    PostgresServiceClient,
    PostgresTimeoutError,
    PostgresTransportError,
    PostgresUnavailableError,
    ServiceTransitionResult,
    TransitionCheckpointReference,
)
from yantra.storage.transitions import (
    PersistenceCapabilities,
    PersistenceCapabilityError,
    PersistenceSchemaError,
    PersistenceTransitionError,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

# Domain separation for the content address of one canonical event document.
# It is intentionally distinct from the transition-request digest so an event
# reference can never be confused with a request digest.
EVENT_REFERENCE_SCHEMA_VERSION: Final = "yantra.persistence-event-reference.v1"
# The service's ``payloadRef`` bound is 512 characters; the opaque-reference
# grammar (``scheme:target``) is the same one used by the transition contract.
MAX_EVENT_REFERENCE_LENGTH: Final = 512
# The service reserves sequence 1 for the admission event of every run it
# creates, so a transition can never be the run's first event.
MINIMUM_TRANSITION_SEQUENCE: Final = 2

_OPAQUE_REFERENCE = re.compile(r"^[a-z][a-z0-9+.-]{0,31}:[A-Za-z0-9_.:/-]{1,479}$")


class PersistenceTransitionOutcomeUnknownError(PersistenceTransitionError):
    """The transition result was not confirmed; the write may have committed.

    Raised for a deadline, a transport failure after the request may have been
    transmitted, or a reply that could not be trusted. ``operation_may_have_committed``
    distinguishes "definitely did not commit" (for example a connect failure,
    which is ``False``) from "may be durable" (``True``). The caller must
    reconcile by replaying the same canonical request with the same idempotency
    key and must never mint a new key for the same logical action.
    """

    code = "persistence_transition_outcome_unknown"

    def __init__(self, message: str, *, operation_may_have_committed: bool) -> None:
        self.operation_may_have_committed = operation_may_have_committed
        # A mutation that may have committed is not safe to retry blindly.
        self.retryable = not operation_may_have_committed
        super().__init__(message)


class PersistenceBackendUnavailableError(PersistenceTransitionError):
    """The backend is unreachable, unavailable or not usable right now.

    The failure is a known non-commit: the request was rejected or never
    transmitted. Retrying later is safe, but silently continuing on another
    backend is not: this port offers no fallback and never downgrades.
    """

    code = "persistence_backend_unavailable"


class EventReferenceProducer(Protocol):
    """Host-supplied producer of the bounded event payload reference.

    The producer receives the full canonical :class:`ExecutionEvent` and returns
    a stable opaque locator for the stored payload. A custom producer is
    trusted host code responsible for persisting the referenced content. The
    port always adds the canonical event digest to the wire reference.
    """

    def __call__(self, event: ExecutionEvent) -> str | Awaitable[str]: ...


def canonical_event_document(event: ExecutionEvent) -> dict[str, JsonValue]:
    """Return the exact JSON document a reference must be bound to.

    The timestamp is normalized to UTC so the same instant produces the same
    document regardless of the original offset spelling, matching the
    request-digest normalization in :mod:`yantra.storage.transitions`.
    """
    document = cast("dict[str, JsonValue]", event.model_dump(mode="json"))
    document["occurred_at"] = event.occurred_at.astimezone(UTC).isoformat()
    return document


def canonical_event_reference(event: ExecutionEvent) -> str:
    """Return a content-addressed reference to the canonical event document.

    The default derivation is ``event:sha256:<hex>``: a digest of a versioned
    envelope containing the exact canonical payload. It is not a storage pointer
    by itself; a host that must retrieve the payload later should stage the
    document and inject a producer that returns that store's reference instead.
    Either way a changed event payload yields a different reference, so the
    service cannot treat it as an identical replay.
    """
    try:
        digest = canonical_json_digest(
            {"event": canonical_event_document(event)},
            schema_version=EVENT_REFERENCE_SCHEMA_VERSION,
        )
    except CanonicalJSONError:
        raise PersistenceTransitionError(
            "event payload cannot be represented as a bounded reference"
        ) from None
    return f"event:sha256:{digest}"


def _validate_event_reference(reference: object) -> str:
    if (
        not isinstance(reference, str)
        or len(reference) > MAX_EVENT_REFERENCE_LENGTH
        or _OPAQUE_REFERENCE.fullmatch(reference) is None
    ):
        raise PersistenceTransitionError(
            "event reference producer returned an unsupported reference"
        )
    return reference


class PostgresTransitionPort:
    """Atomic transition port over one authenticated persistence-service client.

    The port is bound to the client's trusted :class:`Principal`; it never
    accepts identity from the transition request. Every transition negotiates
    the authenticated ``GET /v1/capabilities`` advertisement before sending the
    mutation, because the service is the authority on the guarantees and schema
    it actually implements and a stale assumption must not silently commit
    against an unexpected version.

    The port is not a ``Storage`` adapter and reports the effect journal,
    keyword/vector search and leases exactly as the service does, which for this
    deployment is ``False``. Exact committed checkpoints can be read back as
    typed safe boundaries with :meth:`read_checkpoint`.
    """

    def __init__(
        self,
        client: PostgresServiceClient,
        *,
        event_reference_producer: EventReferenceProducer | None = None,
    ) -> None:
        if event_reference_producer is not None and not callable(event_reference_producer):
            raise ValueError("event_reference_producer must be callable")
        self._client = client
        self._principal: Principal = client.principal
        self._event_reference_producer = event_reference_producer

    @property
    def base_url(self) -> str:
        """Return the validated service origin this port talks to."""
        return self._client.base_url

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every transition is bound to."""
        return self._principal

    def __repr__(self) -> str:
        # The client repr already omits credentials and tokens.
        return f"PostgresTransitionPort(base_url={self._client.base_url!r})"

    async def capabilities(self) -> PersistenceCapabilities:
        """Negotiate the guarantees this service-backed port actually provides.

        Reads the **authenticated** ``GET /v1/capabilities`` route, which
        advertises implemented behaviour rather than readiness (``/v1/health``
        remains the liveness probe). The deployment must report durability and
        atomicity. This adapter advertises only guarantees it can carry through
        the shared transition contract.

        The advertised schema version is the service's negotiated persistence
        schema. An unreadable or contract-violating advertisement raises
        :class:`~yantra.storage.transitions.PersistenceSchemaError`; a rejected
        workload identity or scope raises
        :class:`~yantra.storage.transitions.PersistenceTransitionError`; an
        unreachable or unavailable backend raises
        :class:`PersistenceBackendUnavailableError`; a report that is readable
        but not durable or not atomic raises
        :class:`~yantra.storage.transitions.PersistenceCapabilityError`.
        """
        try:
            reported = await self._client.get_capabilities()
        except PostgresProtocolError:
            # A malformed, wrongly-versioned or non-conforming advertisement is
            # an unknown schema we must not commit against.
            raise PersistenceSchemaError(
                "persistence service did not report supported capabilities"
            ) from None
        except PostgresAuthorizationError:
            raise PersistenceTransitionError(
                "persistence backend rejected the workload identity or scope"
            ) from None
        except PostgresClientError:
            raise PersistenceBackendUnavailableError(
                "persistence backend capability negotiation failed"
            ) from None

        capabilities = PersistenceCapabilities(
            durable=reported.durable,
            atomic_transitions=reported.atomic_transitions,
            durable_effect_journal=False,
            keyword_search=False,
            vector_search=False,
            distributed_leases=False,
            schema_version=reported.schema_version,
        )
        self._require_transition_guarantees(capabilities)
        return capabilities

    async def read_checkpoint(self, run_id: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        """Read one exact committed safe boundary as a typed checkpoint.

        The read is scoped by the authenticated principal, the requested run and
        the requested checkpoint; the service returns the same 404 for an
        absent, foreign or differently-owned boundary, which surfaces as the
        shared :class:`~yantra.core.errors.RecordNotFoundError`. A reply that
        does not describe exactly the requested run/checkpoint, or whose
        boundary cannot be represented as a
        :class:`~yantra.storage.transitions.TransitionCheckpoint`, raises
        :class:`~yantra.storage.transitions.PersistenceSchemaError` rather than
        a plausible-looking boundary. An unavailable backend raises
        :class:`PersistenceBackendUnavailableError`; this is a read, so no
        outcome is ambiguous.
        """
        # Annotated as UUID, still checked defensively: an untyped caller must
        # not be able to put an arbitrary string into the fixed route.
        if not isinstance(cast("object", run_id), UUID) or not isinstance(
            cast("object", checkpoint_id), UUID
        ):
            raise PersistenceTransitionError("checkpoint identifiers must be UUIDs")
        try:
            remote = await self._client.get_checkpoint(run_id, checkpoint_id)
        except PostgresNotFoundError:
            raise RecordNotFoundError("persistence checkpoint was not found") from None
        except PostgresAuthorizationError:
            raise PersistenceTransitionError(
                "persistence backend rejected the workload identity or scope"
            ) from None
        except PostgresRequestError:
            raise PersistenceTransitionError(
                "persistence backend rejected the checkpoint request"
            ) from None
        except PostgresProtocolError:
            raise PersistenceSchemaError(
                "persistence checkpoint did not match the v1 contract"
            ) from None
        except PostgresClientError:
            raise PersistenceBackendUnavailableError(
                "persistence backend checkpoint read failed"
            ) from None

        try:
            return TransitionCheckpoint(
                checkpoint_id=remote.checkpoint_id,
                run_id=remote.run_id,
                state_version=remote.state_version,
                event_cursor=remote.event_cursor,
                digest=remote.digest,
                state_ref=remote.state_ref,
            )
        except ValidationError:
            raise PersistenceSchemaError(
                "persistence checkpoint is not a representable safe boundary"
            ) from None

    @staticmethod
    def _require_transition_guarantees(capabilities: PersistenceCapabilities) -> None:
        """Refuse a readable capability report that cannot back a transition."""
        if not capabilities.durable:
            raise PersistenceCapabilityError(
                "backend does not report durable persistence for admitted transitions"
            )
        capabilities.require_transition_support()

    async def transition(self, request: TransitionRequest) -> TransitionResult:
        """Commit one atomic transition through the service or raise typed.

        Sent unchanged: the authenticated owner/tenant, run/session, current and
        next state, expected and next version, expected event cursor, event
        identity and the optional checkpoint. The service performs the
        compare-and-set and stores the ordered event plus receipt; the returned
        result is verified field by field before it is mapped to a
        :class:`TransitionResult`.

        Raises the shared :class:`~yantra.core.errors.RecordNotFoundError` and
        :class:`~yantra.core.errors.StorageConflictError` for a missing run and a
        stale version/cursor or reused idempotency key, a
        :class:`PersistenceTransitionError` for a request this boundary refuses
        or the service rejects as invalid, and
        :class:`PersistenceTransitionOutcomeUnknownError` when the outcome
        cannot be confirmed.
        """
        request.require_principal(self._principal)
        if request.expected_event_sequence < MINIMUM_TRANSITION_SEQUENCE:
            raise PersistenceTransitionError(
                "the persistence service reserves event sequence 1 for the run-created "
                "admission event; provision the run through create_run and start "
                "transitions at sequence 2"
            )

        # Negotiate the backend guarantees before admitting the mutation and
        # before any trusted payload producer runs, so a service that reports
        # itself non-durable, non-atomic or on an unknown schema is refused
        # instead of being written to and discovered later.
        await self.capabilities()
        payload_ref = await self._event_reference(request.event)

        checkpoint = None
        if request.checkpoint is not None:
            checkpoint = TransitionCheckpointReference(
                checkpoint_id=request.checkpoint.checkpoint_id,
                run_id=request.checkpoint.run_id,
                state_version=request.checkpoint.state_version,
                event_cursor=request.checkpoint.event_cursor,
                digest=request.checkpoint.digest,
                state_ref=request.checkpoint.state_ref,
            )

        try:
            remote = await self._client.transition_run(
                request.run_id,
                current_state=request.current_state,
                next_state=request.next_state,
                expected_version=request.expected_version,
                next_version=request.next_version,
                expected_event_sequence=request.expected_event_sequence,
                event_id=request.event.event_id,
                event_type=request.event.event_type,
                occurred_at=request.event.occurred_at,
                payload_ref=payload_ref,
                idempotency_key=request.idempotency_key,
                session_id=request.session_id,
                checkpoint=checkpoint,
            )
        except PostgresNotFoundError:
            raise RecordNotFoundError("persistence run was not found") from None
        except PostgresConflictError:
            # The service reports a stale version, a stale event cursor and a
            # reused idempotency key as one redacted 409, so the port cannot
            # claim the more specific IdempotencyConflictError.
            raise StorageConflictError(
                "persistence transition conflicted with committed state or a reused idempotency key"
            ) from None
        except PostgresAuthorizationError:
            raise PersistenceTransitionError(
                "persistence backend rejected the workload identity or scope"
            ) from None
        except PostgresRequestError:
            raise PersistenceTransitionError(
                "persistence backend rejected the transition request"
            ) from None
        except PostgresUnavailableError:
            raise PersistenceBackendUnavailableError("persistence backend is unavailable") from None
        except (PostgresTimeoutError, PostgresTransportError, PostgresProtocolError) as exc:
            raise PersistenceTransitionOutcomeUnknownError(
                "persistence transition result was not confirmed",
                operation_may_have_committed=exc.operation_may_have_committed,
            ) from None
        except PostgresServerError:
            # A 5xx normally means the transaction rolled back, but a response
            # failure after the commit point cannot be excluded, so the outcome
            # stays explicitly uncertain.
            raise PersistenceTransitionOutcomeUnknownError(
                "persistence backend reported an internal failure during the transition",
                operation_may_have_committed=True,
            ) from None
        except PostgresClientError:
            raise PersistenceTransitionError("persistence transition client failed") from None

        return self._verified_result(request, remote)

    # -- internals ------------------------------------------------------

    async def _event_reference(self, event: ExecutionEvent) -> str:
        canonical_reference = canonical_event_reference(event)
        if self._event_reference_producer is None:
            return canonical_reference
        try:
            produced = self._event_reference_producer(event)
            if inspect.isawaitable(produced):
                produced = await produced
        except PersistenceTransitionError:
            raise
        except Exception:
            raise PersistenceTransitionError("trusted event reference producer failed") from None
        locator = _validate_event_reference(produced)
        return _validate_event_reference(f"{canonical_reference}:{locator}")

    @staticmethod
    def _verified_result(
        request: TransitionRequest,
        remote: ServiceTransitionResult,
    ) -> TransitionResult:
        """Return the mapped result only when it describes this exact commit."""
        expected_checkpoint = (
            None if request.checkpoint is None else request.checkpoint.checkpoint_id
        )
        if (
            remote.run_id != request.run_id
            or remote.session_id != request.session_id
            or remote.state != request.next_state
            or remote.version != request.next_version
            or remote.event_sequence != request.expected_event_sequence
            or remote.checkpoint_id != expected_checkpoint
            or remote.idempotency_key != request.idempotency_key
        ):
            raise PersistenceTransitionOutcomeUnknownError(
                "persistence service returned a result that does not describe the "
                "requested transition",
                operation_may_have_committed=True,
            )
        return TransitionResult.from_request(
            request,
            replayed=remote.replayed,
            committed_at=remote.committed_at,
        )


__all__ = [
    "EVENT_REFERENCE_SCHEMA_VERSION",
    "EventReferenceProducer",
    "MAX_EVENT_REFERENCE_LENGTH",
    "MINIMUM_TRANSITION_SEQUENCE",
    "PersistenceBackendUnavailableError",
    "PersistenceTransitionOutcomeUnknownError",
    "PostgresTransitionPort",
    "canonical_event_document",
    "canonical_event_reference",
]
