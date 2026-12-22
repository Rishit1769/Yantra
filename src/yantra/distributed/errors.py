"""Typed errors for distributed worker coordination."""

from __future__ import annotations

from uuid import UUID

from yantra.core.errors import YantraError


class DistributedError(YantraError):
    """Base class for distributed coordination errors."""

    code = "distributed_error"


class EnrollmentError(DistributedError):
    """Worker enrollment was rejected."""

    code = "enrollment_error"


class WorkerNotFoundError(DistributedError):
    """No worker with this identity is enrolled."""

    code = "worker_not_found"

    def __init__(self, message: str, *, worker_id: UUID) -> None:
        self.worker_id = worker_id
        super().__init__(message)


class WorkerAlreadyEnrolledError(DistributedError):
    """A worker with this identity is already enrolled."""

    code = "worker_already_enrolled"

    def __init__(self, message: str, *, worker_id: UUID) -> None:
        self.worker_id = worker_id
        super().__init__(message)


class WorkerRevokedError(DistributedError):
    """The worker or its credential was revoked or rotated away."""

    code = "worker_revoked"

    def __init__(self, message: str, *, worker_id: UUID) -> None:
        self.worker_id = worker_id
        super().__init__(message)


class CredentialRevokedError(WorkerRevokedError):
    """The presented credential reference is no longer the active one."""

    code = "credential_revoked"


class CredentialExpiredError(WorkerRevokedError):
    """The presented credential reference passed its expiry."""

    code = "credential_expired"


class CredentialScopeError(WorkerRevokedError):
    """The presented credential lacks the required scope."""

    code = "credential_scope"


class IncompatibleWorkerError(DistributedError):
    """The worker cannot satisfy the task's capability or resource needs."""

    code = "incompatible_worker"

    def __init__(self, message: str, *, reasons: tuple[str, ...]) -> None:
        self.reasons = reasons
        super().__init__(message)


class DuplicateTaskError(DistributedError):
    """A task with this identifier is already registered."""

    code = "duplicate_task"

    def __init__(self, message: str, *, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(message)


class TaskNotFoundError(DistributedError):
    """No task with this identifier is registered."""

    code = "task_not_found"

    def __init__(self, message: str, *, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(message)


class TaskNotClaimableError(DistributedError):
    """The task is already settled or cancelled."""

    code = "task_not_claimable"

    def __init__(self, message: str, *, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(message)


class TaskDeadlineExceededError(DistributedError):
    """The task's absolute deadline passed before the operation."""

    code = "task_deadline_exceeded"

    def __init__(self, message: str, *, task_id: UUID, deadline: float) -> None:
        self.task_id = task_id
        self.deadline = deadline
        super().__init__(message)


class ArtifactExpiredError(DistributedError):
    """An artifact reference on the task passed its expiry."""

    code = "artifact_expired"

    def __init__(self, message: str, *, artifact_id: str) -> None:
        self.artifact_id = artifact_id
        super().__init__(message)


class DuplicateClaimError(DistributedError):
    """Another live lease already holds the task."""

    code = "duplicate_claim"

    def __init__(self, message: str, *, task_id: UUID, worker_id: UUID) -> None:
        self.task_id = task_id
        self.worker_id = worker_id
        super().__init__(message)


class StaleFenceError(DistributedError):
    """The presented fence/lease is not the current authoritative one."""

    code = "stale_fence"

    def __init__(
        self,
        message: str,
        *,
        task_id: UUID,
        lease_id: UUID,
        fence: int,
        current_fence: int,
    ) -> None:
        self.task_id = task_id
        self.lease_id = lease_id
        self.fence = fence
        self.current_fence = current_fence
        super().__init__(message)


class LeaseExpiredError(DistributedError):
    """The presented lease expired before this operation."""

    code = "lease_expired"

    def __init__(self, message: str, *, task_id: UUID, lease_id: UUID, fence: int) -> None:
        self.task_id = task_id
        self.lease_id = lease_id
        self.fence = fence
        super().__init__(message)


class TaskCancelledError(DistributedError):
    """The task was cancelled; the lease may not dispatch or commit."""

    code = "task_cancelled"

    def __init__(self, message: str, *, task_id: UUID) -> None:
        self.task_id = task_id
        super().__init__(message)


class ReassignmentBlockedError(DistributedError):
    """Unreconciled unknown effects block reassignment of this task."""

    code = "reassignment_blocked"

    def __init__(self, message: str, *, task_id: UUID, effect_ids: tuple[UUID, ...]) -> None:
        self.task_id = task_id
        self.effect_ids = effect_ids
        super().__init__(message)


class QueueSaturatedError(DistributedError):
    """The bounded pending-task queue is at its capacity."""

    code = "queue_saturated"

    def __init__(self, message: str, *, limit: int) -> None:
        self.limit = limit
        super().__init__(message)


class DuplicateEffectError(DistributedError):
    """An effect identifier was already used for this task."""

    code = "duplicate_effect"

    def __init__(self, message: str, *, task_id: UUID, effect_id: UUID) -> None:
        self.task_id = task_id
        self.effect_id = effect_id
        super().__init__(message)


class UnknownEffectError(DistributedError):
    """No effect with this identifier was authorized for the task."""

    code = "unknown_effect"

    def __init__(self, message: str, *, task_id: UUID, effect_id: UUID) -> None:
        self.task_id = task_id
        self.effect_id = effect_id
        super().__init__(message)


class EffectNotActiveError(DistributedError):
    """The effect is not in a state that permits this operation."""

    code = "effect_not_active"

    def __init__(self, message: str, *, task_id: UUID, effect_id: UUID) -> None:
        self.task_id = task_id
        self.effect_id = effect_id
        super().__init__(message)


class InFlightEffectUnknownError(DistributedError):
    """An in-flight effect became unknown and must be reconciled."""

    code = "in_flight_effect_unknown"

    def __init__(self, message: str, *, task_id: UUID, effect_ids: tuple[UUID, ...]) -> None:
        self.task_id = task_id
        self.effect_ids = effect_ids
        super().__init__(message)


class InvalidAllocationError(DistributedError):
    """A reported consumed allocation exceeds the reserved vector."""

    code = "invalid_allocation"
