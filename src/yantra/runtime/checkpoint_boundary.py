"""Host-only boundary between canonical retained metadata and one commit.

Implements the storage-facing half of dream_build.md 3.2, 12.4-12.5 and 13.1:

* :meth:`SafeCheckpointBoundary.bind_transition` attaches a canonical
  :class:`~yantra.runtime.recovery.RetainedCheckpoint` to the exact
  :class:`~yantra.storage.transitions.TransitionRequest` it describes, after
  verifying the trusted principal, the session/run/state/version/cursor
  binding, the stable protected state locator, the metadata digest and the
  explicit safe-boundary facts the host reports. It performs no I/O;
* :meth:`SafeCheckpointBoundary.commit` binds and then commits through the
  existing :class:`~yantra.storage.transitions.PersistenceTransitionPort`, so
  the checkpoint, its event, the compare-and-set on the run version and the
  idempotency receipt land in one backend transaction;
* :meth:`SafeCheckpointBoundary.reload` re-reads one committed checkpoint
  through the existing principal-bound ``get_checkpoint`` lookup and an
  injected trusted protected-evidence reader, then validates the digest, the
  state locator and every scope and boundary field before returning metadata.
  Missing, foreign, malformed, corrupt or mismatched evidence fails closed.

The module reuses the canonical ``RetainedCheckpoint`` contract and the
storage invariants; it adds no fallback and no second encoding. It never
accepts message content, tool arguments, model streams or provider payloads,
and nothing here authorizes execution: a reload returns opaque retained
metadata only, and recovery that would reopen a prior run stays in
:mod:`yantra.runtime.recovery`, which always proposes a new linked run.

See ``docs/architecture/safe-checkpoint-boundary.md`` for the public contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Protocol, cast, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from yantra.core.errors import StorageError
from yantra.core.identity import Principal
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_digest,
    canonical_json_loads,
)
from yantra.core.states import RunState
from yantra.runtime.recovery import (
    SAFE_CHECKPOINT_SCHEMA_VERSION,
    OpaqueReference,
    RetainedCheckpoint,
    Sha256Digest,
)
from yantra.storage.transitions import (
    PersistenceTransitionPort,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

if TYPE_CHECKING:
    from yantra.runtime.host import LocalHost

_MAX_SIGNED_64: Final = 2**63 - 1


class CheckpointBoundaryError(StorageError):
    """A safe-checkpoint boundary operation was refused or could not verify."""

    code = "checkpoint_boundary_error"


class CheckpointScopeDeniedError(CheckpointBoundaryError):
    """The request, checkpoint or retained metadata belongs to another scope."""

    code = "checkpoint_scope_denied"


class CheckpointBoundaryMismatchError(CheckpointBoundaryError):
    """The checkpoint does not describe the exact transition or expectation."""

    code = "checkpoint_boundary_mismatch"


class CheckpointEvidenceError(CheckpointBoundaryError):
    """Retained evidence is missing, malformed, corrupt or not canonical."""

    code = "checkpoint_evidence_invalid"


class CheckpointUnsafeBoundaryError(CheckpointBoundaryError):
    """The boundary is not a safe point: in flight, partial or uncommitted."""

    code = "checkpoint_unsafe_boundary"


class SafeBoundaryExpectation(BaseModel):
    """Exact identity, boundary and digest a caller expects to bind or reload.

    Every field is copied from committed facts, never from model output or
    caller-chosen configuration. ``state_ref`` is required: a safe boundary
    must name the protected state it resumes from, and the reference is opaque
    and scheme-prefixed so it can never be a filesystem path or provider URL.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_id: UUID
    session_id: UUID
    run_id: UUID
    state: RunState
    state_version: int = Field(strict=True, ge=1, le=_MAX_SIGNED_64)
    event_cursor: int = Field(strict=True, ge=1, le=_MAX_SIGNED_64)
    state_ref: OpaqueReference
    metadata_digest: Sha256Digest

    @classmethod
    def from_retained(cls, retained: RetainedCheckpoint) -> SafeBoundaryExpectation:
        """Project the expectation from canonical retained metadata.

        Raises :class:`CheckpointUnsafeBoundaryError` when the metadata has no
        stable protected state locator, because such a reference cannot be
        reloaded exactly.
        """
        if retained.state_ref is None:
            raise CheckpointUnsafeBoundaryError(
                "a safe boundary requires a stable protected state locator"
            )
        return cls(
            checkpoint_id=retained.checkpoint_id,
            session_id=retained.session_id,
            run_id=retained.run_id,
            state=retained.state,
            state_version=retained.state_version,
            event_cursor=retained.event_cursor,
            state_ref=retained.state_ref,
            metadata_digest=retained.metadata_digest,
        )


class SafeBoundaryFacts(BaseModel):
    """Explicit host observations about one candidate safe boundary.

    These are reported facts, not assertions of compliance: ``bind_transition``
    evaluates them and refuses any boundary that reports an in-flight external
    attempt, an open model stream or protected state that was not committed
    first. A checkpoint is a boundary *between* steps, so a ``running`` state is
    acceptable only when these facts say the step is not mid-flight.

    The model deliberately has no field for message content, stream buffers,
    tool arguments, credentials or provider payloads.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    expectation: SafeBoundaryExpectation
    protected_state_committed: bool = Field(strict=True)
    pending_external_attempts: int = Field(strict=True, ge=0, le=_MAX_SIGNED_64)
    model_stream_open: bool = Field(strict=True)


@runtime_checkable
class ProtectedRetainedEvidenceReader(Protocol):
    """Trusted host reader for the canonical metadata bytes of one checkpoint.

    The host injects this seam; it is never reachable from model or transport
    configuration. ``read_retained_metadata`` must return the canonical JSON
    document committed for ``checkpoint_id`` at ``state_ref``, or raise when it
    is absent. The boundary accepts a bounded JSON object that validates as
    :class:`~yantra.runtime.recovery.RetainedCheckpoint`.
    """

    async def read_retained_metadata(self, *, checkpoint_id: UUID, state_ref: str) -> str | bytes:
        """Return the committed canonical metadata document or raise."""
        ...


@runtime_checkable
class CheckpointStoragePort(PersistenceTransitionPort, Protocol):
    """The narrow storage surface a safe boundary needs.

    Both local adapters already implement it: the shared transition port plus
    the principal-bound committed-checkpoint lookup.
    """

    async def get_checkpoint(self, session_id: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        """Return a committed checkpoint for a session owned by the principal."""
        ...


class SafeCheckpointBoundary:
    """One principal-bound host seam for attaching and reloading checkpoints.

    Construct through :meth:`from_host`; the principal, storage port and
    evidence reader are fixed once and never accepted per operation.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        storage: CheckpointStoragePort,
        reader: ProtectedRetainedEvidenceReader,
    ) -> None:
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointBoundaryError("a safe boundary requires a trusted principal")
        if not isinstance(storage, CheckpointStoragePort):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointBoundaryError(
                "storage cannot read committed checkpoints or commit transitions"
            )
        if not isinstance(reader, ProtectedRetainedEvidenceReader):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointBoundaryError(
                "a safe boundary requires a trusted retained-evidence reader"
            )
        self._principal = principal
        self._storage = storage
        self._reader = reader

    @classmethod
    def from_host(
        cls, host: LocalHost, *, reader: ProtectedRetainedEvidenceReader
    ) -> SafeCheckpointBoundary:
        """Bind this seam to an open :class:`~yantra.runtime.host.LocalHost`."""
        storage = host.storage
        if not isinstance(storage, CheckpointStoragePort):
            raise CheckpointBoundaryError("host storage cannot read committed checkpoints")
        return cls(principal=host.principal, storage=storage, reader=reader)

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every operation is bound to."""
        return self._principal

    def bind_transition(
        self,
        request: TransitionRequest,
        *,
        retained: RetainedCheckpoint,
        facts: SafeBoundaryFacts,
    ) -> TransitionRequest:
        """Attach the retained checkpoint to the exact transition it describes.

        Evaluation order: principal binding, retained and request scope,
        state/version/cursor binding, expectation (identity, locator and
        metadata digest), safe-boundary facts, and finally refusal to replace a
        checkpoint the request already carries. The returned request is
        re-validated through :class:`TransitionRequest`, so the existing
        structural and checkpoint invariants still apply.
        """
        self._require_request_scope(request)
        self._require_retained_scope(retained, request)
        self._require_boundary_identity(retained, request)

        expected = SafeBoundaryExpectation.from_retained(retained)
        if facts.expectation != expected:
            raise CheckpointBoundaryMismatchError(
                "reported boundary facts do not describe the retained checkpoint"
            )
        self._require_safe_facts(facts)

        if request.checkpoint is not None:
            raise CheckpointBoundaryMismatchError(
                "transition already carries a checkpoint; it is never replaced"
            )

        checkpoint = TransitionCheckpoint(
            checkpoint_id=retained.checkpoint_id,
            run_id=request.run_id,
            state_version=request.next_version,
            event_cursor=request.expected_event_sequence,
            digest=retained.metadata_digest,
            state_ref=retained.state_ref,
        )
        return _revalidated_request(request, checkpoint)

    async def commit(
        self,
        request: TransitionRequest,
        *,
        retained: RetainedCheckpoint,
        facts: SafeBoundaryFacts,
    ) -> TransitionResult:
        """Bind the checkpoint to the transition and commit it atomically.

        The adapter's single transaction covers the run-version compare-and-set,
        the ordered event, the checkpoint row and the idempotency receipt, so a
        refused or conflicting commit leaves no checkpoint behind.
        """
        bound = self.bind_transition(request, retained=retained, facts=facts)
        return await self._storage.transition(bound)

    async def reload(self, expectation: SafeBoundaryExpectation) -> RetainedCheckpoint:
        """Return exact authorized retained metadata for one committed checkpoint.

        The persisted row is read through the principal-bound lookup, so a
        missing or foreign checkpoint raises the adapter's
        :class:`~yantra.core.errors.RecordNotFoundError` unchanged. Evidence is
        then read through the injected trusted reader and validated for
        canonical form, digest, scope, locator and every boundary field. This
        method writes nothing and grants no execution authority.
        """
        checkpoint = await self._storage.get_checkpoint(
            expectation.session_id, expectation.checkpoint_id
        )
        _require_persisted_expectation(checkpoint, expectation)

        document = await self._read_canonical_metadata(expectation, checkpoint)
        retained = _decode_retained(document, checkpoint)
        self._require_loaded_scope(retained, expectation)
        _require_loaded_boundary(retained, expectation)
        return retained

    # -- binding checks ----------------------------------------------------

    def _require_request_scope(self, request: TransitionRequest) -> None:
        if (request.owner_id, request.tenant_id) != (
            self._principal.owner_id,
            self._principal.tenant_id,
        ):
            raise CheckpointScopeDeniedError(
                "transition request does not bind the authenticated principal"
            )

    def _require_retained_scope(
        self, retained: RetainedCheckpoint, request: TransitionRequest
    ) -> None:
        if (retained.owner_id, retained.tenant_id) != (
            self._principal.owner_id,
            self._principal.tenant_id,
        ):
            raise CheckpointScopeDeniedError(
                "retained checkpoint does not belong to the authenticated principal"
            )
        if retained.session_id != request.session_id:
            raise CheckpointScopeDeniedError("retained checkpoint belongs to a different session")
        if retained.run_id != request.run_id:
            raise CheckpointScopeDeniedError("retained checkpoint belongs to a different run")

    def _require_boundary_identity(
        self, retained: RetainedCheckpoint, request: TransitionRequest
    ) -> None:
        if retained.state != request.next_state:
            raise CheckpointBoundaryMismatchError(
                "retained checkpoint state does not match the committed state"
            )
        if retained.state_version != request.next_version:
            raise CheckpointBoundaryMismatchError(
                "retained checkpoint state version does not match the committed version"
            )
        if retained.event_cursor != request.expected_event_sequence:
            raise CheckpointBoundaryMismatchError(
                "retained checkpoint cursor does not match the committed event"
            )

    def _require_safe_facts(self, facts: SafeBoundaryFacts) -> None:
        if not facts.protected_state_committed:
            raise CheckpointUnsafeBoundaryError(
                "protected state was not committed before the checkpoint reference"
            )
        if facts.pending_external_attempts != 0:
            raise CheckpointUnsafeBoundaryError(
                "an external attempt is still in flight at the checkpoint boundary"
            )
        if facts.model_stream_open:
            raise CheckpointUnsafeBoundaryError(
                "a model stream is still open at the checkpoint boundary"
            )

    # -- reload checks -----------------------------------------------------

    def _require_loaded_scope(
        self, retained: RetainedCheckpoint, expectation: SafeBoundaryExpectation
    ) -> None:
        if (retained.owner_id, retained.tenant_id) != (
            self._principal.owner_id,
            self._principal.tenant_id,
        ):
            raise CheckpointScopeDeniedError("retained metadata belongs to a different principal")
        if retained.session_id != expectation.session_id:
            raise CheckpointScopeDeniedError("retained metadata belongs to a different session")
        if retained.run_id != expectation.run_id:
            raise CheckpointScopeDeniedError("retained metadata belongs to a different run")
        if retained.checkpoint_id != expectation.checkpoint_id:
            raise CheckpointScopeDeniedError(
                "retained metadata has a different checkpoint identifier"
            )

    async def _read_canonical_metadata(
        self,
        expectation: SafeBoundaryExpectation,
        checkpoint: TransitionCheckpoint,
    ) -> dict[str, JsonValue]:
        try:
            raw = cast(
                object,
                await self._reader.read_retained_metadata(
                    checkpoint_id=expectation.checkpoint_id,
                    state_ref=expectation.state_ref,
                ),
            )
        except CheckpointBoundaryError:
            raise
        except Exception:
            # A missing or unreadable protected object is a closed failure, not
            # an empty checkpoint. Cancellation is a BaseException and passes.
            raise CheckpointEvidenceError("retained checkpoint metadata is unavailable") from None

        if not isinstance(raw, (str, bytes)) or not raw:
            raise CheckpointEvidenceError("retained checkpoint metadata is missing")

        try:
            document = canonical_json_loads(raw)
            if not isinstance(document, dict):
                raise CheckpointEvidenceError("retained checkpoint metadata is not a JSON object")
            digest = canonical_json_digest(document, schema_version=SAFE_CHECKPOINT_SCHEMA_VERSION)
        except CanonicalJSONError:
            raise CheckpointEvidenceError("retained checkpoint metadata is malformed") from None

        if digest != checkpoint.digest:
            raise CheckpointEvidenceError(
                "retained checkpoint metadata does not match the committed digest"
            )
        return document


def _revalidated_request(
    request: TransitionRequest, checkpoint: TransitionCheckpoint
) -> TransitionRequest:
    """Rebuild the request with the checkpoint, re-running every invariant."""
    document = request.model_dump(mode="python")
    document["checkpoint"] = checkpoint.model_dump(mode="python")
    try:
        return TransitionRequest.model_validate(document)
    except ValidationError:
        raise CheckpointBoundaryMismatchError(
            "checkpoint does not describe the exact transition"
        ) from None


def _require_persisted_expectation(
    checkpoint: TransitionCheckpoint, expectation: SafeBoundaryExpectation
) -> None:
    if (
        checkpoint.checkpoint_id != expectation.checkpoint_id
        or checkpoint.run_id != expectation.run_id
        or checkpoint.state_version != expectation.state_version
        or checkpoint.event_cursor != expectation.event_cursor
        or checkpoint.state_ref != expectation.state_ref
        or checkpoint.digest != expectation.metadata_digest
    ):
        raise CheckpointBoundaryMismatchError(
            "committed checkpoint does not match the requested expectation"
        )


def _decode_retained(
    document: dict[str, JsonValue], checkpoint: TransitionCheckpoint
) -> RetainedCheckpoint:
    try:
        retained = RetainedCheckpoint.model_validate(document)
    except ValidationError:
        raise CheckpointEvidenceError("retained checkpoint metadata is malformed") from None
    if retained.metadata_digest != checkpoint.digest:
        raise CheckpointEvidenceError(
            "retained metadata digest does not cover the committed checkpoint"
        )
    return retained


def _require_loaded_boundary(
    retained: RetainedCheckpoint, expectation: SafeBoundaryExpectation
) -> None:
    if retained.state != expectation.state:
        raise CheckpointBoundaryMismatchError(
            "retained metadata state does not match the committed boundary"
        )
    if retained.state_version != expectation.state_version:
        raise CheckpointBoundaryMismatchError(
            "retained metadata state version does not match the committed boundary"
        )
    if retained.event_cursor != expectation.event_cursor:
        raise CheckpointBoundaryMismatchError(
            "retained metadata cursor does not match the committed boundary"
        )
    if retained.state_ref != expectation.state_ref:
        raise CheckpointBoundaryMismatchError(
            "retained metadata state locator does not match the committed boundary"
        )


__all__ = [
    "CheckpointBoundaryError",
    "CheckpointBoundaryMismatchError",
    "CheckpointEvidenceError",
    "CheckpointScopeDeniedError",
    "CheckpointStoragePort",
    "CheckpointUnsafeBoundaryError",
    "ProtectedRetainedEvidenceReader",
    "SafeBoundaryExpectation",
    "SafeBoundaryFacts",
    "SafeCheckpointBoundary",
]
