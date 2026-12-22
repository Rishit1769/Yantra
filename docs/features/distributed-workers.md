# Distributed workers

## Overview
YANTRA v1 F20 distributed task coordination core for approved spec sections 26.2, 26.4.1 and 26.5 (first paragraph). Implements leased, fenced task claims, worker enrollment with scoped credential references, compatibility-checked assignment, effect authorization, CAS settlement, cancellation propagation, bounded queues and reconciliation of outcome-unknown effects.

Status: in-memory reference implementation (`src/yantra/distributed/`). The `LeaseStore` protocol is async and CAS-oriented; `InMemoryLeaseStore` is implemented and unit-tested for single-host and test use. A PostgreSQL-backed durable store is planned and not yet implemented. No network services, Postgres or Redis are required by this slice.

## Functional requirements
1. Trusted worker enrollment requires an owner-approved identity (`approved_by_owner=True`), a verified capability manifest (`verified=True`), resource limits and a scoped credential *reference* (`vault://`, `secret://`, `keyring://` or `credential://` URI; never a raw secret). Credential rotation revokes the old reference; worker revocation invalidates all credentials.
2. Worker credentials carry explicit capability scopes: `distributed:claim`, `distributed:heartbeat`, `distributed:effect` and `distributed:settle`. Each coordinator operation requires its matching scope. Expiry of a referenced credential is enforced against the coordinator clock.
3. `TaskEnvelope` is frozen and extra-forbid. It carries owner, run/task identifiers, definition snapshot digest, allowed tools, resource reservation, absolute monotone deadline, policy epoch, scoped artifact references (with scope, sha256 and expiry) and a monotonically increasing `fence`. It carries no credential, secret or token fields.
4. `Coordinator.claim_task` / `claim_next` assign only compatible tasks: required capabilities, allowed tools, remaining worker resource capacity and `max_concurrent_tasks` are checked before the CAS claim. A claim persists the lease expiry and the next strictly increasing fence, including after expiry and reassignment.
5. `heartbeat` renews within the task deadline (lease expiry is clamped to the task deadline). Missed heartbeats (network partition) expire the lease, release its allocation and return the task to pending, or to reconciliation-required when an effect was in flight.
6. `authorize_effect` and `settle` validate the live lease and current fence against the authoritative store, so a stale worker cannot dispatch a new effect or commit state after reassignment. Stale results surface as typed `StaleFenceError` / `LeaseExpiredError` / `TaskCancelledError`.
7. An effect recorded in flight when the lease is lost (expiry, cleanup, cancellation or a settle with unresolved in-flight effects) becomes `OUTCOME_UNKNOWN`, and the task is blocked for reassignment (`ReassignmentBlockedError`) until `reconcile_effect` resolves it to `succeeded`, `failed` or `not_executed`. Unknown effects are never blindly replayed and late reports from stale workers are rejected.
8. `settle` uses CAS, records the result digest, releases the full worker allocation after completion and reports `reservation`, `consumed` and `released` unused allocation. Cleanup of expired leases releases allocations too.
9. `cancel_task` revokes the active lease, stops new effects, releases its allocation and propagates cancellation to the worker through `WorkerLease.wait_for_cancellation()` / `cancelled`.
10. `register_task` enforces a bounded pending queue (`queue_limit`) and raises typed `QueueSaturatedError` under backpressure.

## Architecture
- `src/yantra/distributed/models.py`: frozen, extra-forbid Pydantic contracts and enums for credentials, manifests, limits, enrollment, artifact refs, task definitions, task envelopes, lease/task/effect records, settle receipts and reconciliation resolutions.
- `src/yantra/distributed/store.py`: `LeaseStore` async protocol and `InMemoryLeaseStore`. Every mutation is conditional on `(task_id, fence, lease_id)` and returns a typed `ClaimResult`, `LeaseResult`, `EffectResult`, `SettleResult`, `CancelResult`, `ExpireResult` or `ReconcileResult` with a `Code`; stale fences are reported as codes rather than exceptions at the store layer.
- `src/yantra/distributed/coordinator.py`: `Coordinator` orchestrates enrollment, credential lifecycle, allocation accounting, compatibility, bounded queueing, expiry cleanup, cancellation signals and reconciliation. `WorkerLease` is the worker-side handle for the immutable envelope and scoped lease operations; its public methods raise typed `DistributedError` subclasses.
- `src/yantra/distributed/errors.py`: typed error hierarchy.
- Reuses `yantra.runtime.admission.ResourceVector` for reservations and limits without modifying it. Outcome-unknown handling follows the same conservative principle as `yantra.runtime.durable_effects` (no blind replay; reconcile before continuing).

## Persistence
In-memory only in this slice (`InMemoryLeaseStore`). PostgreSQL-backed durable coordination is planned behind the same CAS-oriented `LeaseStore` protocol. Redis is not required.

## Configuration
`Coordinator(store, *, clock=time.monotonic, default_lease_ttl=30.0, queue_limit=64)`. The clock is injectable so expiry, deadlines and credential expiry are deterministic in tests. No new dependencies.

## Security
- Credential references are validated as reference URIs with an allowed scheme and non-empty, non-wildcard scopes; raw secrets are rejected.
- Enrollment fails closed without owner approval or a verified capability manifest.
- Rotation revokes the previous credential reference; revocation stops all coordinator operations for that worker.
- Task envelopes reject unknown fields (including any `credentials` field) and contain no secret material.
- Artifact references carry scope, expiry, sha256 and optional lineage; expired artifacts block claiming.
- In-flight external effects cannot be revoked by a fence; on lease loss they become outcome-unknown and require explicit reconciliation.

## Error handling
Typed errors: `EnrollmentError`, `WorkerNotFoundError`, `WorkerAlreadyEnrolledError`, `WorkerRevokedError` (with `CredentialRevokedError`, `CredentialExpiredError`, `CredentialScopeError`), `IncompatibleWorkerError`, `DuplicateTaskError`, `TaskNotFoundError`, `TaskNotClaimableError`, `TaskDeadlineExceededError`, `ArtifactExpiredError`, `DuplicateClaimError`, `StaleFenceError`, `LeaseExpiredError`, `TaskCancelledError`, `ReassignmentBlockedError`, `QueueSaturatedError`, `DuplicateEffectError`, `UnknownEffectError`, `EffectNotActiveError`, `InFlightEffectUnknownError`, `InvalidAllocationError`.

## Known limitations
- Postgres-backed `LeaseStore` is planned, not implemented; state is process-local and not shared across hosts yet.
- `Coordinator` uses one in-process asyncio lock around mutations; the store protocol itself is CAS-oriented for a future durable implementation.
- Credential scope names are defined by this module (`distributed:*`); integration with the existing security credential manager is not wired yet.
- Worker transport/relay, artifact byte transfer and owner/worker identity provider binding are out of scope for this slice.
- Requeueing an expired or reconciled task intentionally does not consume the queue-limit admission slot (the bound applies to newly registered work).

## Testing
`tests/unit/test_v1_distributed.py` covers stale worker settle/authorize after reassignment, concurrent split-lease claims with exactly one winner, duplicate claim rejection, network partition/missed heartbeat expiry, in-flight effect becoming unknown and blocking reassignment until reconciliation, settle with in-flight effects, strictly increasing fences across reassignment, envelope credential-field absence and extra-field rejection, incompatible worker capability/resource/concurrency checks, revoked/rotated/expired/scoped credential enforcement, enrollment approval/manifest validation, cancellation propagation, bounded queue saturation, and allocation release on settle and cleanup.

## Dependencies
`yantra.runtime.admission.ResourceVector`, `yantra.core.errors.YantraError`, Pydantic v2 and the standard library. No new dependencies.
