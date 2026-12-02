# PostgreSQL Persistence Service — Python Client

`yantra.storage.postgres_client` is the bounded Python client for the optional
TypeScript/Prisma/PostgreSQL persistence service. It speaks the versioned
HTTP/JSON contract published at
`infra/persistence-service/contracts/openapi.v1.json` and nothing else.

This client is **not** a `Storage` adapter and does not make PostgreSQL
mandatory. The default runtime continues to use the in-memory or SQLite
adapters; importing or using this module is an explicit opt-in. It returns
reference-only wire records (`contentRef`, `payloadRef`) and deliberately does
not pretend those satisfy the full `yantra.storage.base.Storage` contract, which
carries complete messages. A binding adapter, capability negotiation and
lifecycle management remain separate work (dream_build.md 12.1, 12.6–12.7).

## Status

| Part | State |
|---|---|
| Typed client for current v1 session, message, run, transition, event, capability and checkpoint routes | Implemented in `src/yantra/storage/postgres_client.py` |
| Offline contract tests over `httpx.MockTransport` | Implemented in `tests/unit/test_v1_postgres_client.py` |
| TLS verification, redirect denial and ambient-proxy opt-out | Implemented through the internally owned HTTPX client |
| Injected per-request workload token supplier | Implemented; the token is never stored, logged or placed in a URL |
| Bounded ASCII bearer-token validation | Implemented; invalid tokens fail locally with a generic redacted error |
| Principal owner/tenant assertions and returned-scope checks | Implemented |
| Typed error mapping, response schema/version validation and bounds | Implemented |
| Authenticated capability read (`get_capabilities`) | Implemented; describes implemented guarantees, not readiness |
| Exact scoped checkpoint read (`get_checkpoint`) | Implemented; both identifiers re-checked against the reply |
| Full `Storage` adapter, runtime admission/lifecycle negotiation | Not implemented; separate task |
| Live cross-language interop against a running service | Verified on macOS against a disposable PostgreSQL 16.16 service |
| Effect-journal, memory-search and lease routes | Not present in the service contract; not implemented |
| Custom/private trust roots | Not implemented; the optional `transport=` parameter is a trusted in-process fixture seam, not a user-facing CA setting |

## Usage

```python
from yantra.core.identity import Principal
from yantra.storage.postgres_client import PostgresServiceClient

client = PostgresServiceClient(
    "https://persistence.internal.example",
    principal=principal,          # trusted host identity, never model output
    token_supplier=load_token,    # callable returning str or Awaitable[str]
)

async with client:
    capabilities = await client.get_capabilities()
    if not (capabilities.durable and capabilities.atomic_transitions):
        raise RuntimeError("backend cannot admit durable atomic transitions")

    session = await client.create_session(retention_policy="standard")
    run = await client.create_run(
        session_id=session.session_id,
        definition_version="definition:v1",
    )
    result = await client.transition_run(
        run.run_id,
        current_state=run.state,
        next_state=next_state,
        expected_version=run.state_version,
        expected_event_sequence=run.event_cursor + 1,
        event_id=event_id,
        event_type="run.transition",
        idempotency_key="run-42-step-7",
        checkpoint=TransitionCheckpointReference(
            checkpoint_id=checkpoint_id,
            run_id=run.run_id,
            state_version=1,
            event_cursor=2,
            digest=checkpoint_digest,
        ),
    )
    boundary = await client.get_checkpoint(result.run_id, result.checkpoint_id)
```

`load_token` is host code. It may read a workload credential from memory, a
secret manager or an agent, but the client calls it once per request, inside
that request's single absolute deadline, and does not retain the result. An
asynchronous supplier's wait counts against the same deadline as the HTTP call:
a slow or stalled lookup cannot extend the configured wait, and because nothing
was transmitted the resulting `PostgresTimeoutError` reports
`operation_may_have_committed=False`. A synchronous supplier is trusted host
code invoked directly on the event loop, so it must be local and non-blocking
(for example, reading an already-loaded value); the client deadline cannot
interrupt a blocking one.

## Operations

All routes are fixed; identifiers are typed `UUID` values interpolated into the
path. No method accepts a caller-supplied URL or path fragment.

| Method | Wire route | Kind |
|---|---|---|
| `health()` | `GET /v1/health` | Unauthenticated readiness; no token sent |
| `get_capabilities()` | `GET /v1/capabilities` | Authenticated read of implemented guarantees (`events:read`) |
| `create_session(retention_policy=..., session_id=...)` | `POST /v1/sessions` | Mutation |
| `get_session(session_id)` | `GET /v1/sessions/{id}` | Read |
| `append_message(session_id, ...)` | `POST /v1/sessions/{id}/messages` | Mutation (reference only) |
| `list_messages(session_id, after_ordinal=..., limit=...)` | `GET /v1/sessions/{id}/messages` | Read |
| `create_run(session_id=..., definition_version=..., admission=...)` | `POST /v1/runs` | Mutation |
| `get_run(run_id)` | `GET /v1/runs/{id}` | Read |
| `transition_run(run_id, ...)` | `POST /v1/runs/{id}/transitions` | Mutation |
| `append_event(run_id, ...)` | `POST /v1/runs/{id}/events` | Mutation (reference only) |
| `list_events(run_id, after_sequence=..., limit=...)` | `GET /v1/runs/{id}/events` | Read |
| `get_checkpoint(run_id, checkpoint_id)` | `GET /v1/runs/{id}/checkpoints/{id}` | Read (exact safe boundary) |

Messages and events are passed and returned as references/summaries
(`contentRef`, `payloadRef`, role, provenance, sensitivity, sequence, actor),
never as inline content. Transition requests carry the explicit state/version
expectation, one event reference, an optional checkpoint reference and an
idempotency key. The service owns the receipt, canonical request digest and
exact-replay decision; the client validates that a returned result describes the
commit it requested but does not recompute the service digest.

### Capability negotiation

`get_capabilities()` is deliberately separate from `health()`. Health is an
unauthenticated readiness probe that says the process is up; capabilities is an
authenticated (`events:read`) description of what the deployment can actually
do:

```
schemaVersion: "1"
capabilities: {durable, atomicTransitions, durableEffectJournal,
               keywordSearch, vectorSearch, distributedLeases, schemaVersion}
```

The client validates the envelope version and every field, and treats the
numeric `capabilities.schemaVersion` strictly — a JSON string is a contract
violation, not something to coerce. It does **not** decide whether that schema
is acceptable: the caller (for example
`yantra.storage.postgres_transitions.PostgresTransitionPort`) applies its own
minimum/maximum and required-guarantee policy. Nothing is cached, so a
deployment change is observed on the next call. A 401/403 on this route is
`PostgresAuthorizationError`, never an availability error.

### Exact checkpoint reads

`get_checkpoint(run_id, checkpoint_id)` reads one committed safe boundary on the
fixed route `/v1/runs/{runId}/checkpoints/{checkpointId}`. The service scopes by
the authenticated owner/tenant and the path run, and returns the *same* 404 for
an absent, foreign or differently-run checkpoint, so this client cannot probe
for boundaries it may not see. The reply is still verified locally: the returned
`checkpointId` and `runId` must equal the requested ones, and `digest`/`stateRef`
must satisfy the published patterns. Any mismatch is `PostgresProtocolError`
with `operation_may_have_committed=False` — a read never commits.

## Security posture

- **HTTPS only.** The base URL must use `https`, include a host, contain no
  embedded user info/query/fragment, and be an origin without a path prefix;
  routes are always appended from the fixed `/v1` table. TLS certificate
  verification is on.
- **No redirects.** The HTTPX client is created with `follow_redirects=False`;
  a 3xx response becomes `PostgresProtocolError` instead of a second request.
- **No ambient proxy credentials.** The client sets `trust_env=False`, so
  `HTTP_PROXY`/`HTTPS_PROXY` credentials in the environment are not applied.
- **Fixed routes and safe identifiers.** Every path is a constant template and
  every identifier is a validated `UUID`.
- **Token hygiene.** The `Authorization` header is built per request from the
  injected supplier. Before the header is constructed the token must be a single
  non-empty value of at most 8,192 visible-ASCII characters with no whitespace —
  the service's bearer syntax and length bound. A missing, non-string, empty,
  whitespace-bearing, non-ASCII or over-long value raises the same generic
  `PostgresAuthorizationError` ("token is unavailable") without echoing it, and
  no request is sent. The token never appears in a URL, the client stores only
  the supplier, `__repr__` omits credentials, and public errors use fixed
  messages rather than upstream bodies. `health()` omits the header entirely.
- **Identity encoding.** Every request sends `Accept-Encoding: identity`. A
  response carrying any other `Content-Encoding` is rejected as
  `PostgresProtocolError` before it is decoded, so HTTPX cannot expand a small
  compressed payload into a large in-memory body ahead of the byte bound.
- **Identity from the host.** Owner and tenant come from the trusted
  `Principal`. They are sent only as optional cross-check assertions, and every
  returned session/run is checked against the same owner/tenant; a foreign
  record raises `PostgresAuthorizationError`.
- **Bounded input and output.** Request bodies are limited to 1 MiB of UTF-8
  and rejected locally before sending. Response bodies are read as raw bytes in
  chunks up to 1 MiB. Page cursors are non-negative and page limits are 1–200.
  The wait is one absolute deadline covering token acquisition, connect, send
  and the bounded read: default 30 s, configurable maximum 300 s.
- **Trusted transport seam.** The optional `transport=` argument exists for
  offline tests and host-owned transports. It bypasses the internally built
  TLS policy, so it must only ever be supplied by trusted host code, never from
  configuration or model output. No custom trust root or insecure-TLS switch is
  offered; the internal client keeps certificate and hostname verification on.

## Errors

All failures derive from `PostgresClientError` (`StorageError`). Not-found and
conflict also derive from the shared `RecordNotFoundError` and
`StorageConflictError`, so callers can catch the common storage classes.

| Condition | Exception | Stable `code` |
|---|---|---|
| Record absent in the authenticated scope (404) | `PostgresNotFoundError` | `postgres_not_found` |
| Stale version, competing writer, duplicate id, key reuse (409) | `PostgresConflictError` | `postgres_conflict` |
| Missing/unusable token, 401 or 403 | `PostgresAuthorizationError` | `postgres_authorization_error` |
| Invalid request or over-limit body (400/405/413/422) | `PostgresRequestError` | `postgres_request_error` |
| Backend unavailable (503) | `PostgresUnavailableError` | `postgres_unavailable` |
| Unhandled service failure (5xx) | `PostgresServerError` | `postgres_server_error` |
| Deadline expired (transport timeout or HTTP 408/504) | `PostgresTimeoutError` | `postgres_timeout` |
| Connect/transport failure | `PostgresTransportError` | `postgres_transport_error` |
| Malformed JSON, redirect, compressed/oversized body, unknown shape or schema version | `PostgresProtocolError` | `postgres_protocol_error` |

Errors expose `http_status` and, for known values only, `service_error_code`.
An arbitrary upstream `error.code` is discarded. Response bodies, SQL, row
contents and credentials are never echoed. A non-2xx response whose error body
cannot be read within the bounds (compressed, oversized, malformed) still maps
from its status alone, with `service_error_code=None`, so 401/403/404/409
semantics do not degrade into a protocol error.

## Ambiguous mutations

An HTTP deadline or a read/write timeout can occur after the service received the
request. The client never retries implicitly. It raises `PostgresTimeoutError`
with:

- `operation_may_have_committed=True` for a mutating call — the commit may be
  durable even though the response was lost;
- `operation_may_have_committed=False` for a read;
- `retryable=False` when a mutation may have committed and `True` for a read.

For a timed-out transition, reconcile by re-reading the run or reapplying the
same canonical request with the same idempotency key; the service returns the
original result with `replayed=True` or a conflict if the key was reused with
different content. A caller must not mint a new key for the same logical action.
Connect failures are reported as `PostgresTransportError` with
`operation_may_have_committed=False`, because no request reached the service.

A mutation can also be transmitted and then answered with something unusable: an
oversized, compressed, malformed-JSON or schema-inconsistent 2xx response. Those
raise `PostgresProtocolError` with `operation_may_have_committed=True`, because
the commit may be durable even though the reply could not be trusted. Reconcile
exactly as for a timeout; do not assume the write failed. A deadline that
expires before the request is handed to the transport (for example while an
async token supplier is still waiting) is reported with
`operation_may_have_committed=False`.

## Response validation

Every data envelope must carry `schemaVersion: "1"`; health must carry the
numeric API version `1`. Models use strict camelCase aliases, reject unknown
fields, validate UUID/timestamp/enum/pattern bounds, require timezone-aware
times, and check that a page's `count` equals the returned item count. A
transition result must match the requested run, session (when supplied), state,
version, event sequence, idempotency key and checkpoint. A checkpoint read must
match the requested `runId` and `checkpointId` and carry a bounded digest and
opaque `stateRef`. Any mismatch or schema drift is `PostgresProtocolError`, never
a partially trusted result. Compressed responses are refused before decoding and
bodies are bounded on the raw bytes received, not on a post-decompression size.

## Limitations

- Reference-only: wire messages/events do not carry full content and cannot be
  used as a drop-in `Storage` implementation.
- No adapter layer, runtime admission policy, connection lifecycle, pooling
  policy, or automatic retry. `get_capabilities()` reports the service's claims;
  deciding whether to admit work against them is the caller's policy.
- Capabilities are not cached and checkpoint reads are single-boundary only: no
  event-list replay of a whole run through one call.
- No streaming, effect-journal, memory-search or lease operations; those routes
  do not exist in the current service contract.
- Token introspection/mTLS, certificate lifecycle, rate limits and correlation
  IDs are deployment responsibilities.
- Owner/tenant are not repeated in the transition result, so the client relies
  on the service's authenticated scoping plus its own request binding.
- No live service or PostgreSQL interop was exercised in this test suite.

## Verification

Offline only; no service, PostgreSQL instance or real credential is used.

```bash
uv run pytest tests/unit/test_v1_postgres_client.py -q
uv run ruff check src/yantra/storage/postgres_client.py tests/unit/test_v1_postgres_client.py
uv run ruff format --check src/yantra/storage/postgres_client.py tests/unit/test_v1_postgres_client.py
uv run pyright
uv run pytest -q
```

Observed on macOS arm64 with Python 3.12.15, HTTPX 0.28.1, Pydantic 2.14.0 and
the project `uv` environment:

- Focused client suite: **77 passed**.
- Ruff check and format check: clean.
- Strict Pyright: **0 errors, 0 warnings**.

The focused suite covers unsafe base URLs, TLS/redirect/proxy policy, token
redaction, missing auth, 401/403 mapping, not-found, conflict, unavailable,
server failure, redirect non-following, request/response bounds, page-limit
validation, schema-version and unknown-field rejection, count mismatch, session
and run scope checks, message/event reference shapes, transition request/response
shape, exact-replay passthrough, mutation/read timeout ambiguity, HTTP 408
deadline status ambiguity, connect failure classification, a delayed async token
supplier bounded by the single request deadline, supplier-raised timeouts,
malformed/short/long/non-ASCII/non-string token rejection before send, the
maximum accepted token length, identity-encoding requests, compressed-response
rejection before decoding (with the stable 409 mapping preserved for an
undecodable error body), raw-byte bounds on a streamed response, and
post-transmit uncertainty for malformed, oversized or invalid-JSON mutation
responses. Capability coverage checks authentication on the route, the reported
field set, strict numeric schema rejection, non-conforming envelopes/fields and
the 503/403 mapping; checkpoint coverage checks the exact scoped path, bearer
presentation, the mapped boundary, identifier-mismatch rejection, malformed
digest/`stateRef` rejection, 404/503 preservation and the raw response bound.

Live verification on macOS used an ephemeral HTTPS listener with a verified local certificate, backed by disposable PostgreSQL 16.16. The Python client created a session and run, committed and replayed a transition, listed ordered events, rejected a changed replay, and denied another owner access to the run.
