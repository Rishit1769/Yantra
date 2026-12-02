# PostgreSQL Persistence Service — Atomic Transition Port

`yantra.storage.postgres_transitions.PostgresTransitionPort` binds the
backend-neutral `PersistenceTransitionPort` contract
(`yantra.storage.transitions`) to the optional authenticated Python wire client
(`yantra.storage.postgres_client`). It is the only place where a shared
`TransitionRequest` becomes the service's `/v1/runs/{id}/transitions` call, where
the service's reply becomes a shared `TransitionResult`, and where a committed
`/v1/runs/{id}/checkpoints/{id}` reply becomes a shared `TransitionCheckpoint`.

It adds no route, SQL, migration or engine. The TypeScript/Prisma service stays
the sole owner of PostgreSQL and of its migrations (dream_build.md 12.1, 12.9);
the default runtime never imports this module.

## Status

| Part | State |
|---|---|
| Typed `capabilities()` / `transition()` over the v1 wire client | Implemented in `src/yantra/storage/postgres_transitions.py` |
| Authenticated capability negotiation (`GET /v1/capabilities`) | Implemented; non-durable, non-atomic, unknown-schema and unavailable reports are refused before any write |
| Exact committed checkpoint read (`read_checkpoint`) | Implemented; scoped to the requested run/checkpoint and mapped to `TransitionCheckpoint` |
| Exact principal, run/session, state, version, cursor and event-identity mapping | Implemented |
| Admission-boundary validation (sequence 1 is reserved) | Implemented; remote runs must be provisioned through `create_run` |
| Payload reference bound to the canonical event document | Implemented; default content address, optional trusted producer |
| Backend guarantees re-negotiated before every mutation | Implemented; negotiation precedes the payload producer and the write |
| Returned-result verification before mapping | Implemented |
| Typed rejection mapping and unconfirmed-outcome preservation | Implemented |
| Full `Storage` adapter | Not implemented; separate task |
| Remote effect journal, memory search, distributed leases | Not implemented; capabilities report `False` |
| Live cross-language interop | Not exercised here; all tests are offline |

## Usage

```python
from yantra.storage.postgres_client import PostgresServiceClient
from yantra.storage.postgres_transitions import PostgresTransitionPort

client = PostgresServiceClient(
    "https://persistence.internal.example",
    principal=principal,
    token_supplier=load_token,
)
port = PostgresTransitionPort(client)

# The run was provisioned through client.create_run(...) with its admission
# event at sequence 1, so its first transition is sequence 2.
result = await port.transition(
    TransitionRequest.for_principal(
        principal,
        session_id=session_id,
        run_id=run_id,
        current_state=run.state,
        next_state=RunState.READY,
        expected_version=run.state_version,
        next_version=run.state_version + 1,
        expected_event_sequence=2,
        event=event,
        idempotency_key="run-42-step-7",
    )
)

# Read the exact committed boundary back (maps to TransitionCheckpoint).
checkpoint = await port.read_checkpoint(result.run_id, result.checkpoint_id)
```

The port is not a `Storage` adapter and returns reference-only transitions. It
uses the client's bound principal; identity is never accepted from the request.

## Wire mapping

| `TransitionRequest` | Wire field |
|---|---|
| `owner_id`, `tenant_id` | `ownerId`, `tenantId` cross-check assertions (from the authenticated principal) |
| `session_id`, `run_id` | `sessionId`, `runId` (run also in the path) |
| `current_state`, `next_state` | `currentState`, `nextState` |
| `expected_version`, `next_version` | `expectedVersion`, `nextVersion` |
| `expected_event_sequence` | `expectedEventSequence` |
| `event.event_id`, `sequence`, `event_type`, `occurred_at` | `event.eventId`, `sequence`, `type`, `occurredAt` |
| canonical event document | `event.payloadRef` (see below) |
| `checkpoint.*` | `checkpoint.checkpointId`, `runId`, `stateVersion`, `eventCursor`, `digest`, `stateRef` |
| `idempotency_key` | `idempotencyKey` |

The event actor is not synthesized: local `ExecutionEvent` records carry no
actor, so `actor` is omitted rather than fabricated.

A checkpoint read is the reverse direction for one boundary:

| `read_checkpoint(run_id, checkpoint_id)` | Wire |
|---|---|
| path | `GET /v1/runs/{runId}/checkpoints/{checkpointId}` |
| returned `checkpointId`, `runId`, `stateVersion`, `eventCursor`, `digest`, `stateRef` | `TransitionCheckpoint` fields of the same names |

The service's `createdAt` and owner/tenant scoping are not part of
`TransitionCheckpoint`; ownership is enforced by the authenticated service and
the identifier re-check, and no timestamp is invented locally.

## Run provisioning and the admission boundary

Every run the service creates carries a `run.created` admission event at
sequence 1. A shared local adapter may instead begin a run's history with its
first state event at sequence 1. Those are different durable histories, so the
port neither renumbers a local cursor nor fabricates a previous event:

- a request with `expected_event_sequence == 1` is refused locally with
  `PersistenceTransitionError` before any network call;
- remote runs must be provisioned through
  `PostgresServiceClient.create_run(...)`, and their first transition uses
  sequence 2;
- a wrong-but-plausible cursor is sent unchanged, so the service's
  `expectedEventSequence == max(sequence) + 1` check rejects it as a conflict
  instead of the client silently "fixing" it.

## Payload reference and replay safety

The service stores the event's typed metadata (`eventId`, `sequence`, `type`,
`occurredAt`, `actor`) plus an opaque `payloadRef`; the rest of the event lives
behind that reference. The service's canonical request digest (12.4) covers the
wire fields, so if two different canonical events produced the same
`payloadRef`, a changed payload could look like an identical replay.

The port therefore binds the reference to the payload:

- the default `canonical_event_reference(event)` returns
  `event:sha256:<hex>`, a digest of a versioned envelope containing the exact
  canonical event document (UTC-normalized timestamp). Any change to any event
  field changes the reference, so a reused idempotency key is rejected by the
  service as a conflicting request, never replayed;
- an injected `event_reference_producer` is trusted host code. It must return a
  reference that identifies exactly that payload — for example by staging the
  canonical document in an artifact store and returning its content address. The
  port verifies the locator syntax and prefixes it with the canonical event
  digest as `event:sha256:<hex>:<locator>`. This keeps changed payloads distinct
  for replay even if the locator is reused. The combined reference is bounded
  to 512 characters;
- an event whose canonical document exceeds the bounded canonical encoding is
  refused with `PersistenceTransitionError` rather than sent with a lossy
  reference.

The default `event:sha256:...` reference is a content address, not a storage
pointer: the port does not persist the event document. A host that must retrieve
the durable payload later should inject a producer backed by real storage.

The port does not recompute the service's cross-language request digest. It
relies on the service's digest plus the content-bound reference, and verifies
the returned result against the request field by field.

## Capability and schema validation

`capabilities()` reads the **authenticated** `GET /v1/capabilities` route
(`events:read`) and reports exactly what the service advertises:

```
durable=<reported>, atomic_transitions=<reported>, durable_effect_journal=<reported>,
keyword_search=<reported>, vector_search=<reported>, distributed_leases=<reported>,
schema_version=<reported>
```

None of these values is assumed locally. The port then requires, in order:

1. `durable` — a backend that does not report durable persistence cannot back an
   admitted transition (`PersistenceCapabilityError`);
2. `atomic_transitions` (`PersistenceCapabilityError`);
3. a schema version within the client's supported range
   (`PersistenceSchemaError`).

`transition()` runs that negotiation before the mutation **and before the event
reference producer runs**, so a report the port cannot honour never causes a
write and never causes trusted host code to stage a payload for a commit that
cannot happen. Failures are typed:

| Condition | Exception |
|---|---|
| Advertisement is malformed, wrongly versioned or non-conforming | `PersistenceSchemaError` |
| Service rejected the identity/scope for the route (401/403) | `PersistenceTransitionError` |
| Backend unreachable or unavailable during negotiation | `PersistenceBackendUnavailableError` |
| Readable report without `durable` or `atomicTransitions`, or an unsupported schema | `PersistenceCapabilityError` / `PersistenceSchemaError` |

There is no fallback backend and no silent downgrade: a failed negotiation never
yields a result and never writes. The cost is one extra authenticated `GET
/v1/capabilities` per transition. That is deliberate: the service is the
authority on what it implements, and a cached assumption could outlive a
deployment.

Readiness (`GET /v1/health`) is a different question and is no longer used as a
capability source: it is unauthenticated and says nothing about durability or
atomicity.

## Exact checkpoint reads

`read_checkpoint(run_id, checkpoint_id)` returns the committed safe boundary as
`yantra.storage.transitions.TransitionCheckpoint` (checkpoint id, run id, state
version, event cursor, digest, optional `stateRef`). The read is scoped three
ways by the service — authenticated owner/tenant, path run and path checkpoint —
and the client re-checks both returned identifiers, so a boundary for a foreign
principal or another run can never be mapped as this one.

| Condition | Exception |
|---|---|
| Checkpoint absent, foreign or attached to another run (404) | `RecordNotFoundError` |
| Reply describes another boundary, or cannot be represented as a `TransitionCheckpoint` | `PersistenceSchemaError` |
| Service rejected the identity/scope (401/403) | `PersistenceTransitionError` |
| Backend unavailable / transport failure | `PersistenceBackendUnavailableError` |

This is a read: no outcome is ambiguous, so it never raises
`PersistenceTransitionOutcomeUnknownError`.

## Errors

All failures derive from `PersistenceTransitionError` (`StorageError`) unless
noted. Rejections the service reports are mapped to shared storage classes.

| Condition | Exception |
|---|---|
| Request does not bind the client's principal | `PersistenceTransitionError` |
| `expected_event_sequence < 2` (admission boundary) | `PersistenceTransitionError` |
| Event/reference cannot be represented | `PersistenceTransitionError` |
| Service rejected the workload identity or scope (401/403) | `PersistenceTransitionError` |
| Service rejected the request as invalid (400/405/413/422) | `PersistenceTransitionError` |
| Run absent in the authenticated scope (404) | `RecordNotFoundError` |
| Stale version, stale cursor, duplicate id/checkpoint, or reused idempotency key (409) | `StorageConflictError` |
| Backend unavailable (503 or failed negotiation) | `PersistenceBackendUnavailableError` |
| Readable capability report without `durable` or `atomicTransitions` | `PersistenceCapabilityError` |
| Malformed or non-conforming capability advertisement / checkpoint reply | `PersistenceSchemaError` |
| Deadline, transport failure or unusable transition reply | `PersistenceTransitionOutcomeUnknownError` |
| Internal service failure (5xx) | `PersistenceTransitionOutcomeUnknownError` |

`PersistenceTransitionOutcomeUnknownError.operation_may_have_committed` is
`True` when the request may have been committed (timeout after transmit,
untrusted or mismatched 2xx reply, 5xx) and `False` when the evidence shows it was
not (for example a connect failure). `retryable` is the inverse. A caller must
never mint a new idempotency key for the same logical action; replay the same
canonical request so the service returns the original result or a conflict.

The service reports a stale version, a stale cursor and a reused idempotency key
as one redacted 409, so the port cannot distinguish them and raises the shared
`StorageConflictError` rather than the more specific
`IdempotencyConflictError`.

## Limitations

- Reference-only and transition-only: no full `Storage`, sessions, messages or
  query surface.
- No durable effect journal, keyword/vector search or distributed leases; the
  service contract does not expose them here and the port reports `False`.
- No automatic retry, reconciliation loop or idempotency-key minting.
- The service's request digest is not recomputed locally; replay safety depends
  on the service digest plus the content-bound payload reference.
- Owner identity is not repeated in the transition result, so the port relies on
  the service's authenticated scoping and its own request binding.

## Verification

The repository unit tests use `httpx.MockTransport`.

```bash
uv run pytest tests/unit/test_v1_postgres_transition_port.py -q
uv run ruff check src/yantra/storage/postgres_transitions.py \
    tests/unit/test_v1_postgres_transition_port.py
uv run ruff format --check src/yantra/storage/postgres_transitions.py \
    tests/unit/test_v1_postgres_transition_port.py
uv run pyright src/yantra/storage/postgres_transitions.py
```

Observed on macOS arm64 with Python 3.12.15, HTTPX 0.28.1 and Pydantic 2.14.0:

- Focused port suite: **33 passed**.
- Ruff check and format check: clean.
- Strict Pyright on the two modules and both focused suites: **0 errors, 0 warnings**.
- Full unit suite (`uv run pytest tests/unit -q`): **1957 passed**.

The focused suite covers authenticated negotiation instead of the readiness
route, a malformed advertisement, non-durable and non-atomic reports refused
before the write *and* before the trusted payload producer, an unavailable
backend and a rejected scope during negotiation, unknown-schema refusal before
mutation, exact request/result mapping, checkpoint preservation, foreign
principal and sequence-1 refusal, stale version and stale cursor conflicts sent
unchanged, missing runs, exact replay, changed canonical payload producing a
different reference and a conflict, remote result mismatches, timeout/connect/
malformed-reply outcome ambiguity, trusted/invalid producer references, and exact
checkpoint reads (mapped boundary, foreign-run reply, not-found, rejected scope,
unavailable, malformed reply, and a non-UUID route identifier refused locally).

A loopback integration with verified TLS and disposable PostgreSQL 16.16 on
macOS exercised authenticated capability negotiation, a committed transition
and exact checkpoint read, exact replay, a conflict for changed canonical
content under the same locator and key, and foreign-owner denial.

The transition adapter reports only capabilities implemented on both sides. A server advertisement for effect journaling, search or distributed leases does not make those operations available through this adapter.
