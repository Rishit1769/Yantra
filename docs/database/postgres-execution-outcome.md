# PostgreSQL tool execution outcomes

Status: implemented in `infra/persistence-service` and exercised by live
PostgreSQL tests behind `YANTRA_FIXTURE_POSTGRES_URL`. This is one settlement
port for a pre-admitted, already dispatched tool execution. It does not call
providers, run tools, store raw payloads or advertise new distributed
capabilities.

## Scope

The service exposes one authenticated route:

```
POST /v1/executions/{executionId}/outcome
```

The caller must hold the dedicated `executions:write` scope; session, event and
lease scopes do not imply settlement authority. `ownerId`/`tenantId` come from
the verified identity. A matching body assertion is cross-checked only. An
absent execution and an execution owned by another scope are the same 404.

Prerequisites, provisioned by an authorized path outside this route:

- an `Invocation` with `kind = TOOL` in the authenticated owner/tenant scope;
- a `ToolExecution` linked to that invocation, `status = DISPATCHED`.

The route never creates, admits, authorizes or dispatches an execution.

## Wire contract

The versioned artifact is `infra/persistence-service/contracts/openapi.v1.json`.
`npm run check:contract` dispatches the real handler against the published
schemas.

Request:

```json
{
  "schemaVersion": "yantra.execution-outcome.v1",
  "outcome": "failed",
  "expectedVersion": 0,
  "idempotencyKey": "run-42:tool-7:attempt-1"
}
```

- `schemaVersion` is optional; `"1"` and `"yantra.execution-outcome.v1"` are
  accepted.
- `outcome` is `succeeded`, `failed` or `unknown`.
- `expectedVersion` is the version the caller observed. A dispatched execution
  is version `0`; the single committed settlement is version `1`.
- `idempotencyKey` is 1-128 characters matching
  `[A-Za-z0-9][A-Za-z0-9_.:-]*` and is unique per owner/tenant.
- `evidenceRef` is a bounded scheme-prefixed pointer. It is required for
  `succeeded`, rejected for `failed`/`unknown`, and is never a raw payload.
- There is no `workerId`, `invocationId`, `success` flag or free-form result
  field. Unknown fields are 400.

Response (200):

```json
{
  "schemaVersion": "1",
  "outcome": {
    "executionId": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1",
    "invocationId": "ffffffff-ffff-4fff-8fff-fffffffffff1",
    "status": "failed",
    "version": 1,
    "evidenceRef": null,
    "idempotencyKey": "run-42:tool-7:attempt-1",
    "requestDigest": "…64 hex…",
    "replayed": false,
    "committedAt": "2026-12-02T00:00:00.000Z"
  }
}
```

## Semantics

One `SERIALIZABLE` Prisma interactive transaction:

1. Lock the exact owner/tenant `tool_execution` row `FOR UPDATE`. An absent or
   foreign row is not found before any other check.
2. Resolve an existing receipt by `(ownerId, tenantId, idempotencyKey)` before
   state checks. The same key with the same canonical digest returns the
   original result with `replayed = true`; the same key with any changed field
   is a conflict.
3. For `succeeded`, require matching trusted evidence (see below).
4. Require `status = DISPATCHED` and `expectedVersion = 0`. A terminal execution
   never reopens and a stale version conflicts.
5. Require the linked invocation to be `kind = TOOL` with `outcome = PENDING`.
6. CAS `DISPATCHED → SUCCEEDED|FAILED|UNKNOWN`, update the invocation outcome and
   `ended_at`, and insert one `execution_receipt` row with the same database
   clock value. A failed CAS retries or conflicts; nothing partially commits.

`unknown` is a distinct terminal outcome. It is never rewritten to `failed` or
`succeeded` by this route, and a crash-ambiguous result must be recorded as
`unknown`, not as proof of failure.

Additionality and replay are enforced in the database:

- `execution_receipt (execution_id, owner_id, tenant_id)` is unique, so one
  execution has exactly one settlement;
- `execution_receipt (owner_id, tenant_id, idempotency_key)` is unique, so a
  key cannot be reused across executions;
- the receipt stores the exact canonical result and digest, so a replay cannot
  change `committedAt` or the returned status.

## Success authority

`succeeded` is accepted only against a row in `execution_evidence`. The only
writer is `TrustedOutcomeRecorder.recordConfirmedEvidence`, a host-owned
TypeScript seam with its own database client. No HTTP route issues evidence.

The recorder locks the scoped execution, requires it to be `DISPATCHED` and
linked to the named `TOOL` invocation, derives a canonical digest over owner,
tenant, execution, invocation, reference and state, and inserts one write-once
`CONFIRMED` row. The recorder's caller is trusted to have verified the external
result; the service does not contact a provider.

Settlement re-reads the row in the same `SERIALIZABLE` transaction and requires
the same scope, execution, invocation and `evidenceRef`, state `CONFIRMED` and a
matching digest. Anything else is a 409 that writes nothing. The digest detects
inconsistent rows; it is not a signature and does not defend against a writer
with direct database access. An exact committed replay returns the original
result.

## Migration and freeze

The additive migration `20261202020000_execution_outcome_receipts` only creates
`execution_receipt` plus its indexes and owner-scoped foreign key. No existing
table, enum or column is altered. The immutable init migration digest
`baa2597c4c5d7a9fd1e2b5e0d22ab8c3acc23900222ebd9b0299c358fa38946c` and the
run-transition receipt migration are unchanged, and
`npm run check:migration` reproduces the full schema from a fresh
`prisma migrate diff`. The additive migration
`20261202030000_execution_outcome_evidence` only creates `execution_evidence`
with its indexes and owner-scoped foreign key.

## Capability negotiation

`GET /v1/capabilities` is unchanged. `durableEffectJournal`, `keywordSearch`,
`vectorSearch` and `distributedLeases` remain false. This route records one
settlement; it does not advertise the durable effect journal or a fenced
distributed write surface.

## Verification

From `infra/persistence-service`:

```bash
npm run check
npm test
```

Unit and contract coverage:

- dedicated scope enforcement and refusal of body owner/worker/success fields;
- failed and unknown settlement, exact replay and changed-digest conflict;
- stale version, terminal reopen, non-tool invocation and foreign/absent 404;
- success without evidence (400), success with an unrecorded pointer (409, no
  state change) and, in the contract fixture, success with matching evidence;
- OpenAPI request/response fixtures, exact replay and schema-negative cases.

Live PostgreSQL coverage is opt-in and skipped without a fixture URL:

```bash
YANTRA_FIXTURE_POSTGRES_URL=postgresql://... npm test
```

`tests/prisma-live.test.mjs` then verifies against a migrated disposable
instance:

- execution and linked invocation commit together, with a database-clock
  `ended_at`;
- exact replay returns the original result and inserts no second receipt;
- changed key/digest, stale version, terminal reopen and non-tool invocations
  conflict without partial writes;
- success without recorded evidence is refused and leaves the row `DISPATCHED`;
- wrong scope, execution, invocation, reference, state or digest are refused;
  matching evidence settles `succeeded` once and replays exactly;
- foreign owner/tenant is the same 404 as an absent execution;
- two independent connections settling one execution produce exactly one
  committed receipt.

The live suite creates disposable owner/session/run/invocation/execution rows
and does not start tools, call providers, perform external effects or use the
network beyond the configured local database.

## Known limitations

- There is no read route for a past settlement and no reconciliation or
  reopen operation; `unknown` stays terminal in this version.
- No host component calls the recorder yet; verifying external evidence is the
  embedding host's responsibility.
- No Python `Storage` client consumes this route yet.
- The durable-effect-journal and distributed-lease capabilities stay false.
