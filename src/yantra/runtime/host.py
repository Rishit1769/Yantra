"""Composition root for the local runtime host and its persistence lifecycle.

The host owns exactly one storage adapter for one trusted principal. SQLite is
the default durable backend and must be given an explicit data directory; the
in-memory backend is only selected by an explicit ``LocalPersistenceMode.MEMORY``
request. There is no process-global host, no implicit home-directory write and
no downgrade from a failed durable open to ephemeral state.

Startup performs capability negotiation before the host is returned. A backend
that cannot commit atomic domain transitions, or that contradicts the requested
mode, fails closed with a typed persistence error after the acquired adapter is
released. Durable effect support is an explicit host option that pairs a trusted
authority source with a measured emergency reserve; without it the journal
surface is unreachable and fails closed. Runtime recovery is a second explicit
host act: ``compose_recovery`` binds verified checkpoint, lifecycle, journal
evidence, current approval/settlement evidence and authority ports once, and
``propose_recovery`` returns a linked plan without writing, replaying or
reopening the old run. Event sourcing inside the run loop, external effect
dispatch and the optional remote backend remain separate concerns.

See ``docs/architecture/local-host-persistence.md`` for the public contract.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import Any, Final, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from yantra.core.errors import ConfigurationError, StorageError
from yantra.core.identity import Principal
from yantra.core.states import RunState
from yantra.runtime.checkpoint_runtime import LocalCheckpointRuntime
from yantra.runtime.recovery import (
    MAX_APPROVALS,
    MAX_EFFECT_ATTEMPTS,
    MAX_EVIDENCE_REFS,
    ApprovalEvidence,
    BudgetEnvelope,
    EffectReconciliation,
    OpaqueReference,
    RecoveryAuthority,
    RecoveryPolicyDriftError,
    RecoveryProposal,
)
from yantra.runtime.recovery_journal import (
    JournalRecoveryRequest,
    RecoveryReconciliationAuthority,
    propose_journal_recovery,
)
from yantra.storage.base import Storage
from yantra.storage.effect_sql import RecoveryEffectScope, RecoveryJournalSnapshot
from yantra.storage.memory import InMemoryStorage
from yantra.storage.sqlite import (
    DEFAULT_READER_POOL_SIZE,
    DEFAULT_WRITER_CAPACITY,
    SQLiteReserveConfig,
    SQLiteStorage,
)
from yantra.storage.sqlite_artifacts import ArtifactClockSource
from yantra.storage.sqlite_effects import EffectAuthoritySource, SQLiteEffectJournal
from yantra.storage.transitions import (
    PersistenceCapabilities,
    PersistenceCapabilityError,
    PersistenceTransitionPort,
)

# File name used when the host is given a data directory but no explicit name.
DEFAULT_DATABASE_NAME: Final = "yantra.db"

# A bounded plain file name; separators, drive letters and traversal are denied.
_DATABASE_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_StorageRelease = Callable[[], Coroutine[Any, Any, None]]


class LocalHostConfigurationError(ConfigurationError):
    """The local host was asked to compose an incoherent configuration."""

    code = "local_host_configuration_error"


class LocalHostClosedError(StorageError):
    """The host's storage was already released by ``close``."""

    code = "local_host_closed"


class LocalHostEffectUnavailableError(LocalHostConfigurationError):
    """Durable effect support was not configured for this host."""

    code = "local_host_effect_unavailable"


class LocalPersistenceMode(StrEnum):
    """Explicit persistence selection for one local host instance."""

    SQLITE = "sqlite"
    MEMORY = "memory"


@dataclass(frozen=True, slots=True)
class LocalHostEffectConfig:
    """Host-owned pairing of a trusted authority source and emergency reserve.

    The host constructs this from its own objects; both members are live
    Python capabilities rather than strings, numbers or mappings. No agent,
    model or transport parameter can express or parse one, so consequential
    effect support cannot be requested through model-visible configuration.

    ``authority`` supplies the trusted clock, policy version and authority
    epoch sampled inside each effect write. ``reserve`` is the measured
    same-volume emergency reserve that gates new consequential work. Selecting
    one without the other is refused; there is no partially configured mode.
    """

    authority: EffectAuthoritySource
    reserve: SQLiteReserveConfig

    def __post_init__(self) -> None:
        if not isinstance(self.reserve, SQLiteReserveConfig):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostConfigurationError(
                "durable effect support requires a SQLiteReserveConfig reserve"
            )
        if not callable(getattr(self.authority, "sample", None)):
            raise LocalHostConfigurationError(
                "durable effect support requires an authority source with sample()"
            )


class LocalHostEffectSupport:
    """Trusted host seam for one principal-bound durable effect journal.

    ``journal`` stays reachable for settlement and pre-dispatch proof after
    reserve pressure makes :meth:`capability` report
    ``durable_effect_journal=False``: settlement runs on the reserved critical
    writer lane, which the host does not disable. Only new consequential work
    must consult the live capability. Access to this seam is granted once at
    ``LocalHost.open`` and never depends on a per-operation argument.
    """

    __slots__ = ("_journal", "_storage")

    def __init__(self, journal: SQLiteEffectJournal, storage: HostStorage) -> None:
        self._journal = journal
        self._storage = storage

    @property
    def journal(self) -> SQLiteEffectJournal:
        """Return the owner-bound journal; never gated on current capability."""
        return self._journal

    async def capability(self) -> PersistenceCapabilities:
        """Return the backend's live guarantees, not the startup snapshot."""
        return await self._storage.capabilities()


@runtime_checkable
class HostStorage(Storage, PersistenceTransitionPort, Protocol):
    """Public storage surface exposed by a local host.

    Embedding code depends on this port instead of importing an internal
    adapter. Every implementation is bound to the host-supplied principal and
    reports its own guarantees through :meth:`capabilities`.
    """


class LocalHostRecoveryUnavailableError(LocalHostConfigurationError):
    """Runtime recovery was not composed, or the host refuses to compose it."""

    code = "local_host_recovery_unavailable"


class HostRecoveryEvidenceError(StorageError):
    """A trusted recovery input could not be read; no proposal is produced."""

    code = "host_recovery_evidence_unavailable"


class RecoveryRunLifecyclePort(Protocol):
    """Host-owned read of the committed state of one run.

    The port must return the durable, authenticated lifecycle state for exactly
    this principal's session and run. A local adapter cannot serve this from a
    caller argument: the host composes it once from its own store. Recovery
    treats a nonterminal state as a refusal, so the old run is never reopened.
    """

    async def read_run_state(self, *, session_id: UUID, run_id: UUID) -> RunState:
        """Return the committed state of one run, or raise."""
        ...


class RecoveryJournalEvidencePort(Protocol):
    """Host-owned read of one complete, bounded, scoped journal snapshot.

    A conforming adapter wraps ``read_effect_recovery_evidence`` over the
    host's own durable journal, so the snapshot is already digest-verified and
    ordered inside one SQLite read transaction. Implementations must be local
    and bounded and must raise rather than return a partial snapshot.
    """

    async def read_recovery_evidence(
        self, *, scope: RecoveryEffectScope
    ) -> RecoveryJournalSnapshot:
        """Return the verified snapshot for exactly this scope, or raise."""
        ...


@dataclass(frozen=True, slots=True)
class TrustedRecoveryAuthority:
    """One fresh host-sampled recovery authority and trusted clock.

    The host samples before and after the current evidence read, so an
    admission never relies on authority that changed during the read.
    Sampled values are current host state, not values read from the checkpoint:
    admission compares them against the retained identity and refuses drift.
    """

    definition_id: str
    definition_digest: str
    policy_ref: str
    policy_digest: str
    authority_epoch: int
    now: datetime

    def __post_init__(self) -> None:
        if self.now.tzinfo is None or self.now.utcoffset() is None:
            raise LocalHostRecoveryUnavailableError("trusted recovery time must be timezone-aware")
        if self.authority_epoch < 0:
            raise LocalHostRecoveryUnavailableError(
                "trusted recovery authority epoch must be non-negative"
            )

    def to_authority(self) -> RecoveryAuthority:
        """Return the current admission authority this sample supports."""
        return RecoveryAuthority(
            definition_id=self.definition_id,
            definition_digest=self.definition_digest,
            policy_ref=self.policy_ref,
            policy_digest=self.policy_digest,
            authority_epoch=self.authority_epoch,
        )


class RecoveryAuthoritySource(Protocol):
    """Host-owned source of the current recovery definition, policy and clock.

    ``sample`` must be local and bounded: it reads process state only and never
    performs I/O. It is bound once when recovery is composed and is never
    accepted per operation, so a deserializable request cannot supply one.
    """

    def sample(self) -> TrustedRecoveryAuthority:
        """Return the current trusted recovery authority for one admission."""
        ...


class LocalHostRecoveryRequest(BaseModel):
    """Caller-supplied choices for one host-composed recovery admission.

    Only choices remain here: which committed checkpoint is being recovered,
    the identifier and explicit budget of the new linked run. Current approvals,
    retained references, settlement evidence, the snapshot, checkpoint row,
    retained metadata, original run state, authority and clock are all read
    from host-owned capabilities and have no field here, so an instance can
    neither fabricate missing evidence nor replay a stale grant by parsing a
    request. A deserializable request cannot assert that an approval is
    available or that an effect is settled.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID
    run_id: UUID
    checkpoint_id: UUID
    new_run_id: UUID
    allocation: BudgetEnvelope

    @model_validator(mode="after")
    def coherent(self) -> LocalHostRecoveryRequest:
        if self.new_run_id == self.run_id:
            raise ValueError("a recovery run identifier must be new, never the original run")
        return self


@dataclass(frozen=True, slots=True)
class RecoveryEvidenceScope:
    """Exact owner/tenant/run/task scope one current-evidence read must cover."""

    owner_id: UUID
    tenant_id: UUID
    run_id: UUID
    task_id: UUID


@dataclass(frozen=True, slots=True)
class TrustedRecoveryEvidence:
    """One bounded, exact-scope snapshot of current recovery evidence.

    ``approvals`` are current explicit decisions, ``retained_evidence`` are the
    references the trusted store still holds and ``reconciliations`` are exact
    settlement evidence for attempts the journal cannot resolve. Every member
    is read by the host for one exact scope at the authority epoch that was
    sampled for this admission; a payload from another scope or epoch is
    refused rather than applied. This object carries evidence only: it grants
    no retry right, and journal grants never become current approvals.
    """

    scope: RecoveryEvidenceScope
    authority_epoch: int
    approvals: tuple[ApprovalEvidence, ...] = ()
    retained_evidence: tuple[OpaqueReference, ...] = ()
    reconciliations: tuple[EffectReconciliation, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.scope, RecoveryEvidenceScope):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence must name one exact scope"
            )
        if self.authority_epoch < 0:
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence must name a non-negative authority epoch"
            )
        if len(self.approvals) > MAX_APPROVALS:
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence exceeds the bounded approval limit"
            )
        if len(self.retained_evidence) > MAX_EVIDENCE_REFS:
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence exceeds the bounded reference limit"
            )
        if len(self.reconciliations) > MAX_EFFECT_ATTEMPTS:
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence exceeds the bounded reconciliation limit"
            )
        approval_ids = [item.approval_id for item in self.approvals]
        if len(set(approval_ids)) != len(approval_ids):
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence repeats an approval decision"
            )
        if len(set(self.retained_evidence)) != len(self.retained_evidence):
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence repeats a retained reference"
            )
        attempt_ids = [item.attempt_id for item in self.reconciliations]
        if len(set(attempt_ids)) != len(attempt_ids):
            raise LocalHostRecoveryUnavailableError(
                "current recovery evidence names an attempt more than once"
            )


class RecoveryCurrentEvidenceSource(Protocol):
    """Host-owned reader of current approvals, references and settlements.

    ``read_current_evidence`` must be local and bounded, read only state this
    host already holds for exactly ``scope``, and raise rather than return a
    partial payload. It is bound once through :meth:`LocalHost.compose_recovery`
    and is never accepted from a request, so a deserializable instance cannot
    supply approvals or settlement evidence. The bound ``authority_epoch`` is
    the one sampled for this admission; a reader that cannot speak for the
    current epoch must raise or return a payload naming a different epoch,
    which the host refuses as drift.
    """

    async def read_current_evidence(
        self, *, scope: RecoveryEvidenceScope, authority_epoch: int
    ) -> TrustedRecoveryEvidence:
        """Return current evidence for exactly this scope and epoch, or raise."""
        ...


class _AbsentRecoveryEvidence:
    """Fail-closed default when no current-evidence reader was composed.

    It returns no approvals, references or reconciliations, so a checkpoint
    that needs a current approval or a settlement still holds. This is a host
    object, not a request field, and it never invents availability.
    """

    async def read_current_evidence(
        self, *, scope: RecoveryEvidenceScope, authority_epoch: int
    ) -> TrustedRecoveryEvidence:
        return TrustedRecoveryEvidence(scope=scope, authority_epoch=authority_epoch)


_ABSENT_RECOVERY_EVIDENCE: Final = _AbsentRecoveryEvidence()


class LocalHostRecovery:
    """Host-composed recovery admission over one open durable effect host.

    Construct through :meth:`LocalHost.compose_recovery`. Every member is a
    live host capability fixed once: the verified checkpoint reader, the
    committed lifecycle read, the scoped journal evidence read, the authority
    sampler and the optional reconciliation verifier. Nothing here writes,
    retries, dispatches, reconciles an effect or creates a run; the returned
    proposal is still only a linked plan that a later admission CAS must
    consume.
    """

    __slots__ = (
        "_authority",
        "_checkpoints",
        "_current_evidence",
        "_evidence",
        "_is_open",
        "_lifecycle",
        "_principal",
        "_verifier",
    )

    def __init__(
        self,
        *,
        principal: Principal,
        checkpoints: LocalCheckpointRuntime,
        lifecycle: RecoveryRunLifecyclePort,
        evidence: RecoveryJournalEvidencePort,
        authority: RecoveryAuthoritySource,
        current_evidence: RecoveryCurrentEvidenceSource | None = None,
        reconciliation_authority: RecoveryReconciliationAuthority | None = None,
        is_open: Callable[[], bool] | None = None,
    ) -> None:
        if not isinstance(principal, Principal):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "runtime recovery requires a trusted host principal"
            )
        if not isinstance(checkpoints, LocalCheckpointRuntime):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "runtime recovery requires the verified protected checkpoint reader"
            )
        if checkpoints.principal != principal:
            raise LocalHostRecoveryUnavailableError(
                "the checkpoint reader must be bound to the same principal"
            )
        _require_sample(lifecycle, "read_run_state", "recovery lifecycle port")
        _require_sample(evidence, "read_recovery_evidence", "journal evidence port")
        _require_sample(authority, "sample", "recovery authority source")
        if current_evidence is not None:
            _require_sample(
                current_evidence, "read_current_evidence", "current recovery evidence source"
            )
        if reconciliation_authority is not None:
            _require_sample(
                reconciliation_authority, "attest", "reconciliation attestation authority"
            )
        if is_open is not None and not callable(is_open):
            raise LocalHostRecoveryUnavailableError("the host liveness probe must be callable")
        self._principal = principal
        self._checkpoints = checkpoints
        self._lifecycle = lifecycle
        self._evidence = evidence
        self._authority = authority
        self._current_evidence = current_evidence or _ABSENT_RECOVERY_EVIDENCE
        self._verifier = reconciliation_authority
        self._is_open = is_open

    @property
    def checkpoints(self) -> LocalCheckpointRuntime:
        """Return the verified checkpoint reader admissions are bound to."""
        return self._checkpoints

    async def propose(self, request: LocalHostRecoveryRequest) -> RecoveryProposal:
        """Load trusted evidence, sample authority, then run pure admission.

        Order is deliberate: the committed lifecycle state is read first, the
        exact scoped checkpoint is loaded through the protected reader, the
        bounded journal snapshot is read for the same run, the host clock and
        current authority are sampled, and only then is the current-evidence
        reader asked for approvals, references and settlements at that sampled
        epoch. Recovery policy is applied by the shared admission contract
        afterwards, so an active, completed or drifted run is refused there
        rather than by a second local rule. Any unreadable trusted input raises
        a typed refusal and no proposal exists. If the host closed while an
        async read was in flight, or the evidence names another scope or epoch,
        the admission refuses instead of returning a proposal.
        """
        state = await self._read_run_state(request)
        checkpoint, retained = await self._checkpoints.read_committed(
            session_id=request.session_id,
            run_id=request.run_id,
            checkpoint_id=request.checkpoint_id,
        )
        snapshot = await self._read_snapshot(request)
        sampled = self._sample_authority()
        current = await self._read_current_evidence(request, retained.task_id, sampled)
        self._require_open()
        latest = self._sample_authority()
        authority = latest.to_authority()
        if authority != sampled.to_authority():
            raise RecoveryPolicyDriftError(
                "recovery authority changed while reading current evidence"
            )
        if latest.now < sampled.now:
            raise HostRecoveryEvidenceError("the trusted clock moved backwards during recovery")
        return propose_journal_recovery(
            JournalRecoveryRequest(
                principal=self._principal,
                checkpoint=checkpoint,
                retained=retained,
                authority=authority,
                original_state=state,
                snapshot=snapshot,
                approvals=current.approvals,
                retained_evidence=current.retained_evidence,
                reconciliations=current.reconciliations,
                new_run_id=request.new_run_id,
                allocation=request.allocation,
                now=latest.now,
            ),
            reconciliation_authority=self._verifier,
        )

    def _require_open(self) -> None:
        """Refuse after an async read if the host has begun closing."""
        if self._is_open is not None and not self._is_open():
            raise LocalHostClosedError("local host storage was closed during recovery admission")

    async def _read_run_state(self, request: LocalHostRecoveryRequest) -> RunState:
        try:
            state = await self._lifecycle.read_run_state(
                session_id=request.session_id, run_id=request.run_id
            )
        except Exception as exc:
            raise HostRecoveryEvidenceError(
                "the committed run lifecycle state is unavailable"
            ) from exc
        if not isinstance(state, RunState):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise HostRecoveryEvidenceError(
                "the lifecycle port returned something other than a run state"
            )
        return state

    async def _read_snapshot(self, request: LocalHostRecoveryRequest) -> RecoveryJournalSnapshot:
        scope = RecoveryEffectScope(
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
            run_id=request.run_id,
        )
        try:
            snapshot = await self._evidence.read_recovery_evidence(scope=scope)
        except Exception as exc:
            raise HostRecoveryEvidenceError("durable journal evidence is unavailable") from exc
        if not isinstance(snapshot, RecoveryJournalSnapshot):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise HostRecoveryEvidenceError(
                "the journal evidence port returned something other than a snapshot"
            )
        return snapshot

    def _sample_authority(self) -> TrustedRecoveryAuthority:
        sampled = self._authority.sample()
        if not isinstance(sampled, TrustedRecoveryAuthority):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "the recovery authority source must return one trusted sample"
            )
        return sampled

    async def _read_current_evidence(
        self,
        request: LocalHostRecoveryRequest,
        task_id: UUID,
        sampled: TrustedRecoveryAuthority,
    ) -> TrustedRecoveryEvidence:
        """Read bounded current evidence for exactly this scope and epoch.

        The scope is derived from the trusted principal and the verified
        retained checkpoint, never from the request, and the sampled epoch is
        passed so a reader cannot silently answer for an authority that has
        already changed. A payload naming another scope or epoch, a partial
        snapshot, a wrong type or any read failure is a typed refusal.
        """
        scope = RecoveryEvidenceScope(
            owner_id=self._principal.owner_id,
            tenant_id=self._principal.tenant_id,
            run_id=request.run_id,
            task_id=task_id,
        )
        try:
            current = await self._current_evidence.read_current_evidence(
                scope=scope, authority_epoch=sampled.authority_epoch
            )
        except Exception as exc:
            raise HostRecoveryEvidenceError(
                "current recovery approvals and settlement evidence are unavailable"
            ) from exc
        if not isinstance(current, TrustedRecoveryEvidence):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise HostRecoveryEvidenceError(
                "the current-evidence source returned something other than trusted evidence"
            )
        if current.scope != scope:
            raise HostRecoveryEvidenceError(
                "current recovery evidence belongs to another owner, tenant, run or task"
            )
        if current.authority_epoch != sampled.authority_epoch:
            raise RecoveryPolicyDriftError(
                "current recovery evidence was read under a different authority epoch"
            )
        return current


def _require_sample(target: object, method: str, label: str) -> None:
    """Refuse a composed member that cannot perform its one bound operation."""
    if not callable(getattr(target, method, None)):
        raise LocalHostRecoveryUnavailableError(f"{label} must provide {method}()")


class _SQLiteRecoveryLifecycle:
    """Host-owned lifecycle read over the host's own SQLite storage.

    It delegates to the adapter's scoped, pooled ``read_run_state``; the caller
    cannot supply a connection, SQL or principal, so recovery never opens an
    independent read path. The adapter enforces owner/tenant and run/session
    scope for the same principal the host was opened with.
    """

    __slots__ = ("_storage",)

    def __init__(self, storage: SQLiteStorage) -> None:
        self._storage = storage

    async def read_run_state(self, *, session_id: UUID, run_id: UUID) -> RunState:
        return await self._storage.read_run_state(session_id=session_id, run_id=run_id)


class _SQLiteRecoveryJournalEvidence:
    """Host-owned journal evidence read over the host's own SQLite storage.

    It delegates to the adapter's pooled ``read_recovery_evidence``, which runs
    ``read_effect_recovery_evidence`` inside one bounded read transaction. The
    adapter re-derives every digest and checks the principal's owner/tenant
    against the scope, so a forged or partial snapshot cannot enter recovery.
    """

    __slots__ = ("_storage",)

    def __init__(self, storage: SQLiteStorage) -> None:
        self._storage = storage

    async def read_recovery_evidence(
        self, *, scope: RecoveryEffectScope
    ) -> RecoveryJournalSnapshot:
        return await self._storage.read_recovery_evidence(scope=scope)


class LocalHost:
    """One composed local runtime host.

    Construct with :meth:`open`; the host owns the acquired storage until
    :meth:`close` runs. Closing is idempotent and releases the durable writer
    before returning, including when the caller is cancelled.
    """

    def __init__(
        self,
        *,
        principal: Principal,
        mode: LocalPersistenceMode,
        storage: HostStorage,
        capabilities: PersistenceCapabilities,
        database_path: Path | None,
        release: _StorageRelease,
        effects: LocalHostEffectSupport | None = None,
        recovery: LocalHostRecovery | None = None,
    ) -> None:
        self._principal = principal
        self._mode = mode
        self._storage = storage
        self._capabilities = capabilities
        self._database_path = database_path
        self._effects = effects
        self._recovery = recovery
        self._release: _StorageRelease | None = release
        self._closed = False
        self._close_lock = asyncio.Lock()

    @classmethod
    async def open(
        cls,
        *,
        principal: Principal,
        mode: LocalPersistenceMode = LocalPersistenceMode.SQLITE,
        data_directory: str | os.PathLike[str] | None = None,
        database_name: str = DEFAULT_DATABASE_NAME,
        writer_capacity: int = DEFAULT_WRITER_CAPACITY,
        reader_pool_size: int = DEFAULT_READER_POOL_SIZE,
        allow_rollback_journal: bool = False,
        effects: LocalHostEffectConfig | None = None,
        artifact_root: str | os.PathLike[str] | None = None,
        artifact_clock: ArtifactClockSource | None = None,
    ) -> LocalHost:
        """Acquire one storage adapter and negotiate its capabilities.

        SQLite mode requires an existing, explicit ``data_directory``; the
        database file is ``data_directory / database_name``. Memory mode
        rejects a data directory so ephemeral state cannot be requested by
        accident. Any failure after acquisition releases the adapter before the
        original exception propagates, so a failed durable open never leaves a
        writer running or silently becomes memory mode.

        ``effects`` is the host-owned pairing of a trusted authority source and
        a measured emergency reserve. It is off by default: without it the host
        exposes ordinary storage only, and any effect-journal operation fails
        closed. It is rejected for memory mode, and SQLite startup fails closed
        unless the adapter reports a durable effect journal with the reserve
        currently verified. Model and transport parameters have no way to
        express this option.

        ``artifact_root`` and ``artifact_clock`` expose the existing protected
        checkpoint-artifact opt-in through the host. Both default to ``None``,
        leaving the ordinary data surface unchanged. Supplying a root together
        with a trusted clock lets a verified checkpoint store be built over
        ``host.storage.artifacts``; supplying one without the other, or either
        in memory mode, is refused rather than partially configured.
        """
        resolved_mode = _resolve_mode(mode)
        if effects is not None and resolved_mode is LocalPersistenceMode.MEMORY:
            raise LocalHostEffectUnavailableError(
                "memory mode cannot provide a durable effect journal"
            )
        if resolved_mode is LocalPersistenceMode.MEMORY:
            if artifact_root is not None or artifact_clock is not None:
                raise LocalHostConfigurationError(
                    "memory mode cannot provide protected checkpoint artifacts"
                )
        elif (artifact_root is None) != (artifact_clock is None):
            raise LocalHostConfigurationError(
                "protected checkpoint artifacts require both a root and a trusted clock"
            )
        storage, release, database_path, journal = await _acquire(
            resolved_mode,
            principal=principal,
            data_directory=data_directory,
            database_name=database_name,
            writer_capacity=writer_capacity,
            reader_pool_size=reader_pool_size,
            allow_rollback_journal=allow_rollback_journal,
            effects=effects,
            artifact_root=artifact_root,
            artifact_clock=artifact_clock,
        )
        try:
            capabilities = await storage.capabilities()
            _require_compatible_capabilities(resolved_mode, capabilities)
            effect_support: LocalHostEffectSupport | None = None
            if effects is not None:
                _require_effect_support(capabilities)
                effect_support = LocalHostEffectSupport(
                    journal=_require_journal(journal), storage=storage
                )
        except BaseException:
            await _release_after_failed_startup(release)
            raise
        return cls(
            principal=principal,
            mode=resolved_mode,
            storage=storage,
            capabilities=capabilities,
            database_path=database_path,
            release=release,
            effects=effect_support,
        )

    @property
    def principal(self) -> Principal:
        """Return the trusted principal every storage operation is bound to."""
        return self._principal

    @property
    def mode(self) -> LocalPersistenceMode:
        """Return the explicitly selected persistence mode."""
        return self._mode

    @property
    def storage(self) -> HostStorage:
        """Return the storage port or raise once the host is closed."""
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        return self._storage

    @property
    def capabilities(self) -> PersistenceCapabilities:
        """Return the guarantees negotiated at startup.

        This is a startup snapshot. A host that selected effect support must
        use :meth:`LocalHostEffectSupport.capability` before admitting new
        consequential work, because reserve pressure can withdraw the effect
        guarantee without failing ordinary storage.
        """
        return self._capabilities

    @property
    def effects(self) -> LocalHostEffectSupport:
        """Return the trusted effect seam or raise when it was not configured.

        Access is decided once at ``open``. It is deliberately not re-gated on
        the live capability, so settlement and pre-dispatch proof remain
        reachable after reserve pressure stops new effect admission.
        """
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        if self._effects is None:
            raise LocalHostEffectUnavailableError(
                "this host was opened without a durable effect configuration"
            )
        return self._effects

    @property
    def database_path(self) -> Path | None:
        """Return the durable database file, or ``None`` in memory mode."""
        return self._database_path

    def compose_recovery(
        self,
        *,
        checkpoints: LocalCheckpointRuntime,
        authority: RecoveryAuthoritySource,
        lifecycle: RecoveryRunLifecyclePort | None = None,
        evidence: RecoveryJournalEvidencePort | None = None,
        current_evidence: RecoveryCurrentEvidenceSource | None = None,
        reconciliation_authority: RecoveryReconciliationAuthority | None = None,
    ) -> LocalHostRecovery:
        """Bind one runtime recovery entry to this open host, exactly once.

        Composition is a host act: every member is a live capability, and the
        checkpoint reader must be bound to this host's own storage instance and
        principal, so a checkpoint written elsewhere can never be admitted here.
        Recovery also requires the durable effect seam, because the journal
        evidence it consumes lives behind that seam.

        ``lifecycle`` and ``evidence`` default to host-created adapters over
        this host's own SQLite storage: the scoped pooled ``read_run_state`` and
        the bounded pooled ``read_recovery_evidence``. A caller may still supply
        an explicit port (the previous behaviour), but no request can. The
        host-created adapters reuse the adapter's reader pool and principal
        scope, so recovery never opens an independent or raw read path.

        ``current_evidence`` is the host-owned reader for current approvals,
        retained references and settlement evidence. It is optional for
        compatibility: without it the entry uses a host-owned empty reader, so a
        checkpoint that needs a current approval or settlement still holds.
        It is never supplied through a request.

        A closed, memory-mode, effect-less or already-composed host refuses
        instead of degrading.
        """
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        if self._mode is not LocalPersistenceMode.SQLITE or self._effects is None:
            raise LocalHostRecoveryUnavailableError(
                "runtime recovery requires durable effect support"
            )
        if self._recovery is not None:
            raise LocalHostRecoveryUnavailableError(
                "runtime recovery is already composed for this host"
            )
        if not isinstance(checkpoints, LocalCheckpointRuntime):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "runtime recovery requires the verified protected checkpoint reader"
            )
        if checkpoints.storage is not self._storage:  # pyright: ignore[reportUnnecessaryComparison]
            raise LocalHostRecoveryUnavailableError(
                "the checkpoint reader must be bound to this host's storage"
            )
        if not isinstance(self._storage, SQLiteStorage):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise LocalHostRecoveryUnavailableError(
                "host-owned recovery reads require the SQLite adapter"
            )
        durable = self._storage
        resolved_lifecycle = (
            lifecycle if lifecycle is not None else _SQLiteRecoveryLifecycle(durable)
        )
        resolved_evidence = (
            evidence if evidence is not None else _SQLiteRecoveryJournalEvidence(durable)
        )
        recovery = LocalHostRecovery(
            principal=self._principal,
            checkpoints=checkpoints,
            lifecycle=resolved_lifecycle,
            evidence=resolved_evidence,
            authority=authority,
            current_evidence=current_evidence,
            reconciliation_authority=reconciliation_authority,
            is_open=lambda: not self._closed,
        )
        self._recovery = recovery
        return recovery

    @property
    def recovery(self) -> LocalHostRecovery:
        """Return the composed recovery entry or raise when it is unavailable."""
        if self._closed:
            raise LocalHostClosedError("local host storage is closed")
        if self._recovery is None:
            raise LocalHostRecoveryUnavailableError(
                "this host was opened without a composed runtime recovery entry"
            )
        return self._recovery

    async def propose_recovery(self, request: LocalHostRecoveryRequest) -> RecoveryProposal:
        """Return one linked recovery proposal from the composed host entry."""
        recovery = self.recovery
        return await recovery.propose(request)

    @property
    def closed(self) -> bool:
        """Whether ``close`` has begun releasing the host's storage."""
        return self._closed

    async def close(self) -> None:
        """Release the acquired storage exactly once.

        Repeated and concurrent calls return without error. A cancellation
        delivered while closing is re-raised only after the underlying release
        completes, so the caller never abandons ownership of an open writer.
        """
        async with self._close_lock:
            release = self._release
            if release is None:
                return
            self._release = None
            self._closed = True
            await _close_owned(release)

    async def __aenter__(self) -> LocalHost:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()


def _resolve_mode(mode: LocalPersistenceMode) -> LocalPersistenceMode:
    """Return a validated mode, rejecting values outside the public enum."""
    try:
        return LocalPersistenceMode(mode)
    except ValueError as exc:
        raise LocalHostConfigurationError("unsupported local persistence mode") from exc


async def _acquire(
    mode: LocalPersistenceMode,
    *,
    principal: Principal,
    data_directory: str | os.PathLike[str] | None,
    database_name: str,
    writer_capacity: int,
    reader_pool_size: int,
    allow_rollback_journal: bool,
    effects: LocalHostEffectConfig | None,
    artifact_root: str | os.PathLike[str] | None = None,
    artifact_clock: ArtifactClockSource | None = None,
) -> tuple[HostStorage, _StorageRelease, Path | None, SQLiteEffectJournal | None]:
    """Acquire the adapter for the selected mode without negotiating it."""
    if mode is LocalPersistenceMode.MEMORY:
        if data_directory is not None:
            raise LocalHostConfigurationError("memory mode does not accept a data directory")
        if effects is not None:
            raise LocalHostEffectUnavailableError(
                "memory mode cannot provide a durable effect journal"
            )
        view: HostStorage = InMemoryStorage().bind_principal(principal)
        return view, _release_nothing, None, None

    database_path = _database_path_for(data_directory, database_name)
    _validate_capacity(writer_capacity, "writer_capacity")
    _validate_capacity(reader_pool_size, "reader_pool_size")
    durable = await SQLiteStorage.open(
        database_path,
        principal=principal,
        writer_capacity=writer_capacity,
        reader_pool_size=reader_pool_size,
        allow_rollback_journal=allow_rollback_journal,
        emergency_reserve=effects.reserve if effects is not None else None,
        effect_authority=effects.authority if effects is not None else None,
        artifact_root=artifact_root,
        artifact_clock=artifact_clock,
    )
    journal = durable.effect_journal if effects is not None else None
    return durable, durable.close, database_path, journal


def _database_path_for(data_directory: str | os.PathLike[str] | None, database_name: str) -> Path:
    """Validate the explicit data location and return the database file path."""
    if data_directory is None:
        raise LocalHostConfigurationError("sqlite mode requires an explicit data directory")
    if _DATABASE_NAME_PATTERN.fullmatch(database_name) is None:
        raise LocalHostConfigurationError(
            "database_name must be a plain file name using letters, digits, '.', '_' or '-'"
        )
    directory = Path(data_directory)
    if not directory.exists():
        raise LocalHostConfigurationError("data directory does not exist")
    if not directory.is_dir():
        raise LocalHostConfigurationError("data directory is not a directory")
    return directory / database_name


def _validate_capacity(value: int, name: str) -> None:
    """Reject a non-positive bounded capacity before opening the adapter."""
    if value < 1:
        raise LocalHostConfigurationError(f"{name} must be at least 1")


def _require_compatible_capabilities(
    mode: LocalPersistenceMode, capabilities: PersistenceCapabilities
) -> None:
    """Fail closed when the backend contradicts the requested mode."""
    capabilities.require_transition_support()
    if mode is LocalPersistenceMode.SQLITE and not capabilities.durable:
        raise PersistenceCapabilityError("sqlite mode requires a durable backend")
    if mode is LocalPersistenceMode.MEMORY and capabilities.durable:
        raise PersistenceCapabilityError("memory mode must not report a durable backend")


def _require_effect_support(capabilities: PersistenceCapabilities) -> None:
    """Fail closed unless the backend proves durable effect support now."""
    if not capabilities.durable:
        raise PersistenceCapabilityError("durable effect support requires a durable backend")
    if not capabilities.durable_effect_journal:
        raise PersistenceCapabilityError(
            "durable effect support requires a verified emergency reserve and trusted authority"
        )


def _require_journal(journal: SQLiteEffectJournal | None) -> SQLiteEffectJournal:
    """Return the composed journal or fail closed if selection missed it."""
    if journal is None:
        raise PersistenceCapabilityError("durable effect journal was not composed")
    return journal


async def _release_nothing() -> None:
    """Memory mode owns no external resource to release."""


async def _release_after_failed_startup(release: _StorageRelease) -> None:
    """Release an acquisition without masking the startup failure."""
    shutdown = asyncio.create_task(release())
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError:
            # The caller is already unwinding, but ownership still requires a
            # completed release before the failure is allowed to propagate.
            continue
        except BaseException:
            break
    if shutdown.done() and not shutdown.cancelled():
        shutdown.exception()


async def _close_owned(release: _StorageRelease) -> None:
    """Complete the release, then re-raise close failure or cancellation."""
    shutdown = asyncio.create_task(release())
    cancellation: asyncio.CancelledError | None = None
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception:
            break
    if cancellation is not None:
        raise cancellation
    if shutdown.cancelled():
        raise LocalHostClosedError("storage close was cancelled before it completed")
    error = shutdown.exception()
    if error is not None:
        raise error


__all__ = [
    "DEFAULT_DATABASE_NAME",
    "HostRecoveryEvidenceError",
    "HostStorage",
    "LocalHost",
    "LocalHostClosedError",
    "LocalHostConfigurationError",
    "LocalHostEffectConfig",
    "LocalHostEffectSupport",
    "LocalHostEffectUnavailableError",
    "LocalHostRecovery",
    "LocalHostRecoveryRequest",
    "LocalHostRecoveryUnavailableError",
    "LocalPersistenceMode",
    "RecoveryAuthoritySource",
    "RecoveryCurrentEvidenceSource",
    "RecoveryEvidenceScope",
    "RecoveryJournalEvidencePort",
    "RecoveryRunLifecyclePort",
    "TrustedRecoveryAuthority",
    "TrustedRecoveryEvidence",
]
