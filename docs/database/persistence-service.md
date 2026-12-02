# Persistence Service

The TypeScript service is the sole database owner: Prisma Client, schema, migrations, tenant enforcement, transaction boundaries, query optimization, retention/deletion, and service authentication. Python owns runtime logic and uses a generated/validated client for the language-neutral contract only.

This document covers the optional authenticated HTTP/JSON boundary implemented in `infra/persistence-service/src`. Simple local agent execution does not use it (dream_build.md 12.1, 12.9).

## Status

| Part | State |
|---|---|
| Scoped Node package, pinned Prisma 7 toolchain, schema, migration, generated client | Implemented (see [prisma.md](./prisma.md)) |
| Fixed-route HTTP/JSON handler with bounded request/response | Implemented and unit-tested |
| Workload-identity authentication and scope authorization | Implemented and unit-tested with fixture identities |
| Prisma-backed store for session/message/event overlap | Implemented and verified against a disposable PostgreSQL 16.16 instance |
| Bounded Node HTTPS listener (TLS 1.2 floor, loopback default) | Implemented and tested over real loopback TLS with a disposable certificate |
| Shared CAS/effect-journal endpoints, memory search, leases | Planned, not implemented here |
| Python client/adapter for this service | Not implemented |
| mTLS/token introspection, certificate lifecycle, deployment job | Not implemented; deployment responsibility |
| Live PostgreSQL cross-owner/concurrency tests | Executed on disposable PostgreSQL 16.16; 27 tests passed at that run (before the HTTPS listener tests) |

## Transport comparison

| Option | Latency | Deployment complexity | Security | Failure modes | Type safety |
|---|---|---|---|---|---|
| HTTP/JSON | Moderate; acceptable for durable boundary calls; avoid per-token/per-loop chatter | Low; easy proxying, health checks, language-neutral | Mature TLS, auth middleware, rate limits; payload validation required | Timeouts, duplicate requests, partial/ambiguous commit; explicit idempotency and deadlines | OpenAPI/schema-generated clients, weaker compile-time guarantees across versions |
| gRPC | Low overhead, streaming, multiplexed | Medium; protobuf generation, HTTP/2/proxies and operational tooling | Strong mTLS/interceptors; policy still application-owned | Similar timeout/ambiguous commit concerns; streaming reconnection complexity | Strong generated contracts across languages |
| Message queue | Asynchronous, usually higher end-to-end latency | High; broker, consumers, delivery/ordering operations | Broker identity/ACL and payload protection | At-least-once, backlog, poison messages, eventual consistency | Schema registry/codegen can help, but asynchronous contract complexity |
| Python direct DB access | Low call overhead | Low initial, high cross-language coupling and duplicated ownership | Broadens DB credentials and query surface in runtime | Pool/query failures in every worker; split migration/query semantics | No Prisma type reuse; duplicate models |

Recommendation: authenticated HTTP/JSON over TLS for initial durable API. Publish schema and generated clients; include request deadline, idempotency key for mutation, tenant identity from service auth, and correlation ID. Choose gRPC only if measured throughput/streaming requirements justify it. Do not issue HTTP calls for transient runtime state.

## Routes

All routes are versioned under `/v1`. Use the transport-neutral `createServiceHandler` or expose it directly over TLS with `startHttpsServer`.

| Method | Path | Scope | Behavior |
|---|---|---|---|
| `GET` | `/v1/health` | none | Readiness only; returns service name and schema version; no credentials or private data |
| `POST` | `/v1/sessions` | `sessions:write` | Create an owner-scoped session with a retention policy; `201` |
| `GET` | `/v1/sessions/{id}` | `sessions:read` | Read an authorized session; `404` for absent **and** foreign |
| `POST` | `/v1/sessions/{id}/messages` | `sessions:write` | Append one message and allocate its ordinal atomically; `201` |
| `GET` | `/v1/sessions/{id}/messages` | `sessions:read` | List messages in append order with `afterOrdinal` and `limit` |
| `POST` | `/v1/runs/{id}/events` | `events:write` | Append the exact next per-run event sequence; `409` on non-next or duplicate |
| `GET` | `/v1/runs/{id}/events` | `events:read` | List events with `afterSequence` and `limit` |

Run/session creation beyond the session record and run admission is handled by the later CAS/transition boundary (dream_build.md 12.4, 12.6); this service only implements the existing session/message/event overlap.

Responses carry `schemaVersion: "1"`. A request may declare `X-Yantra-Api-Version`; a value other than `1` is rejected with `unsupported_api_version`.

## HTTPS listener

`startHttpsServer` (`src/https-server.ts`) is an optional bounded Node HTTPS transport around the existing handler. It does not change routes, authentication or payload rules. A deployment supplies its own server key and certificate; the listener never generates, reads or stores TLS material.

```ts
import { startHttpsServer } from "@yantra/persistence-service";

const server = await startHttpsServer({
  verifier,                                  // injected TokenVerifier
  store,                                     // PersistenceStore
  tls: { key: serverKeyPem, cert: serverCertPem }, // caller-owned, from a secret store
  // host defaults to "127.0.0.1"; port defaults to 0 (ephemeral)
});
// ... serve ...
await server.close();                        // stop accepting, drain, then force-close
```

Bounds and defaults:

| Concern | Default | Behaviour |
|---|---|---|
| Bind address / port | `127.0.0.1` / `0` | Loopback unless the operator explicitly widens it |
| TLS version | `TLSv1.2` minimum | Older protocol versions are rejected at handshake |
| Body bytes | `MAX_REQUEST_BYTES` (1 MiB) | Streamed and counted; over-limit is `413 payload_too_large` |
| Headers | 16 KiB, 10 s | `maxHeaderSize` and `headersTimeout`; also bounds the TLS handshake |
| Request time | 30 s | Whole request including handler execution; over-limit is `408 request_timeout` |
| Connections | 100 | `server.maxConnections`; `activeConnections()` reports the live count |
| Concurrent handlers | 100 (defaults to `maxConnections`) | Listener-wide admission; a slot is held until the handler settles; excess is `503 service_overloaded` with `Retry-After: 1` |

The listener itself uses the same `{ error: { code, message } }` envelope for transport failures: `payload_too_large` (413), `request_timeout` (408), `service_overloaded` (503), `bad_request` (400, unparseable HTTP) and `internal_error` (500). Bound violations send `Connection: close`. Aborted or errored requests clear their deadline timer and destroy a response that can no longer be delivered.

Admission is separate from the TCP connection cap. A request occupies one listener-wide handler slot from admission until the handler promise settles, not until the response is written or the socket closes. If a client times out or disconnects while a store call is still running, that slot remains held; when the cap is full the listener rejects the excess request immediately with `503 service_overloaded` instead of queueing it. A `408 request_timeout` only abandons the response: an in-flight mutation may still commit afterwards, so the outcome is unknown and the caller must retry idempotently, re-read state or reconcile through its idempotency key. Timed-out and aborted body buffers are released rather than retained.

Node answers `Expect: 100-continue` automatically when no `checkContinue` listener is registered. This listener answers it explicitly: an oversized declared `Content-Length` is rejected with `413` before `100 Continue` is sent, so a client is never invited to upload a body the listener will refuse. Other `Expect: 100-continue` requests also pass through listener admission first.

Timeout settings are validated against Node's timer range (maximum `2_147_483_647` ms); an invalid value is rejected with `TypeError` before binding rather than being silently clamped to a 1 ms timer. `close(graceMs)` validates a non-negative grace the same way.

Nothing is logged: raw bodies, bearer tokens, credential values, peer details and exception messages are never written. `close(graceMs)` is concurrent and idempotent — repeated calls await the same teardown — stops accepting, closes idle keep-alive sockets, and force-closes tracked sockets after the grace period (default 5 s). Raw TCP sockets are tracked from accept, so a socket that never completes the TLS handshake is torn down too; the first caller's grace period wins.

## Authentication and identity

Identity is never taken from request JSON. The service requires `Authorization: Bearer <token>` and passes the token to an injected `TokenVerifier`; a real deployment implements that verifier with mTLS or token introspection. The verified identity supplies `ownerId`, `tenantId`, a bounded `subjectId` and scopes. A malformed identity from a verifier is an authentication failure, not a wider grant.

- Missing, malformed or unverifiable credential → `401 unauthenticated` with `WWW-Authenticate: Bearer`.
- Verified identity without the route's scope → `403 insufficient_scope`.
- A body may include `ownerId`/`tenantId` only so it can be cross-checked: a mismatch is `403 identity_mismatch`, and a match conveys no additional authority.
- Unknown body fields are rejected with `400 invalid_request`, so state a caller sends is never silently ignored.
- Admin, migration, runtime and read-only inspector roles remain separate deployment concerns; only the four scopes above are implemented.

The service holds no credentials, logs no tokens, and the health route reveals no secrets.

## Bounds and error mapping

- JSON body limit: 1 MiB (`MAX_REQUEST_BYTES`), measured in UTF-8 bytes; exceeding it is `413 payload_too_large` before parsing.
- List page: default 50, maximum 200 (`MAX_PAGE_LIMIT`); cursors must be non-negative integers.
- Path identifiers must be UUIDs; message/event identifiers, event types, content/sensitivity/retention references and optional actor/payload references are length-bounded.

| Condition | HTTP | `error.code` |
|---|---|---|
| Missing/invalid identity | 401 | `unauthenticated` |
| Missing scope or identity mismatch | 403 | `insufficient_scope`, `identity_mismatch` |
| Absent or foreign record | 404 | `not_found` |
| Structurally invalid request | 400 | `invalid_request` |
| Unsupported API/schema version | 400 | `unsupported_api_version` |
| Wrong method on a known route | 405 | `method_not_allowed` |
| Conflicting append (duplicate id, non-next sequence, stale write) | 409 | `conflict` |
| Body over the bound | 413 | `payload_too_large` |
| Listener handler admission exhausted | 503 | `service_overloaded` |
| Store unreachable/unexpected failure | 503 / 500 | `persistence_unavailable` / `internal_error` |

An unexpected failure returns a generic message; SQL, connection strings and row contents are never surfaced.

## Failure and consistency

The service uses a local database transaction for atomic state/event updates and expected-version compare-and-set. Python/provider/tool calls are outside that transaction; no distributed transaction exists. On timeout after mutation, caller outcome is unknown until idempotency-key lookup/reconciliation. Durable mode surfaces unavailable/conflict and must not report success without confirmed persistence. Optional in-memory execution can continue only when caller explicitly accepts non-durability. Buffering requires bounded storage and an explicit loss/replay contract; it is not a default.

Within this boundary:

- **Messages.** The next `(session_id, ordinal)` is allocated and inserted in one `SERIALIZABLE` transaction. `UNIQUE(session_id, ordinal)` makes duplicate-ordinal appends a database conflict, not last-write-wins. A duplicate `messageId` is `409`.
- **Events.** The append reads the run's current maximum sequence inside the transaction and commits only when the request sequence is exactly the next one. `UNIQUE(run_id, sequence)` is the backstop. A non-next sequence or duplicate `eventId` is `409`.
- **Scope.** Every query filters on the authenticated `ownerId` and `tenantId`; composite foreign keys in the schema are a second line of defence.
- **Replay.** Message/event IDs are supplied by the caller, so replaying a committed append is detected as a duplicate conflict. These routes do **not** yet implement idempotent result replay; that belongs to the CAS/transition and effect-journal boundary.

Service authentication uses workload identity or mTLS plus scoped authorization; caller-supplied tenant IDs are cross-checked. Admin, migration, runtime, and read-only inspector roles are separated. Health endpoints reveal no secrets. See [persistence contract](../specifications/persistence-contract.md).

## Store boundary

`PersistenceStore` is a narrow interface (`src/store.ts`). Every method takes the authenticated identity and must scope all access by owner and tenant; absent and foreign records raise the same not-found error. The HTTP handler depends only on this interface, which is why tests inject a fake store and never open a database.

`PrismaPersistenceStore` (`src/prisma-store.ts`) is the only module that issues PostgreSQL SQL. A live test against a disposable PostgreSQL 16.16 instance covers cross-owner denial and concurrent ordinal/sequence allocation (`tests/prisma-live.test.mjs`, opt-in through `YANTRA_FIXTURE_POSTGRES_URL`).

## Verification

From `infra/persistence-service`:

```bash
npm ci
npm run check      # prisma validate/generate, tsc --noEmit, schema + migration invariants, build
npm run test       # builds, then runs the focused handler tests under node --test
npm audit
```

Observed on macOS arm64, Node 24.20.0, Prisma 7.10.1, TypeScript 5.9.3:

- `npm ci` installed 157 packages from the committed lockfile; `npm audit` reported 0 vulnerabilities (all and `--omit=dev`).
- `npm run check` passed: schema valid, client generated, `tsc --noEmit` clean, 25 models / 23 owner-scoped relations / 8 ordering tuples, migration reproducible at sha256 `baa2597c…38946c`, build succeeded.
- `npm run test` (without a database) passed 39 tests and skipped the one opt-in PostgreSQL test across six suites. The handler suite covers health, auth failure modes, scopes, identity cross-checks, foreign-vs-absent indistinguishability, bounds/version rejection, ordinal/sequence semantics, duplicate conflicts and generic 500 mapping.
- The HTTPS suite binds real TLS on a loopback ephemeral port with a disposable self-signed certificate generated at test time and removed afterwards. It covers a configured identity creating and reading a session, denial of a missing identity without touching the store, malformed UTF-8, an over-limit chunked request returning `413`, TLS 1.2 as the reported floor, clean listener close, a `503 service_overloaded` at the handler admission ceiling with recovery after the slot releases, the admission slot staying held after a `408` and after a client disconnect until a deferred store promise settles, an oversized `Expect: 100-continue` request rejected without `100 Continue`, invalid timer/admission configuration rejected before binding, concurrent idempotent close, and teardown of a socket that never completes the TLS handshake.

No test asserted mTLS/token introspection, deployment-managed certificate rotation, sustained throughput/load, deployment, or Python interop. The live PostgreSQL and loopback TLS paths are covered.

## Required follow-on verification

1. Extend the live PostgreSQL test to more of the store surface (events across sessions, retention/deletion) as those routes are added.
2. Implement and test the Python client/adapter against the shared storage contract, including owner/tenant propagation and typed error mapping.
3. Add the CAS/transition, effect-journal, memory-search and lease routes through the same authenticated boundary, with idempotent replay and deadlines.
4. Add real token introspection or mTLS verification, certificate rotation, rate limits and correlation IDs at the deployment edge. The listener already provides TLS 1.2, loopback binding, byte/header/time/connection/handler bounds, overload shedding and idempotent graceful close.
5. Publish a versioned OpenAPI/JSON Schema artifact generated from or checked against the TypeScript contracts so cross-language clients share one request/response agreement.
6. Rehearse migration/restore and retention/deletion before claiming any production readiness (dream_build.md 12.7).


## Disposable PostgreSQL verification

On macOS arm64 with Node 24.20.0, the initial migration applied to a disposable
PostgreSQL 16.16 instance. At that run the suite passed 27 tests (the 26 handler
tests plus the opt-in live store test), including cross-owner read and write
denials, ordered concurrent message inserts and rejection of a competing event
at the same sequence. Set `YANTRA_FIXTURE_POSTGRES_URL` only to a migrated
disposable database to reproduce the opt-in test; it creates fixture records.

The combined suite passed all 40 tests against the same disposable fixture,
including 13 loopback HTTPS listener tests. Without the fixture URL, 39 tests
pass and the live PostgreSQL test skips. The service still needs a Python
storage client. Deployments supply certificate lifecycle, verification policy
and load balancing.
