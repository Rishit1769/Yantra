"""Frozen contracts for distributed task coordination (YANTRA v1 F20).

Every model is immutable and rejects unknown fields. Credentials never appear
in task envelopes or leases: enrollment carries only a :class:`CredentialRef`
reference URI that is resolved at the authorized execution boundary, never a
raw secret.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.runtime.admission import ResourceVector

#: Capability scopes a worker credential may carry.
CLAIM_SCOPE = "distributed:claim"
HEARTBEAT_SCOPE = "distributed:heartbeat"
EFFECT_SCOPE = "distributed:effect"
SETTLE_SCOPE = "distributed:settle"

_ALLOWED_REF_SCHEMES = frozenset({"vault", "secret", "keyring", "credential"})
_REF_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*://[^\s]+$")
_SCOPE_PATTERN = re.compile(r"^[a-z][a-z0-9:._-]{0,63}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class DistributedModel(BaseModel):
    """Common frozen, extra-forbid base for distributed contracts."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskStatus(StrEnum):
    """Lifecycle of a coordinated task."""

    PENDING = "pending"
    LEASED = "leased"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class LeaseState(StrEnum):
    """Lifecycle of one claim lease."""

    ACTIVE = "active"
    EXPIRED = "expired"
    RELEASED = "released"
    CANCELLED = "cancelled"


class EffectState(StrEnum):
    """Lifecycle of one externally consequential effect."""

    IN_FLIGHT = "in_flight"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NOT_EXECUTED = "not_executed"


class ReconcileResolution(StrEnum):
    """Owner-supplied resolution of an outcome-unknown effect."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NOT_EXECUTED = "not_executed"


class CredentialRef(DistributedModel):
    """Scoped reference to a credential; never the raw secret itself."""

    uri: str = Field(min_length=1, max_length=512)
    scopes: frozenset[str]
    expires_at: float | None = Field(default=None, allow_inf_nan=False)

    @field_validator("uri")
    @classmethod
    def uri_is_a_reference(cls, value: str) -> str:
        if not _REF_PATTERN.fullmatch(value):
            raise ValueError("credential must be a reference URI such as vault://...")
        scheme = value.split("://", 1)[0]
        if scheme not in _ALLOWED_REF_SCHEMES:
            raise ValueError("credential reference scheme is not supported")
        return value

    @field_validator("scopes")
    @classmethod
    def scopes_are_bounded(cls, value: frozenset[str]) -> frozenset[str]:
        if not value:
            raise ValueError("credential must carry at least one scope")
        for scope in value:
            if scope == "*" or not _SCOPE_PATTERN.fullmatch(scope):
                raise ValueError("credential scope is invalid or unbounded")
        return value

    @field_validator("expires_at")
    @classmethod
    def expiry_is_finite(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError("credential expiry must be a finite nonnegative instant")
        return value


class WorkerIdentity(DistributedModel):
    """Owner-scoped identity a worker enrolls under."""

    worker_id: UUID
    owner_id: UUID
    name: str = Field(min_length=1, max_length=128)


class CapabilityManifest(DistributedModel):
    """Declared and verification-flagged worker capabilities and tools."""

    capabilities: frozenset[str] = frozenset()
    tools: frozenset[str] = frozenset()
    verified: bool = False

    @field_validator("capabilities", "tools")
    @classmethod
    def entries_are_nonempty(cls, value: frozenset[str]) -> frozenset[str]:
        for entry in value:
            if not entry or len(entry) > 128:
                raise ValueError("capability and tool names must be bounded nonempty strings")
        return value

    def digest(self) -> str:
        """Return a stable sha256 digest of the manifest contents."""
        canonical = json.dumps(
            {
                "capabilities": sorted(self.capabilities),
                "tools": sorted(self.tools),
                "verified": self.verified,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class WorkerLimits(DistributedModel):
    """Worker resource capacity and concurrency ceiling."""

    capacity: ResourceVector
    max_concurrent_tasks: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def capacity_is_nonzero(self) -> WorkerLimits:
        if self.capacity.is_zero():
            raise ValueError("worker capacity must reserve at least one resource")
        return self


class EnrollmentRequest(DistributedModel):
    """Owner-approved worker enrollment evidence and credential reference."""

    identity: WorkerIdentity
    manifest: CapabilityManifest
    limits: WorkerLimits
    credential: CredentialRef
    approved_by_owner: bool = False


class WorkerEnrollment(DistributedModel):
    """Result of a successful enrollment or credential rotation."""

    worker_id: UUID
    owner_id: UUID
    credential_id: UUID
    credential_ref: CredentialRef
    generation: int = Field(ge=1)
    manifest_digest: str
    enrolled_at: float


class ArtifactRef(DistributedModel):
    """Scoped artifact transfer reference with expiry and content hash."""

    artifact_id: str = Field(min_length=1, max_length=128)
    uri: str = Field(min_length=1, max_length=1024)
    sha256: str
    expires_at: float = Field(allow_inf_nan=False)
    scope: str = Field(min_length=1, max_length=128)
    lineage: tuple[str, ...] = ()

    @field_validator("sha256")
    @classmethod
    def sha256_is_hex(cls, value: str) -> str:
        if not _SHA256_PATTERN.fullmatch(value):
            raise ValueError("artifact sha256 must be 64 lowercase hex characters")
        return value

    @field_validator("expires_at")
    @classmethod
    def expiry_is_finite(cls, value: float) -> float:
        if not math.isfinite(value) or value < 0:
            raise ValueError("artifact expiry must be a finite nonnegative instant")
        return value


class TaskDefinition(DistributedModel):
    """Definition snapshot and allocation a coordinator may assign to a worker."""

    owner_id: UUID
    run_id: UUID
    task_id: UUID
    definition_digest: str = Field(min_length=1, max_length=128)
    allowed_tools: frozenset[str] = frozenset()
    resource_reservation: ResourceVector
    deadline: float = Field(allow_inf_nan=False)
    policy_epoch: int = Field(default=0, ge=0)
    artifact_refs: tuple[ArtifactRef, ...] = ()
    required_capabilities: frozenset[str] = frozenset()

    @field_validator("resource_reservation")
    @classmethod
    def reservation_is_nonzero(cls, value: ResourceVector) -> ResourceVector:
        if value.is_zero():
            raise ValueError("task reservation must reserve at least one resource")
        return value

    @field_validator("deadline")
    @classmethod
    def deadline_is_positive_finite(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError("task deadline must be a finite positive monotonic instant")
        return value


class TaskEnvelope(DistributedModel):
    """Scoped, immutable task envelope handed to a claiming worker.

    The envelope deliberately carries no credential, token or secret fields;
    credentials are resolved at the authorized execution boundary instead.
    """

    owner_id: UUID
    run_id: UUID
    task_id: UUID
    definition_digest: str = Field(min_length=1, max_length=128)
    allowed_tools: frozenset[str] = frozenset()
    resource_reservation: ResourceVector
    deadline: float = Field(allow_inf_nan=False)
    policy_epoch: int = Field(default=0, ge=0)
    artifact_refs: tuple[ArtifactRef, ...] = ()
    required_capabilities: frozenset[str] = frozenset()
    fence: int = Field(ge=1)

    @classmethod
    def from_definition(cls, definition: TaskDefinition, *, fence: int) -> TaskEnvelope:
        """Build the exact envelope for one claim fence."""
        return cls(
            owner_id=definition.owner_id,
            run_id=definition.run_id,
            task_id=definition.task_id,
            definition_digest=definition.definition_digest,
            allowed_tools=definition.allowed_tools,
            resource_reservation=definition.resource_reservation,
            deadline=definition.deadline,
            policy_epoch=definition.policy_epoch,
            artifact_refs=definition.artifact_refs,
            required_capabilities=definition.required_capabilities,
            fence=fence,
        )


class LeaseView(DistributedModel):
    """Authoritative view of one claim lease."""

    lease_id: UUID
    task_id: UUID
    worker_id: UUID
    fence: int = Field(ge=1)
    state: LeaseState
    claimed_at: float
    expires_at: float


class TaskRecord(DistributedModel):
    """Authoritative coordinator task state."""

    task_id: UUID
    definition: TaskDefinition
    fence: int = Field(default=0, ge=0)
    status: TaskStatus = TaskStatus.PENDING
    lease: LeaseView | None = None
    result_digest: str | None = None
    created_at: float
    updated_at: float


class EffectRecord(DistributedModel):
    """Authoritative record of one authorized effect attempt."""

    effect_id: UUID
    task_id: UUID
    lease_id: UUID
    fence: int = Field(ge=1)
    state: EffectState
    authorized_at: float
    resolved_at: float | None = None


class SettleReceipt(DistributedModel):
    """CAS settlement receipt with released unused allocation."""

    task_id: UUID
    lease_id: UUID
    fence: int = Field(ge=1)
    result_digest: str
    reservation: ResourceVector
    consumed: ResourceVector
    released: ResourceVector
    completed_at: float


class CreditInfo(DistributedModel):
    """Credential reference record held by the coordinator (never a secret)."""

    credential_id: UUID
    worker_id: UUID
    generation: int = Field(ge=1)
    ref: CredentialRef
    issued_at: float
    revoked: bool = False
