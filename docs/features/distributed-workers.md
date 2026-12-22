# Distributed workers

## Overview
YANTRA v1 F20 distributed task coordination core for approved spec sections 26.2, 26.4.1 and 26.5 (first paragraph). Implements leased, fenced task claims, worker enrollment with scoped credential references, compatibility-checked assignment, effect authorization, CAS settlement, cancellation propagation, bounded queues and reconciliation of outcome-unknown effects.

Status: the local reference implementation (`src/yantra/distributed/`) is in-memory only; a PostgreSQL-authoritative `LeaseStore` is also implemented over the optional persistence service (`PostgresLeaseStore` in `src/yantra/distributed/postgres_store.py`). The `LeaseStore` protocol is async and CAS-oriented; `InMemoryLeaseStore` is implemented and unit-tested for single-host and test use. The optional PostgreSQL arm requires a migrated service database and an authenticated service origin; no PostgreSQL driver or database credential is exposed to the Python runtime. No network services, Postgres or Redis are required by the default runtime slice.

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
- `src/yantra/distributed/postgres_store.py`: `PostgresLeaseStore`, the PostgreSQL-authoritative implementation of `LeaseStore` over the persistence service's authenticated wire API. It requires HTTPS, keeps TLS verification on, ignores ambient proxies, uses a per-request injected workload bearer token, bounds bodies/waits and validates strict response schemas. Every mutation returns the same typed `Code` results as the in-memory store; duplicate task registration maps to `DuplicateTaskError`.
- `infra/persistence-service`: migration `20261202070000_distributed_coordination` adds owner/tenant-scoped `coordination_task`, `coordination_lease` and `coordination_effect` tables. Custom SQL constraints enforce strictly increasing fences per task (triggers), a single ACTIVE lease per task (partial unique index), and valid fence/state bounds. Prisma store methods implement the CAS transitions in serializable transactions with per-task row locks; authenticated v1 routes expose every `LeaseStore` method under the `leases:write` scope and report stale fences/expired leases/duplicate claims as typed results rather than HTTP conflicts.
- `src/yantra/distributed/errors.py`: typed error hierarchy.
- Reuses `yantra.runtime.admission.ResourceVector` for reservations and limits without modifying it. Outcome-unknown handling follows the same conservative principle as `yantra.runtime.durable_effects` (no blind replay; reconcile before continuing).

## Persistence
`InMemoryLeaseStore` remains the zero-infrastructure reference store. `PostgresLeaseStore` shares the same CAS semantics using the optional persistence service as the authoritative durable coordinator. Redis is not used. The database holds tasks, fenced leases with expiry and effects with state including `outcome_unknown`; every read and write is scoped to the authenticated owner/tenant identity.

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
- The PostgreSQL arm requires deploying/configuring the optional persistence service (with its migrated database) and injecting a workload token supplier; a misconfigured or capability-less service fails closed with 503.
- The Python `PostgresLeaseStore` transport is exercised end-to-end only by the opt-in live fixture (`YANTRA_FIXTURE_POSTGRES_URL` / `scripts/verify-postgres-fixture.sh`); the default test run exercises the shared scenarios against memory only unless the fixture is supplied.
- `Coordinator` uses one in-process asyncio lock around mutations; the store protocol itself is CAS-oriented and the PostgreSQL implementation serializes each task's CAS in a database transaction with row locks.
- Credential scope names are defined by this module (`distributed:*`); integration with the existing security credential manager is not wired yet.
- Worker transport/relay, artifact byte transfer and owner/worker identity provider binding are out of scope for this slice.
- Requeueing an expired or reconciled task intentionally does not consume the queue-limit admission slot (the bound applies to newly registered work).

## Testing
`tests/unit/test_v1_distributed.py` covers stale worker settle/authorize after reassignment, concurrent split-lease claims with exactly one winner, duplicate claim rejection, network partition/missed heartbeat expiry, in-flight effect becoming unknown and blocking reassignment until reconciliation, settle with in-flight effects, strictly increasing fences across reassignment, envelope credential-field absence and extra-field rejection, incompatible worker capability/resource/concurrency checks, revoked/rotated/expired/scoped credential enforcement, enrollment approval/manifest validation, cancellation propagation, bounded queue saturation, and allocation release on settle and cleanup.

`tests/unit/test_v1_distributed_store_parity.py` runs shared store scenarios against `InMemoryLeaseStore` always and against `PostgresLeaseStore` when the live fixture environment is present: stale fence after reassignment, split-lease concurrent claims, duplicate claim, expiry/cleanup, and unknown-effect blocking/reconciliation.

`infra/persistence-service/tests/coordination-route.test.mjs` covers route authentication/scope, validation, identity checks, typed 200 results and fail-closed 503; `coordination-store.test.mjs` covers the live Prisma coordination store when the fixture URL is present. `scripts/verify-postgres-fixture.sh` runs both the Node suite and the Python distributed-store parity against a fresh disposable PostgreSQL.

## Dependencies
`yantra.runtime.admission.ResourceVector`, `yantra.core.errors.YantraError`, Pydantic v2, the existing optional HTTPX client dependency and the standard library. No new dependencies.
