# PostgreSQL worker leases

Status: implemented in `infra/persistence-service` and tested against a disposable
PostgreSQL 16.16 instance. This is a fenced claim/renewal port for one existing
task. It is not a worker runner, does not execute effects and does not advertise
the `distributedLeases` capability.

## Scope

The optional Prisma/PostgreSQL service owns one authenticated route:

```
POST /v1/workers/leases
```

It claims or renews a `WorkerLease` row (`worker_lease`) for an existing `Task`
in the authenticated owner/tenant scope (dream_build.md 12.3, 12.6, 12.7.1).
The route is transport-neutral: the deployment terminates TLS and supplies a
verified workload identity from the bearer credential. No body field grants
ownership.

Prerequisites:

- The owner, session, run and task rows already exist. The service exposes no
  task-creation route, so a worker gateway must provision the task through an
  authorized path before asking for a lease.
- The caller holds the dedicated scope `leases:write`. Session and event scopes
  do not imply lease authority.

## Wire contract

The versioned artifact is `infra/persistence-service/contracts/openapi.v1.json`.
`npm run check:contract` dispatches the real handler against the published
request/response schemas.

Request:

```json
{
  "schemaVersion": "yantra.worker-lease.v1",
  "action": "claim",
  "taskId": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
  "durationSeconds": 300
}
```

- `schemaVersion` is optional; `"1"` and `"yantra.worker-lease.v1"` are
  accepted.
- `action` is `claim` or `renew`.
- `taskId` is a UUID. There is no run or owner path.
- `durationSeconds` is a finite integer from 1 to 3600.
- `fencingVersion` is required for `renew` and must be absent for `claim`.
- `workerId` is not an accepted field. The worker is the authenticated
  `subjectId`; supplying a body `workerId` is a 400.
- An optional `ownerId`/`tenantId` assertion is cross-checked against the
  verified identity and never grants access.

Response (200):

```json
{
  "schemaVersion": "1",
  "lease": {
    "leaseId": "bbbbbbb1-bbbb-4bbb-8bbb-bbbbbbbbbbb1",
    "taskId": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    "workerId": "workload-subject",
    "fencingVersion": 1,
    "expiresAt": "2026-12-02T00:05:00.000Z",
    "action": "claimed"
  }
}
```

`action` is `claimed` for a fresh or post-expiry acquisition and `renewed` for
an extension of the exact active worker/fence pair. The response does not echo
owner or tenant.

## Semantics

Claim:

- The task must exist under the authenticated owner and tenant. An absent task
  and a task owned by another scope are the same 404.
- Only a `PENDING` or `RUNNING` task is claimable. Terminal tasks conflict. A
  `RUNNING` task stays claimable so an expired worker's task can be taken over.
- If the newest lease is still unexpired, the claim conflicts. A live lease is
  never stolen; the holder must renew.
- Otherwise a new lease row is inserted with `fencingVersion = latest + 1`
  (1 when the task has never been leased).
- The previous lease row is retained, so the fencing history stays monotonic on
  the single task row.
- Expiry is compared against PostgreSQL `clock_timestamp()` read after the task
  row lock is held; the caller's clock is never consulted.

Renew:

- The task must be non-terminal (`PENDING`, `RUNNING`, `WAITING_FOR_CHILDREN`, …).
  Renewing a `COMPLETED`, `FAILED` or `CANCELLED` task conflicts.
- The presented lease must be the newest generation for the task: the exact
  `(taskId, ownerId, tenantId, workerId, fencingVersion)` tuple must match the
  highest `fencingVersion` row. A superseded lower generation cannot renew even
  if its `expires_at` has not passed.
- A stale, expired or wrong-worker/wrong-fence renewal is 409. An expired lease
  is never resurrected; the task must be reclaimed with a higher fence.
- A successful renewal updates `expires_at` on the same lease row and keeps the
  same `leaseId` and `fencingVersion`.
- The new `expires_at` is `clock_timestamp() + durationSeconds`, measured after
  the task row lock by the storage authority.

## Transaction and fencing design

Each claim/renewal runs in one `SERIALIZABLE` Prisma interactive transaction:

1. Lock the exact owner/tenant task row with `SELECT ... FOR UPDATE`, which also
   makes an absent/foreign task a single not-found result. Locking first means a
   request that waited behind another transaction measures its window from the
   instant it can proceed.
2. Read the wall clock with `SELECT clock_timestamp()`. Unlike `now()` this
   advances across the wait, so a blocked claim cannot publish an
   already-expired lease.
3. Read the newest lease for that task and decide claim or renewal against
   database time and the newest fencing generation.
4. Insert or compare-and-set `expires_at`; `created_at` uses the same post-lock
   clock value.

`worker_lease (task_id, fencing_version)` is unique, so two independent
connections cannot commit the same fence. A losing insert surfaces as a unique
conflict, is retried, and the retry observes the winner's live lease and returns
409. Competing renewals use `updateMany` conditioned on the exact lease ID,
worker, fence and an unexpired `expires_at`; a zero row count is 409.

No migration was added for this feature. The initial migration already defines
`worker_lease` with the unique fence index, the task/owner/tenant foreign key
and the expiry indexes. The init and run-transition-receipt checksums are
unchanged.

## Capability negotiation

`GET /v1/capabilities` still returns `distributedLeases: false`. That flag means
every protected write is fenced, which is not true yet. The lease route is
implemented and this document must not be read as advertising full distributed
lease support. Flip the flag only with code and tests that prove the complete
fenced surface.

## Verification

From `infra/persistence-service`:

```bash
npm run check
npm test
```

Unit and contract coverage:

- handler scope enforcement and body-worker rejection;
- claim/renew parsing and finite duration bounds;
- foreign/absent task parity;
- conflict mapping for stale, expired, wrong-worker and wrong-fence renewals;
- OpenAPI request/response fixtures and schema-negative cases.

Live PostgreSQL coverage is opt-in and skipped without a fixture URL:

```bash
YANTRA_FIXTURE_POSTGRES_URL=postgresql://... npm test
```

`tests/prisma-live.test.mjs` then verifies against a migrated disposable
instance:

- concurrent claims from two independent clients produce exactly one lease;
- expiry is derived from database time, not the Node clock;
- a claim that waits on the task row lock past its duration still publishes an
  unexpired lease (post-lock `clock_timestamp()`, not transaction-start `now()`);
- delayed renewal after the authority deadline conflicts;
- expired-lease renewal conflicts, takeover advances the fence and stale fences
  cannot renew;
- a superseded lower fencing generation cannot renew even before it expires;
- wrong worker, third-worker takeover, terminal-task claim and terminal-task
  renewal conflict;
- foreign owner/tenant claim and renewal are 404.

The live suite creates disposable owner/session/run/task rows and does not start
workers, call models, perform external effects or touch any network beyond the
configured local database.

## Known limitations

- One task at a time; there is no batch claim, lease listing or automatic
  reaping of expired rows.
- Task lifecycle transitions are not part of this route. Claiming does not mark
  a task `RUNNING`, and completion/cancellation is owned elsewhere.
- No Python `Storage` client method or shared contract suite entry exists yet, so
  the Python runtime does not consume this port.
- The `distributedLeases` capability stays false until every protected write is
  verified fenced.
