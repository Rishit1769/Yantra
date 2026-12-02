"""Fail-closed admission of isolated worker capability (§9.1–9.2, §9.7).

This module is an **admission contract**, not an isolation backend. It never
launches, sandboxes, supervises or kills anything; it decides whether evidence
presented by a trusted host component is sufficient to admit untrusted code at
all. The approved specification requires that untrusted code be refused when a
verified isolation boundary is unavailable on the host, rather than simulated
with a subprocess.

Trust model
-----------
:class:`TrustedIsolationHost` is constructed by trusted bootstrap code. It is
the only writer of capability evidence: :meth:`TrustedIsolationHost.record_capability`
records the enforced controls, platform, backend instance, workspace binding
and configuration generation observed by the platform probe. The host also
tracks the currently active backend and revokes evidence on request. Capability
records are data; a caller that fabricates one is outside the trust boundary.

Admission policy
----------------
Every isolated-code request must present the canonical workspace binding
(owner plus resolved root device/inode) and the configuration generation the
caller observed. The admission intersects the mandatory control set with the
active capability's proven controls and denies on the first failing condition
in a documented order:

1. trusted handler execution classes are never admitted here;
2. an already-expired caller deadline denies;
3. no active backend, or a deactivated one, denies;
4. a candidate or revoked capability denies;
5. a request or capability generation that is not the host's current
   generation denies (proof is retained only while the same configuration and
   backend remain active);
6. expired evidence denies;
7. a different owner or a substituted workspace root denies;
8. any missing mandatory control denies.

Trusted in-process handlers and the fixed-handler subprocess boundary are
reviewed lifecycle separations, not security boundaries. They must not be
mapped onto an :class:`IsolationBackend`; unknown backend identifiers are
rejected by the type system rather than coerced into an isolation claim.

Diagnostics are intentionally redacted: :meth:`IsolationAdmissionDecision.as_diagnostics`
exposes only control names, the backend/platform, generations and identity
match booleans. Capability identifiers, owner/workspace identifiers, paths and
evidence digests never appear in diagnostics or error messages.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.core.errors import YantraError

if TYPE_CHECKING:
    from yantra.tools.workspace import WorkspaceRoot

#: Version of this admission contract; bump when the decision shape or the
#: mandatory control set changes.
ISOLATION_ADMISSION_CONTRACT_VERSION: Final = 1

#: Conservative lifetime of one probe result when the trusted host does not
#: supply an explicit TTL. Evidence must be refreshed rather than assumed.
DEFAULT_CAPABILITY_TTL_SECONDS: Final = 300.0


class IsolationPlatform(StrEnum):
    """Host platform whose native or VM evidence is being presented."""

    MACOS = "macos"
    WINDOWS = "windows"
    LINUX = "linux"


class IsolationBackend(StrEnum):
    """Verified isolation mechanisms. A plain subprocess is deliberately absent."""

    NATIVE_RESTRICTED = "native_restricted"
    VIRTUAL_MACHINE = "virtual_machine"


class IsolationControl(StrEnum):
    """Enforced controls an isolated worker must prove before admission."""

    FILESYSTEM_WORKSPACE = "filesystem_workspace"
    NETWORK_EGRESS = "network_egress"
    CREDENTIAL_EXCLUSION = "credential_exclusion"
    CPU_LIMIT = "cpu_limit"
    MEMORY_LIMIT = "memory_limit"
    PROCESS_LIMIT = "process_limit"
    DISK_LIMIT = "disk_limit"
    DESCENDANT_TERMINATION = "descendant_termination"
    CLEANUP_CONFIRMATION = "cleanup_confirmation"


#: Canonical control order used by every comparison and diagnostic.
CONTROL_ORDER: Final[tuple[IsolationControl, ...]] = tuple(IsolationControl)

#: Controls required for untrusted code. Callers cannot reduce this set.
REQUIRED_ISOLATION_CONTROLS: Final[frozenset[IsolationControl]] = frozenset(CONTROL_ORDER)


class ExecutionClass(StrEnum):
    """Execution classes from §9.1; only ``ISOLATED_CODE`` reaches this module."""

    TRUSTED_IN_PROCESS = "trusted_in_process"
    RESTRICTED_WORKER = "restricted_worker"
    ISOLATED_CODE = "isolated_code"


class CapabilityStatus(StrEnum):
    """Lifecycle of one probe result. Only ``VERIFIED`` evidence can be admitted."""

    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REVOKED = "revoked"


class IsolationDenialReason(StrEnum):
    """Stable, redacted denial categories."""

    TRUSTED_HANDLER_ONLY = "trusted_handler_only"
    NO_SUPPORTED_BACKEND = "no_supported_backend"
    CANDIDATE_CAPABILITY = "candidate_capability"
    CAPABILITY_REVOKED = "capability_revoked"
    STALE_GENERATION = "stale_generation"
    EXPIRED_CAPABILITY = "expired_capability"
    OWNER_MISMATCH = "owner_mismatch"
    WORKSPACE_MISMATCH = "workspace_mismatch"
    MISSING_CONTROL = "missing_control"
    BACKEND_NOT_ACTIVE = "backend_not_active"
    DEADLINE_EXCEEDED = "deadline_exceeded"


class IsolationEvidenceError(YantraError):
    """The trusted host was asked to use evidence it does not own."""

    code = "isolation_evidence_error"


class IsolationNotAdmittedError(YantraError):
    """Untrusted code was refused; the decision explains the failing condition."""

    code = "isolation_not_admitted"

    def __init__(self, decision: IsolationAdmissionDecision) -> None:
        self.decision = decision
        reason = decision.reason.value if decision.reason is not None else "unknown"
        super().__init__(f"isolated worker admission denied: {reason}")


class WorkspaceBinding(BaseModel):
    """Canonical workspace identity: owner plus resolved root device/inode.

    This mirrors §9.7: the root is identified by its filesystem identity, not
    by a caller-supplied path string, so a substituted root is detectable
    without ever exposing the path in diagnostics.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    owner_id: UUID
    device: int = Field(ge=0)
    inode: int = Field(ge=0)

    @classmethod
    def from_root(cls, root: WorkspaceRoot) -> Self:
        """Bind to an already-opened, owner-scoped :class:`WorkspaceRoot`."""
        identity = root.identity
        return cls(owner_id=root.owner_id, device=identity.device, inode=identity.inode)


class IsolationCapability(BaseModel):
    """Immutable record of one trusted probe.

    Instances are minted by :class:`TrustedIsolationHost`; constructing one
    directly is only meaningful to tests of this data contract and confers no
    authority by itself, because admission reads the host's active record.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability_id: UUID
    backend: IsolationBackend
    platform: IsolationPlatform
    backend_instance_id: UUID
    configuration_generation: int = Field(ge=1)
    status: CapabilityStatus
    controls: frozenset[IsolationControl]
    evidence_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    verified_at: float
    expires_at: float
    workspace: WorkspaceBinding

    @model_validator(mode="after")
    def _expiry_is_ordered(self) -> Self:
        if not (math.isfinite(self.verified_at) and math.isfinite(self.expires_at)):
            raise ValueError("capability timestamps must be finite")
        if self.expires_at <= self.verified_at:
            raise ValueError("capability expiry must be after verification")
        return self


class IsolationRequest(BaseModel):
    """One isolated-code admission attempt.

    ``deadline`` is an absolute instant on the trusted host's monotonic clock,
    not a duration. ``configuration_generation`` is the generation the caller
    observed while resolving the request; a mismatch means the configuration
    changed between resolution and admission.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    execution_class: ExecutionClass
    workspace: WorkspaceBinding
    configuration_generation: int = Field(ge=1)
    deadline: float | None = Field(default=None, allow_inf_nan=False)

    @field_validator("deadline")
    @classmethod
    def _deadline_is_nonnegative(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("deadline must be a finite nonnegative monotonic instant")
        return value


class IsolationAdmissionDecision(BaseModel):
    """Immutable outcome of one admission evaluation.

    ``capability_id`` identifies the admitted evidence for later revalidation;
    it is deliberately omitted from :meth:`as_diagnostics`.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reason: IsolationDenialReason | None = None
    backend: IsolationBackend | None = None
    platform: IsolationPlatform | None = None
    required_controls: tuple[IsolationControl, ...]
    missing_controls: tuple[IsolationControl, ...] = ()
    configuration_generation: int
    capability_generation: int | None = None
    capability_id: UUID | None = None
    activation_revision: int = Field(ge=0)
    owner_match: bool = False
    workspace_match: bool = False
    evidence_present: bool = False

    @model_validator(mode="after")
    def _reason_matches_outcome(self) -> Self:
        if self.allowed != (self.reason is None):
            raise ValueError("allowed must be True exactly when reason is None")
        return self

    def as_diagnostics(self) -> dict[str, object]:
        """Return a JSON-safe, redacted operator view.

        No identifier, path or evidence digest is included: only stable enum
        values, generation numbers and identity-match booleans.
        """
        return {
            "contract_version": ISOLATION_ADMISSION_CONTRACT_VERSION,
            "allowed": self.allowed,
            "reason": None if self.reason is None else self.reason.value,
            "backend": None if self.backend is None else self.backend.value,
            "platform": None if self.platform is None else self.platform.value,
            "required_controls": [control.value for control in self.required_controls],
            "missing_controls": [control.value for control in self.missing_controls],
            "configuration_generation": self.configuration_generation,
            "capability_generation": self.capability_generation,
            "owner_match": self.owner_match,
            "workspace_match": self.workspace_match,
            "evidence_present": self.evidence_present,
        }


class TrustedIsolationHost:
    """Trusted host component that owns enforced-capability evidence.

    Constructed by trusted bootstrap code after a platform probe. It records
    probe results, tracks the active backend and the configuration generation,
    and revokes evidence when an operator or a configuration change requires
    re-verification. It performs no probing itself and makes no isolation
    claim: a ``VERIFIED`` record means a probe asserted the listed controls,
    not that this process can enforce them.
    """

    def __init__(
        self,
        *,
        platform: IsolationPlatform,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._platform = platform
        self._clock = clock
        self._generation = 1
        self._capabilities: dict[UUID, IsolationCapability] = {}
        self._active: UUID | None = None
        self._activation_revision = 0

    # -- read-only state ----------------------------------------------------

    @property
    def platform(self) -> IsolationPlatform:
        return self._platform

    @property
    def configuration_generation(self) -> int:
        return self._generation

    @property
    def activation_revision(self) -> int:
        return self._activation_revision

    def now(self) -> float:
        """Current instant on this host's injected monotonic clock."""
        return self._clock()

    @property
    def active_capability(self) -> IsolationCapability | None:
        """The currently activated evidence record, if any."""
        if self._active is None:
            return None
        return self._capabilities.get(self._active)

    # -- evidence lifecycle -------------------------------------------------

    def record_capability(
        self,
        *,
        backend: IsolationBackend,
        backend_instance_id: UUID,
        workspace: WorkspaceBinding,
        controls: Iterable[IsolationControl],
        evidence_sha256: str,
        status: CapabilityStatus = CapabilityStatus.VERIFIED,
        ttl_seconds: float = DEFAULT_CAPABILITY_TTL_SECONDS,
    ) -> IsolationCapability:
        """Record one probe result under the current configuration generation.

        The record is not activated by this call; ``activate`` is a separate
        trusted decision so a candidate or failed probe cannot be admitted by
        accident.
        """
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise IsolationEvidenceError("capability ttl must be a positive finite duration")
        verified_at = self.now()
        capability = IsolationCapability(
            capability_id=uuid4(),
            backend=backend,
            platform=self._platform,
            backend_instance_id=backend_instance_id,
            configuration_generation=self._generation,
            status=status,
            controls=frozenset(controls),
            evidence_sha256=evidence_sha256,
            verified_at=verified_at,
            expires_at=verified_at + ttl_seconds,
            workspace=workspace,
        )
        self._capabilities[capability.capability_id] = capability
        return capability

    def activate(self, capability_id: UUID) -> None:
        """Make one recorded capability the active backend for this host."""
        capability = self._capabilities.get(capability_id)
        if capability is None:
            raise IsolationEvidenceError("capability is not recorded by this host")
        if capability.platform is not self._platform:
            raise IsolationEvidenceError("capability platform does not match this host")
        if self._active != capability_id:
            self._active = capability_id
            self._activation_revision += 1

    def deactivate(self) -> None:
        """Withdraw the active backend; later admission fails closed."""
        if self._active is not None:
            self._active = None
            self._activation_revision += 1

    def revoke(self, capability_id: UUID) -> IsolationCapability:
        """Mark recorded evidence revoked; it can never be admitted again."""
        capability = self._capabilities.get(capability_id)
        if capability is None:
            raise IsolationEvidenceError("capability is not recorded by this host")
        revoked = capability.model_copy(update={"status": CapabilityStatus.REVOKED})
        self._capabilities[capability_id] = revoked
        return revoked

    def rotate_configuration(self) -> int:
        """Advance the configuration generation and return the new value.

        Existing evidence keeps its old generation, so it is no longer
        admissible: the active backend must be re-probed under the new
        configuration before untrusted code can run.
        """
        self._generation += 1
        return self._generation


class IsolationAdmission:
    """Fail-closed evaluator over a trusted host's active evidence."""

    def __init__(self, host: TrustedIsolationHost) -> None:
        self._host = host

    def decide(self, request: IsolationRequest) -> IsolationAdmissionDecision:
        """Evaluate one request without launching anything."""
        host = self._host
        now = host.now()

        if request.execution_class is not ExecutionClass.ISOLATED_CODE:
            # Trusted handlers and fixed-handler subprocesses are governed by
            # their own boundaries; they must never borrow an isolation grant.
            return self._decision(request, None, IsolationDenialReason.TRUSTED_HANDLER_ONLY, ())
        if request.deadline is not None and request.deadline <= now:
            return self._decision(request, None, IsolationDenialReason.DEADLINE_EXCEEDED, ())

        capability = host.active_capability
        if capability is None:
            return self._decision(request, None, IsolationDenialReason.NO_SUPPORTED_BACKEND, ())
        if capability.status is CapabilityStatus.CANDIDATE:
            return self._decision(
                request, capability, IsolationDenialReason.CANDIDATE_CAPABILITY, ()
            )
        if capability.status is CapabilityStatus.REVOKED:
            return self._decision(request, capability, IsolationDenialReason.CAPABILITY_REVOKED, ())
        if request.configuration_generation != host.configuration_generation:
            return self._decision(request, capability, IsolationDenialReason.STALE_GENERATION, ())
        if capability.configuration_generation != host.configuration_generation:
            return self._decision(request, capability, IsolationDenialReason.STALE_GENERATION, ())
        if now >= capability.expires_at:
            return self._decision(request, capability, IsolationDenialReason.EXPIRED_CAPABILITY, ())
        if request.workspace.owner_id != capability.workspace.owner_id:
            return self._decision(request, capability, IsolationDenialReason.OWNER_MISMATCH, ())
        if (
            request.workspace.device != capability.workspace.device
            or request.workspace.inode != capability.workspace.inode
        ):
            return self._decision(request, capability, IsolationDenialReason.WORKSPACE_MISMATCH, ())

        missing = tuple(
            control
            for control in CONTROL_ORDER
            if control in REQUIRED_ISOLATION_CONTROLS and control not in capability.controls
        )
        if missing:
            return self._decision(
                request, capability, IsolationDenialReason.MISSING_CONTROL, missing
            )
        return self._decision(request, capability, None, ())

    def revalidate(
        self,
        decision: IsolationAdmissionDecision,
        request: IsolationRequest,
    ) -> IsolationAdmissionDecision:
        """Re-check an admitted decision immediately before launch.

        Returns the original denial unchanged, the current denial if the host
        state changed, or :attr:`IsolationDenialReason.BACKEND_NOT_ACTIVE` when
        a different backend instance became active between decision and launch.
        """
        if not decision.allowed:
            return decision
        current = self.decide(request)
        if not current.allowed:
            return current
        if (
            current.capability_id != decision.capability_id
            or current.activation_revision != decision.activation_revision
        ):
            return self._decision(
                request,
                self._host.active_capability,
                IsolationDenialReason.BACKEND_NOT_ACTIVE,
                (),
            )
        return current

    def require(self, request: IsolationRequest) -> IsolationAdmissionDecision:
        """Return the admitted decision or raise a typed, redacted error."""
        decision = self.decide(request)
        if not decision.allowed:
            raise IsolationNotAdmittedError(decision)
        return decision

    # -- internals ----------------------------------------------------------

    def _decision(
        self,
        request: IsolationRequest,
        capability: IsolationCapability | None,
        reason: IsolationDenialReason | None,
        missing: tuple[IsolationControl, ...],
    ) -> IsolationAdmissionDecision:
        owner_match = (
            capability is not None and request.workspace.owner_id == capability.workspace.owner_id
        )
        workspace_match = (
            capability is not None
            and owner_match
            and request.workspace.device == capability.workspace.device
            and request.workspace.inode == capability.workspace.inode
        )
        return IsolationAdmissionDecision(
            allowed=reason is None,
            reason=reason,
            backend=None if capability is None else capability.backend,
            platform=None if capability is None else capability.platform,
            required_controls=CONTROL_ORDER,
            missing_controls=missing,
            configuration_generation=request.configuration_generation,
            capability_generation=(
                None if capability is None else capability.configuration_generation
            ),
            capability_id=None if capability is None else capability.capability_id,
            activation_revision=self._host.activation_revision,
            owner_match=owner_match,
            workspace_match=workspace_match,
            evidence_present=capability is not None,
        )


__all__ = [
    "CONTROL_ORDER",
    "DEFAULT_CAPABILITY_TTL_SECONDS",
    "ISOLATION_ADMISSION_CONTRACT_VERSION",
    "REQUIRED_ISOLATION_CONTROLS",
    "CapabilityStatus",
    "ExecutionClass",
    "IsolationAdmission",
    "IsolationAdmissionDecision",
    "IsolationBackend",
    "IsolationCapability",
    "IsolationControl",
    "IsolationDenialReason",
    "IsolationEvidenceError",
    "IsolationNotAdmittedError",
    "IsolationPlatform",
    "IsolationRequest",
    "TrustedIsolationHost",
    "WorkspaceBinding",
]
