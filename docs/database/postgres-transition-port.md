# PostgreSQL Persistence Service — Atomic Transition Port

`yantra.storage.postgres_transitions.PostgresTransitionPort` binds the
backend-neutral `PersistenceTransitionPort` contract
(`yantra.storage.transitions`) to the optional authenticated Python wire client
(`yantra.storage.postgres_client`). It is the only place where a shared
`TransitionRequest` becomes the service's `/v1/runs/{id}/transitions` call, and
the only place where the service's reply becomes a shared `TransitionResult`.

It adds no route, SQL, migration or engine. The TypeScript/Prisma service stays
the sole owner of PostgreSQL and of its migrations (dream_build.md 12.1, 12.9);
the default runtime never imports this module.

## Status

| Part | State |
|---|---|
| Typed `capabilities()` / `transition()` over the v1 wire client | Implemented in `src/yantra/storage/postgres_transitions.py` |
| Exact principal, run/session, state, version, cursor and event-identity mapping | Implemented |
| Admission-boundary validation (sequence 1 is reserved) | Implemented; remote runs must be provisioned through `create_run` |
| Payload reference bound to the canonical event document | Implemented; default content address, optional trusted producer |
| Backend schema re-verified before every mutation | Implemented through the unauthenticated health route |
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

`capabilities()` reads the unauthenticated health route and reports:

```
durable=True, atomic_transitions=True, durable_effect_journal=False,
keyword_search=False, vector_search=False, distributed_leases=False,
schema_version=<service schema>
```

`transition()` re-reads that probe before every mutation, so a request is never
committed against an unexpected or unknown schema. An unknown numeric version (or
unreadable health payload) raises `PersistenceSchemaError`; an unreachable or
unavailable backend raises `PersistenceBackendUnavailableError`. There is no
fallback backend and no silent downgrade: a failed probe never yields a result.

The cost is one extra unauthenticated `GET /v1/health` per transition. That is
deliberate: the service is the authority on its schema, and a cached assumption
could outlive a deployment.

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
| Backend unavailable (503 or failed probe) | `PersistenceBackendUnavailableError` |
| Deadline, transport failure or unusable reply | `PersistenceTransitionOutcomeUnknownError` |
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
- No live PostgreSQL or cross-language interop was exercised; every test uses
  `httpx.MockTransport`.
- The service's request digest is not recomputed locally; replay safety depends
  on the service digest plus the content-bound payload reference.
- Owner identity is not repeated in the transition result, so the port relies on
  the service's authenticated scoping and its own request binding.

## Verification

Offline only; no service, PostgreSQL instance or real credential is used.

```bash
uv run pytest tests/unit/test_v1_postgres_transition_port.py -q
uv run ruff check src/yantra/storage/postgres_transitions.py \
    tests/unit/test_v1_postgres_transition_port.py
uv run ruff format --check src/yantra/storage/postgres_transitions.py \
    tests/unit/test_v1_postgres_transition_port.py
uv run pyright src/yantra/storage/postgres_transitions.py
```

Observed on macOS arm64 with Python 3.12.15, HTTPX 0.28.1 and Pydantic 2.14.0:

- Focused port suite: **23 passed**.
- Ruff check and format check: clean.
- Strict Pyright on the new module: **0 errors, 0 warnings**.

The focused suite covers capability reporting without over-claiming, unknown
schema refusal before mutation, exact request/result mapping, checkpoint
preservation, foreign-principal and sequence-1 refusal, stale version and stale
cursor conflicts sent unchanged, missing runs, exact replay, changed canonical
payload producing a different reference and a conflict, remote result mismatches,
unavailable backends without downgrade, timeout/connect/malformed-reply outcome
ambiguity, and trusted/invalid producer references.

The shared port also passed a loopback integration with verified TLS and disposable PostgreSQL 16.16 on macOS. The adapter committed and replayed a transition after the admission event. A changed canonical event with the same locator and idempotency key returned a conflict.
