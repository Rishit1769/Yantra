"""Opt-in local checkpoint write and reload at one settled engine boundary.

Implements the runtime half of dream_build.md 13.1 and acceptance condition
13.3.1 ("recovery resumes from a committed checkpoint, not a partial stream")
for the ordinary local engine loop:

* :class:`LocalCheckpointStore` persists one canonical
  :class:`~yantra.runtime.recovery.RetainedCheckpoint` document through the
  host-bound, principal-scoped protected artifact writer and reads it back
  through the identical scoped store under a live read lease. The locator is
  an opaque ``artifact:<uuid>`` reference chosen before publication, so the
  metadata digest never has to cover a document that contains itself.
* :class:`LocalCheckpointRuntime` composes that store with the committed
  :class:`~yantra.runtime.checkpoint_boundary.SafeCheckpointBoundary`. It
  attaches a retained checkpoint to the exact transition the engine is about
  to commit, and reloads only exact committed checkpoint evidence.
* The engine decides that a boundary is settled (no pending invocation, model
  stream or open effect) and passes the observation in; no callback can claim
  an unsafe boundary is safe. :class:`LocalCheckpointRuntime.attach` refuses a
  non-zero pending-attempt count or an open stream before it writes anything.

Nothing here stores model messages, tool arguments, credentials, provider
payloads or raw outputs: ``RetainedCheckpoint`` has no field for them. Nothing
here authorizes execution either; recovery that would reopen a prior run stays
in :mod:`yantra.runtime.recovery`, which always proposes a new linked run with
its own allocation. A failed write, an exhausted budget or a refused boundary
leaves the run on its ordinary path and exposes no committed checkpoint.

See ``docs/architecture/checkpoint-runtime.md`` for the public contract.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta
from typing import Final
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from yantra.core.errors import StorageError
from yantra.core.identity import BoundedIdentifier, Principal
from yantra.core.lineage import Classification, Lineage, SourceKind
from yantra.core.serialization import (
    CanonicalJSONError,
    canonical_json_dumps,
    canonical_json_loads,
)
from yantra.core.states import RunState, is_terminal_state
from yantra.runtime.checkpoint_boundary import (
    CheckpointBoundaryError,
    CheckpointStoragePort,
    CheckpointUnsafeBoundaryError,
    SafeBoundaryExpectation,
    SafeBoundaryFacts,
    SafeCheckpointBoundary,
)
from yantra.runtime.recovery import (
    SAFE_CHECKPOINT_SCHEMA_VERSION,
    BudgetEnvelope,
    RetainedCheckpoint,
    Sha256Digest,
)
from yantra.storage.artifact_bytes import ArtifactByteReader
from yantra.storage.artifact_metadata import ArtifactMetadataRecord
from yantra.storage.artifact_read import (
    ArtifactAccessTerms,
    ArtifactAuthoritySampler,
    ArtifactReadRequest,
    ArtifactReadResult,
)
from yantra.storage.sqlite_artifacts import SQLiteArtifactStore
from yantra.storage.transitions import (
    TransitionCheckpoint,
    TransitionRequest,
)

# Scheme of the opaque protected-state locator stored in retained metadata.
CHECKPOINT_REF_SCHEME: Final = "artifact"
# Purpose/destination a checkpoint artifact is retained under. Read terms must
# name exactly these, so a checkpoint can never borrow another artifact's grant.
CHECKPOINT_PURPOSE: Final = "checkpoint.retain"
CHECKPOINT_DESTINATION: Final = "local"
CHECKPOINT_SOURCE_REF: Final = "safe-checkpoint"
CHECKPOINT_SOURCE_VERSION: Final = "v1"
# Canonical retained metadata is bounded well below the canonical JSON limit;
# the artifact read request states the same bound explicitly.
MAX_CHECKPOINT_METADATA_BYTES: Final = 262_144
DEFAULT_CHECKPOINT_LEASE_SECONDS: Final = 30.0


class CheckpointRuntimeError(StorageError):
    """A local checkpoint operation was refused or could not verify."""

    code = "checkpoint_runtime_error"


class CheckpointRuntimeUnavailableError(CheckpointRuntimeError):
    """The host did not compose a usable protected checkpoint store."""

    code = "checkpoint_runtime_unavailable"


class CheckpointRetention(BaseModel):
    """Host-provided identity a retained checkpoint is bound to.

    Every field is copied from host configuration or committed facts. None of
    them is reachable from model output, tool arguments or transport settings.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: UUID
    definition_id: BoundedIdentifier
    definition_digest: Sha256Digest
    policy_ref: BoundedIdentifier
    policy_digest: Sha256Digest
    authority_epoch: int = Field(strict=True, ge=0, le=2**63 - 1)


class CheckpointBoundaryObservation(BaseModel):
    """Settled-boundary facts the engine reports for one candidate checkpoint.

    The engine derives these from its own live loop state. A ``running`` or
    ``waiting`` state is a boundary *between* steps; a pending external attempt
    or an open model stream is not. The model has no field for content.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    pending_external_attempts: int = Field(strict=True, ge=0, le=2**63 - 1)
    model_stream_open: bool = Field(strict=True)
    remaining_budget: BudgetEnvelope = Field(default_factory=BudgetEnvelope)

    @property
    def is_settled(self) -> bool:
        """Whether this observation describes a boundary between steps."""
        return self.pending_external_attempts == 0 and not self.model_stream_open


def checkpoint_state_ref(artifact_id: UUID) -> str:
    """Return the opaque protected-state locator for one artifact identifier.

    The locator names the artifact, never a path or provider URL, and is fixed
    before the document is encoded so the digest covers the locator rather than
    the locator depending on the digest.
    """
    return f"{CHECKPOINT_REF_SCHEME}:{artifact_id}"


def _artifact_id_from_ref(state_ref: str) -> UUID:
    """Return the artifact identifier a checkpoint locator names."""
    scheme, _, value = state_ref.partition(":")
    if scheme != CHECKPOINT_REF_SCHEME or not value:
        raise CheckpointRuntimeError("checkpoint locator is not a protected artifact reference")
    try:
        return UUID(value)
    except ValueError:
        raise CheckpointRuntimeError(
            "checkpoint locator is not a protected artifact reference"
        ) from None


class LocalCheckpointStore:
    """Principal-bound protected writer and reader for retained metadata.

    The writer and the verified-read surface both come from the same
    host-bound SQLite artifact store, so a checkpoint is written and read under
    one owner/tenant scope, one immutable artifact root and one trusted clock.
    The reader is owned by this store and closed by :meth:`aclose`.
    """

    def __init__(
        self,
        artifacts: SQLiteArtifactStore,
        *,
        reader: ArtifactByteReader,
        sampler: ArtifactAuthoritySampler,
        access: ArtifactAccessTerms,
        lease_lifetime: timedelta = timedelta(seconds=DEFAULT_CHECKPOINT_LEASE_SECONDS),
        max_bytes: int = MAX_CHECKPOINT_METADATA_BYTES,
    ) -> None:
        if not isinstance(artifacts, SQLiteArtifactStore):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError(
                "checkpoints require a principal-bound protected artifact store"
            )
        if not isinstance(reader, ArtifactByteReader):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError(
                "checkpoints require a host-bound protected artifact reader"
            )
        if not isinstance(access, ArtifactAccessTerms):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError("checkpoints require pinned access terms")
        if access.purpose != CHECKPOINT_PURPOSE or access.destination != CHECKPOINT_DESTINATION:
            raise CheckpointRuntimeUnavailableError(
                "checkpoint access terms must name the checkpoint purpose and destination"
            )
        if not 1 <= max_bytes <= MAX_CHECKPOINT_METADATA_BYTES:
            raise CheckpointRuntimeUnavailableError("checkpoint metadata bound is out of range")
        if lease_lifetime.total_seconds() <= 0:
            raise CheckpointRuntimeUnavailableError("checkpoint lease lifetime must be positive")
        self._artifacts = artifacts
        self._reader = reader
        self._access = access
        self._lease_lifetime = lease_lifetime
        self._max_bytes = max_bytes
        # Bind the verified-read seam once; the sampler never widens the
        # pinned access terms, it only reports live authority and trusted time.
        self._verified = artifacts.bind_verified_read(reader=reader, authority_sampler=sampler)
        self._closed = False

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every operation is bound to."""
        return self._artifacts.principal

    async def publish_metadata(self, retained: RetainedCheckpoint, *, artifact_id: UUID) -> str:
        """Persist one bound retained document and return its locator.

        The canonical document is encoded with the locator ``retained`` already
        carries, so the committed digest and the stored bytes describe exactly
        the same metadata. Nothing is disclosed before the artifact metadata
        commit returns.
        """
        expected_ref = checkpoint_state_ref(artifact_id)
        if retained.state_ref != expected_ref:
            raise CheckpointRuntimeError(
                "retained metadata does not name the artifact being published"
            )
        if retained.owner_id != self.principal.owner_id or retained.tenant_id != (
            self.principal.tenant_id
        ):
            raise CheckpointRuntimeError(
                "retained metadata does not belong to the authenticated principal"
            )
        payload = canonical_json_dumps(
            retained.canonical_document(),
            schema_version=SAFE_CHECKPOINT_SCHEMA_VERSION,
            max_bytes=self._max_bytes,
        ).encode("utf-8")
        publication = await self._artifacts.publish(
            payload,
            artifact_id=artifact_id,
            lineage=self._lineage(retained.owner_id),
        )
        if publication.size_bytes != len(payload):
            raise CheckpointRuntimeError("the committed artifact does not cover the metadata")
        if publication.digest != hashlib.sha256(payload).hexdigest():
            raise CheckpointRuntimeError(
                "the committed artifact digest does not match the metadata"
            )
        return expected_ref

    async def read_retained_metadata(self, *, checkpoint_id: UUID, state_ref: str) -> bytes:
        """Return the exact committed metadata bytes under one live read lease.

        The locator must name a protected artifact. The read resolves the
        active, owner-scoped metadata row, takes a bounded lease against that
        exact version, reads the verified bytes and releases the lease in a
        bounded shield afterwards. A missing, tombstoned, foreign, truncated or
        corrupt artifact raises; the boundary turns that into a closed
        evidence failure.
        """
        if self._closed:
            raise CheckpointRuntimeUnavailableError("the checkpoint store is closed")
        artifact_id = _artifact_id_from_ref(state_ref)
        record: ArtifactMetadataRecord = await self._artifacts.get_artifact(artifact_id)
        if record.size_bytes > self._max_bytes:
            raise CheckpointRuntimeError("retained checkpoint metadata exceeds the bound")
        lease = await self._artifacts.acquire_lease(
            artifact_id=artifact_id,
            expected_version=record.version,
            lifetime=self._lease_lifetime,
        )
        try:
            result: ArtifactReadResult = await self._verified.read(
                request=ArtifactReadRequest(
                    artifact_id=artifact_id,
                    max_bytes=self._max_bytes,
                    access=self._access,
                ),
                lease_id=lease.lease_id,
            )
        finally:
            await self._release_lease_bounded(lease.lease_id)
        if result.digest != record.digest or result.size_bytes != record.size_bytes:
            raise CheckpointRuntimeError(
                "retained checkpoint metadata does not match its committed record"
            )
        del checkpoint_id  # the committed digest, not the caller, proves identity
        return result.data

    async def aclose(self) -> None:
        """Release the owned protected reader exactly once."""
        if self._closed:
            return
        self._closed = True
        self._reader.close()

    def _lineage(self, owner_id: UUID) -> Lineage:
        return Lineage(
            owner_id=owner_id,
            source_kind=SourceKind.LOCAL,
            source_ref=CHECKPOINT_SOURCE_REF,
            source_version=CHECKPOINT_SOURCE_VERSION,
            classification=Classification.USER_PRIVATE,
            provider_policy_version=self._access.snapshot.policy_version,
            purposes=(CHECKPOINT_PURPOSE,),
            destinations=(CHECKPOINT_DESTINATION,),
            deletion_dependency_ids=(),
        )

    async def _release_lease_bounded(self, lease_id: UUID) -> None:
        """Release one lease under a bounded shield; expiry is the fallback.

        A failed release leaves a lease that expires on its own; the read has
        already revalidated live authorization, so this can never widen access.
        """
        release = asyncio.ensure_future(self._artifacts.release_lease(lease_id=lease_id))
        try:
            await asyncio.shield(release)
        except asyncio.CancelledError:
            await asyncio.wait({release})
            raise
        except Exception:
            release.cancel()


class LocalCheckpointRuntime:
    """Opt-in composition of one protected store with the safe boundary.

    Construct through :meth:`from_host`. The principal, the checkpoint lookup,
    the protected store and the retained identity are fixed once and never
    accepted per operation, so a run cannot redirect its checkpoint.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        storage: CheckpointStoragePort,
        store: LocalCheckpointStore,
        retention: CheckpointRetention,
    ) -> None:
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError("checkpoints require a trusted host principal")
        if not isinstance(storage, CheckpointStoragePort):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError(
                "storage cannot commit transitions or read committed checkpoints"
            )
        if not isinstance(store, LocalCheckpointStore):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError(
                "checkpoints require a protected checkpoint store"
            )
        if not isinstance(retention, CheckpointRetention):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise CheckpointRuntimeUnavailableError(
                "checkpoints require host-provided definition and policy identity"
            )
        if store.principal != principal:
            raise CheckpointRuntimeUnavailableError(
                "the checkpoint store must be bound to the same principal"
            )
        self._principal = principal
        self._storage = storage
        self._store = store
        self._retention = retention
        self._boundary = SafeCheckpointBoundary(principal=principal, storage=storage, reader=store)

    @classmethod
    def from_host(
        cls,
        host: object,
        *,
        store: LocalCheckpointStore,
        retention: CheckpointRetention,
    ) -> LocalCheckpointRuntime:
        """Bind this runtime to an open local host and one protected store."""
        principal = getattr(host, "principal", None)
        storage = getattr(host, "storage", None)
        if not isinstance(principal, Principal) or storage is None:
            raise CheckpointRuntimeUnavailableError(
                "checkpoints require an open local host with trusted storage"
            )
        return cls(principal=principal, storage=storage, store=store, retention=retention)

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every operation is bound to."""
        return self._principal

    @property
    def store(self) -> LocalCheckpointStore:
        """Return the protected store this runtime writes and reads through."""
        return self._store

    @property
    def storage(self) -> CheckpointStoragePort:
        """Return the exact storage view this runtime commits transitions through.

        A run journal must be bound to this same instance, not merely to a
        storage opened for the same principal, so a runtime composed for
        another open host is refused instead of writing checkpoints the run can
        never reload.
        """
        return self._storage

    @property
    def retention(self) -> CheckpointRetention:
        """Return the host-provided identity every checkpoint is bound to."""
        return self._retention

    async def attach(
        self,
        request: TransitionRequest,
        *,
        observation: CheckpointBoundaryObservation,
    ) -> TransitionRequest:
        """Write retained metadata, then bind it to the exact transition.

        The settled-boundary facts are checked before anything is written, so
        an unsafe boundary leaves no artifact behind. The metadata is committed
        first and the compare-and-set transition that carries its locator,
        digest, version and cursor follows; a refused commit leaves the
        document an unreferenced orphan and no committed checkpoint.
        """
        self._require_request_scope(request)
        if not observation.is_settled:
            raise CheckpointUnsafeBoundaryError(
                "no checkpoint is written for an in-flight or partial call"
            )
        if is_terminal_state(request.next_state):
            raise CheckpointUnsafeBoundaryError(
                "a safe checkpoint describes a nonterminal boundary"
            )

        artifact_id = uuid4()
        retained = RetainedCheckpoint(
            checkpoint_id=uuid4(),
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
            session_id=request.session_id,
            run_id=request.run_id,
            task_id=self._retention.task_id,
            state=request.next_state,
            state_version=request.next_version,
            event_cursor=request.expected_event_sequence,
            definition_id=self._retention.definition_id,
            definition_digest=self._retention.definition_digest,
            policy_ref=self._retention.policy_ref,
            policy_digest=self._retention.policy_digest,
            authority_epoch=self._retention.authority_epoch,
            state_ref=checkpoint_state_ref(artifact_id),
            remaining_budget=observation.remaining_budget,
        )
        await self._store.publish_metadata(retained, artifact_id=artifact_id)
        facts = SafeBoundaryFacts(
            expectation=SafeBoundaryExpectation.from_retained(retained),
            protected_state_committed=True,
            pending_external_attempts=observation.pending_external_attempts,
            model_stream_open=observation.model_stream_open,
        )
        return self._boundary.bind_transition(request, retained=retained, facts=facts)

    async def reload(
        self,
        *,
        session_id: UUID,
        run_id: UUID,
        checkpoint_id: UUID,
        expected_state: RunState,
    ) -> RetainedCheckpoint:
        """Return exact committed checkpoint evidence; never execution authority.

        The committed row is read through the principal-bound lookup, so a
        missing or foreign checkpoint fails closed. The expectation is built
        from committed facts plus the caller's statement of the boundary state,
        then the boundary verifies the committed digest, locator, scope and
        every version/cursor field against freshly read protected metadata.
        """
        committed = await self._storage.get_checkpoint(session_id, checkpoint_id)
        if committed.run_id != run_id:
            raise CheckpointRuntimeError("the committed checkpoint belongs to a different run")
        if committed.state_ref is None:
            raise CheckpointRuntimeError("the committed checkpoint has no protected state locator")
        expectation = SafeBoundaryExpectation(
            checkpoint_id=committed.checkpoint_id,
            session_id=session_id,
            run_id=committed.run_id,
            state=expected_state,
            state_version=committed.state_version,
            event_cursor=committed.event_cursor,
            state_ref=committed.state_ref,
            metadata_digest=committed.digest,
        )
        return await self._boundary.reload(expectation)

    async def read_committed(
        self,
        *,
        session_id: UUID,
        run_id: UUID,
        checkpoint_id: UUID,
    ) -> tuple[TransitionCheckpoint, RetainedCheckpoint]:
        """Return one committed checkpoint row and its verified retained metadata.

        Recovery cannot know the retained boundary state before it reads the
        document, and the live run may have settled to a terminal state long
        after the checkpoint was written. The expected boundary state is
        therefore taken from the digest-covered metadata, never from the
        caller; the boundary still reads the protected bytes a second time and
        verifies the committed digest, principal scope, locator, state version
        and event cursor. Nothing is written and no execution authority is
        granted.
        """
        committed = await self._storage.get_checkpoint(session_id, checkpoint_id)
        if committed.run_id != run_id:
            raise CheckpointRuntimeError("the committed checkpoint belongs to a different run")
        if committed.state_ref is None:
            raise CheckpointRuntimeError("the committed checkpoint has no protected state locator")
        boundary_state = await self._probe_retained_state(checkpoint_id, committed)
        expectation = SafeBoundaryExpectation(
            checkpoint_id=committed.checkpoint_id,
            session_id=session_id,
            run_id=committed.run_id,
            state=boundary_state,
            state_version=committed.state_version,
            event_cursor=committed.event_cursor,
            state_ref=committed.state_ref,
            metadata_digest=committed.digest,
        )
        retained = await self._boundary.reload(expectation)
        return committed, retained

    async def _probe_retained_state(
        self, checkpoint_id: UUID, committed: TransitionCheckpoint
    ) -> RunState:
        """Return the boundary state the committed digest actually covers.

        This is only used to form the reload expectation. The value is not
        trusted on its own: the boundary re-reads the same locator and refuses
        unless the verified document matches the committed digest and every
        boundary field.
        """
        state_ref = committed.state_ref
        if state_ref is None:  # pragma: no cover - guarded by the caller
            raise CheckpointRuntimeError("the committed checkpoint has no protected state locator")
        raw = await self._store.read_retained_metadata(
            checkpoint_id=checkpoint_id, state_ref=state_ref
        )
        try:
            document = canonical_json_loads(raw)
            if not isinstance(document, dict):
                raise CheckpointRuntimeError("retained checkpoint metadata is not a JSON object")
            return RetainedCheckpoint.model_validate(document).state
        except (CanonicalJSONError, ValidationError):
            raise CheckpointRuntimeError("retained checkpoint metadata is malformed") from None

    def _require_request_scope(self, request: TransitionRequest) -> None:
        if (request.owner_id, request.tenant_id) != (
            self._principal.owner_id,
            self._principal.tenant_id,
        ):
            raise CheckpointBoundaryError(
                "transition request does not bind the authenticated principal"
            )


__all__ = [
    "CHECKPOINT_DESTINATION",
    "CHECKPOINT_PURPOSE",
    "CHECKPOINT_REF_SCHEME",
    "DEFAULT_CHECKPOINT_LEASE_SECONDS",
    "MAX_CHECKPOINT_METADATA_BYTES",
    "CheckpointBoundaryObservation",
    "CheckpointRetention",
    "CheckpointRuntimeError",
    "CheckpointRuntimeUnavailableError",
    "LocalCheckpointRuntime",
    "LocalCheckpointStore",
    "checkpoint_state_ref",
]
