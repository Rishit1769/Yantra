# Persistence Service

The TypeScript service is the sole database owner: Prisma Client, schema, migrations, tenant enforcement, transaction boundaries, query optimization, retention/deletion, and service authentication. Python owns runtime logic and uses a generated/validated client for the language-neutral contract only.

This document covers the optional authenticated HTTP/JSON boundary implemented in `infra/persistence-service/src`. Simple local agent execution does not use it (dream_build.md 12.1, 12.9).

## Status

| Part | State |
|---|---|
| Scoped Node package, pinned Prisma 7 toolchain, schema, migration, generated client | Implemented (see [prisma.md](./prisma.md)) |
| Fixed-route HTTP/JSON handler with bounded request/response | Implemented and unit-tested |
| Authenticated capability advertisement (`GET /v1/capabilities`) | Implemented and unit-tested; reports only the guarantees this service implements |
| Owner-scoped checkpoint read (`GET /v1/runs/{id}/checkpoints/{checkpointId}`) | Implemented; handler unit-tested and live retrieval opt-in |
| Authenticated effect-attempt admission (`POST /v1/effects/authorize-attempt`) | Implemented as transport over the verified transaction-A store seam; handler unit-tested, live store proven opt-in. No dispatch, redemption or settlement route |
| Bounded keyword memory-search seam (`POST /v1/memory/search`) | Implemented and both unit- and contract-tested with a fake protected-retrieval port; fails closed and keeps `keywordSearch` false without a host-injected protected store. An opt-in `PostgresProtectedMemorySearchStore` composes the protected PostgreSQL keyword adapter with trusted host serving admission and advertises `keywordSearch` only for verified opt-in plus `memory:read` |
| Versioned OpenAPI 3.1 artifact for the implemented routes | Published at `contracts/openapi.v1.json`; drift-checked against the handler, route/scope tables and status fixtures |
| Workload-identity authentication and scope authorization | Implemented and unit-tested with fixture identities |
| Prisma-backed store for session/message/event and run-transition overlap | Implemented; session/message/event and run CAS/replay paths verified against a disposable PostgreSQL 16.16 instance |
| Bounded Node HTTPS listener (TLS 1.2 floor, loopback default) | Implemented and tested over real loopback TLS with a disposable certificate |
| Effect-journal redemption/settlement, protected memory retrieval, leases | Redemption (B) and settlement (C) remain host-only store methods with no route; the memory-search route is implemented but its protected retrieval/indexing is a host responsibility and not implemented here; a single fenced lease port exists |
| Python client/adapter for this service | Not implemented |
| mTLS/token introspection, certificate lifecycle, deployment job | Not implemented; deployment responsibility |
| Live PostgreSQL cross-owner/concurrency tests | All 126 tests passed on disposable PostgreSQL 16.16 plus 18 Python parity tests |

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
| `GET` | `/v1/capabilities` | `events:read` | Advertise only the persistence guarantees this service implements; no store, deployment or credential detail |
| `POST` | `/v1/sessions` | `sessions:write` | Create an owner-scoped session with a retention policy; `201` |
| `GET` | `/v1/sessions/{id}` | `sessions:read` | Read an authorized session; `404` for absent **and** foreign |
| `POST` | `/v1/sessions/{id}/messages` | `sessions:write` | Append one message and allocate its ordinal atomically; `201` |
| `GET` | `/v1/sessions/{id}/messages` | `sessions:read` | List messages in append order with `afterOrdinal` and `limit` |
| `POST` | `/v1/runs` | `sessions:write` | Create a run with its immutable definition pointer and `run.created` admission event at sequence 1; `201` |
| `GET` | `/v1/runs/{id}` | `events:read` | Read authorized state, state version and event cursor; `404` for absent **and** foreign |
| `POST` | `/v1/runs/{id}/transitions` | `events:write` | Expected version/state CAS + exactly one next event + optional checkpoint + exact replay receipt; `200` |
| `POST` | `/v1/runs/{id}/events` | `events:write` | Append the exact next per-run event sequence; `409` on non-next or duplicate |
| `GET` | `/v1/runs/{id}/events` | `events:read` | List events with `afterSequence` and `limit` |
| `GET` | `/v1/runs/{id}/checkpoints/{checkpointId}` | `events:read` | Read one committed safe boundary; `404` for absent, foreign or wrong-run |
| `POST` | `/v1/effects/authorize-attempt` | `effects:write` | Admit one pre-provisioned first effect attempt from a host-minted single-use claim; consumes the approval and records the attempt without dispatching |
| `POST` | `/v1/memory/search` | `memory:read` | Bounded owner-scoped keyword search over a host-owned protected retrieval port; fails closed with `503` when that port is absent, and an opted-in admitted composition confirms trusted host serving admission before the adapter and again after payload hydration but before its exact renewal and final database re-check, then HTTP verifies and minimizes synchronously |

Run creation is the admission boundary: the new run starts in `created` at version `0`, and the same transaction writes its `run.created` event at sequence `1`. The transition route is the only place that advances state. It compares both `expectedVersion` and `currentState` against the stored row, requires `expectedEventSequence` to be the next per-run sequence, and commits the state update, ordered event, optional checkpoint and replay receipt in one `SERIALIZABLE` transaction. An undocumented or terminal-reopening state edge is `409`.

A transition body is bounded to the same identifiers as the event route plus `idempotencyKey`, `expectedVersion`, optional `nextVersion` (must equal `expectedVersion + 1`), `expectedEventSequence`, an optional `schemaVersion` (`"1"` or the Python transition contract version), and an optional checkpoint whose `stateVersion`/`eventCursor` must describe the commit. The owner and tenant always come from the authenticated identity; an optional body assertion is only cross-checked. A foreign run is `404` before any state or receipt lookup.

The transition receipt is keyed by `(owner_id, tenant_id, idempotency_key)` and stores a canonical request digest beside the original result. Repeating the exact normalized request returns the same result with `replayed: true`; reusing the key with any changed field is `409`. Receipt storage is the additive migration `20261202010000_run_transition_receipts`; the initial migration is unchanged and pinned by checksum.

Responses carry `schemaVersion: "1"`. A request may declare `X-Yantra-Api-Version`; a value other than `1` is rejected with `unsupported_api_version`.

`GET /v1/capabilities` is the authenticated negotiation surface for a runtime that must verify durable guarantees before admission (dream_build.md 12.1). It returns the static implemented set: `durable` and `atomicTransitions` are true because state, ordered event, optional checkpoint and replay receipt commit in one transaction, while `durableEffectJournal`, `keywordSearch`, `vectorSearch` and `distributedLeases` are false by default. `durableEffectJournal` stays false because only transaction A is reachable over HTTP: claim redemption (B) and settlement (C) remain host-only and fenced distributed guarantees are not proven. `keywordSearch` stays false unless the handler is composed with the verified opt-in `PostgresProtectedMemorySearchStore` and the authenticated caller also carries `memory:read`; legacy or partially configured admission ports stay false, and any further protected indexing/derived-deletion work keeps it unadvertised in the default deployment. `vectorSearch` remains false because vectors and external embedding calls are not implemented. The nested `capabilities.schemaVersion` is the numeric backend schema version; the envelope `schemaVersion` remains the string API version. Capability negotiation requires `events:read` and is deliberately not a liveness probe — `/v1/health` remains the unauthenticated readiness check.

`GET /v1/runs/{id}/checkpoints/{checkpointId}` returns the exact committed safe boundary a runtime needs to resume. One owner-scoped query filters on checkpoint id, run and the authenticated owner/tenant together; an absent checkpoint, another principal's checkpoint and a checkpoint attached to a different run are the same `404`. The response is minimized to `checkpointId`, `runId`, `stateVersion`, `eventCursor`, `digest`, `stateRef` and `createdAt` and does not echo the principal. Both path segments must be UUIDs; a malformed one is `400 invalid_request`. The committed checkpoint id is already returned by a transition, so a caller recovers the boundary by reading that id or by replaying the same idempotency key.

`POST /v1/effects/authorize-attempt` is the transport for durable effect-journal transaction A. It requires the dedicated `effects:write` grant — session, event, lease and execution scopes do not imply the right to consume an approval or admit an attempt — and validates the exact bounded payload before touching the store: the pre-provisioned `effectId`, `runId`, `taskId`, `executionId`, `approvalId`, immutable `proposalDigest`, `target`/`operation`/optional `accountRef`, `policyVersion`, `idempotencyRef`, `expectedVersion`, `leaseId`, `fencingVersion`, the host-minted single-use `claim` (`claimId`, `dispatchClaimHash`, `issuedAt`, `expiresAt`) and the authorization `eventId`. No `schemaVersion` field is accepted, matching the store parser, and unknown fields are `400`. `expectedVersion` is 0: later attempts need separate retry authority and are `409`.

The store, not the route, owns the live-policy authority and the database clock. Inside one `SERIALIZABLE` transaction it locks the scoped run, task, tool execution and linked `kind=TOOL` invocation, the pre-provisioned effect, the latest lease and the approval; samples `clock_timestamp()` and the synchronous host policy version after every lock; revalidates the immutable binding, latest worker fence, unconsumed/unexpired approval, claim lifetime and the recomputed canonical claim digest; then consumes the approval, records the attempt and appends the `effect.authorized` event together. An absent or foreign effect, run, task, execution or approval is the same `404`; a stale effect version, consumed approval or competing admission is `409`; a stale policy, expired claim, expired lease/approval/run deadline, mismatched claim digest or foreign fence is `403 effect_denied`. A store injected without the effect capability, or without a trusted live authority, fails closed with `503 persistence_unavailable` and writes nothing. Owner and tenant come only from the verified identity; a body assertion is cross-checked and ignored.

The route never dispatches, settles, mints evidence or reaches transactions B and C: those remain host-only store methods with no HTTP surface. The response is deliberately minimal — `effectId`, `effectState` (`AUTHORIZED`), `attemptNumber`, `executionId`, `approvalId`, `approvalConsumedAt`, `policyVersion`, `proposalDigest`, `idempotencyRef`, `eventId`, `eventSequence`, `committedVersion` and `committedAt`. Claim material (`claimId`, `dispatchClaimHash`, claim issue/expiry), the lease/worker binding, target/account detail and every private journal or evidence row are omitted, so no response can be turned into a usable dispatch permit. `GET /v1/capabilities` continues to report `durableEffectJournal: false` until redemption and settlement are verified end to end.

`POST /v1/memory/search` is a bounded, owner-scoped keyword retrieval seam (dream_build.md 12.6, 14.2-14.4), not a keyword index. The Prisma `MemoryRecord` stores only a protected `content_ref` plus source refs, sensitivity, retention, confidence and timestamps, so the route never searches that locator as text, never persists a cleartext corpus and never invents retrieval authority. It requires the dedicated `memory:read` grant, takes owner/tenant only from the verified identity, cross-checks and ignores a body assertion, and parses bounded fields: `query` (1-512 characters, no control characters), optional `allowedKinds`/`scopeRefs` (up to 32 each), `maxResults` 1-50, `tokenBudget` 8-4096, an optional `timeFilter` (`after <= before`) and `searchStrategy` `keyword` only. Unknown fields, vectors, external embedding routes and raw content fields are `400`.

The route delegates to an optional host-owned `MemorySearchStore` port that must resolve *current* protected content under the authenticated scope, purpose, provenance and retention policy. The handler then re-verifies every candidate before it reaches the wire: owner/tenant must equal the identity, retention must be active, `expiresAt` must be in the future, `scoreType` must be `keyword`, score/confidence must be in [0,1], record ids must be unique, and the result and snippet budgets (`tokenBudget × 4` characters) must hold. A single foreign, expired, retention-disabled or otherwise unverifiable candidate fails the whole request with a generic `503 persistence_unavailable` that echoes neither the query nor content. When no port is injected the route also fails closed with `503`, and `keywordSearch` stays false; vectors, protected indexing and derived-deletion remain separate work tracked in [memory-storage.md](./memory-storage.md). The response is versioned and bounded: `schemaVersion`, then `search` with `strategy`, host-owned `purpose`, `count` and hits (`recordId`, `score`, `scoreType`, `sourceRefs`, `snippet`, `confidence`). It never carries a `contentRef`, owner/tenant, embedding locator or raw metadata.

An explicit opt-in composition, `PostgresProtectedMemorySearchStore`, wires the existing protected PostgreSQL keyword adapter to this route. A deployment passes it as `HandlerOptions.memorySearch` (or on a combined store facade) together with the existing host hydration authority/resolver, a required bounded opaque `backendIdentity` assigned by the trusted host to the exact database/restored incarnation and rotated on restore or replacement, and a required `MemoryServingAuthority`. Before invoking the adapter the composition confirms current serving admission for that exact configured backend identity and authenticated owner/tenant, and the adapter awaits the same confirmation again after payload hydration but before its exact hydration renewal and final live epoch/retention/revocation database re-check. Any denial, revocation or expiry that happens while that confirmation is awaited is therefore observed before a hit is built, and the HTTP handler verifies and minimizes the returned result synchronously with no further awaited serving callback after exact evidence has been checked. Denial is `403 forbidden`, while missing, malformed or errored admission is `503 persistence_unavailable`; a pre-query failure happens without a candidate query, content access or response content. A revocation that commits after the final database re-check and before release remains outside this fence, as with any live check boundary, but no protected snippet is held across a serving-authority await. The trusted admission is host-owned only: no request field or generic proof can grant it, the identity is never derived from a URL, credential or caller input, and `parseMemorySearch` rejects unknown fields. Legacy `MemorySearchStore` injection stays compatible and never advertises `keywordSearch`; partial admission configuration fails closed. The capability is advertised as `true` only for an opted-in composition and a caller with `memory:read`.

## Published contract artifact

`contracts/openapi.v1.json` is the machine-readable agreement for exactly the routes above (OpenAPI 3.1, `info.version` `1.0.0`, bearer security, `application/json` only). It is written by hand from the implemented contracts and is not a generated projection of the Prisma schema; it publishes only behaviour the handler implements today.

- Every operation declares its method, path, `operationId`, the optional `X-Yantra-Api-Version` header, its `x-yantra-scope`, bounded request schema and one success response. Health is the only unauthenticated operation and the only one with a numeric top-level `schemaVersion`; `GET /v1/capabilities` nests a numeric backend schema version inside its `capabilities` object while its envelope `schemaVersion` remains the string `"1"`.
- Error responses share one `ErrorEnvelope` whose `code` enum is the handler's complete taxonomy (`invalid_request`, `unsupported_api_version`, `payload_too_large`, `unauthenticated`, `insufficient_scope`, `identity_mismatch`, `forbidden`, `not_found`, `conflict`, `effect_denied`, `persistence_unavailable`, `internal_error`, `method_not_allowed`). `401` documents `WWW-Authenticate: Bearer`; `405` documents `Allow: GET, POST`.
- Transition requests document the canonical replay contract: `idempotencyKey`, `expectedVersion`/`nextVersion`, `expectedEventSequence`, the exact event and the optional checkpoint. The result documents `replayed`, `requestDigest` and `committedAt`, so a client can rely on exact replay rather than guessing.
- Deliberately absent: a `servers` origin (the deployment owns the address and TLS termination), credentials or token formats, retention/deletion, effect-claim redemption (transaction B), effect settlement (transaction C) and lease behaviour beyond the single claim/renew route. The memory-search operation documents the bounded seam only: the protected-retrieval implementation, indexing and derived-deletion are host responsibilities and are not published. The artifact is versioned by path (`/v1`) and by `info.version`; a breaking change needs a new major artifact rather than an edit in place.

`npm run check:contract` runs `scripts/check-contract.mjs` after the TypeScript build and enforces three layers:

1. **Structure and drift.** Every `$ref` resolves; the artifact's path/method set equals the routes listed in the `src/http.ts` header; the router's resource and leaf segment literals equal the artifact's; the `authorize(...)` scope set equals the artifact's `x-yantra-scope` values; every path parameter is declared; health stays unauthenticated; bodied operations declare a request schema.
2. **Scope coverage.** Each operation is driven through the real handler with a fixture identity whose only scope is the one the artifact declares (asserting the documented success status), then with one different scope (asserting `403 insufficient_scope`).
3. **Fixture conformance.** Request and response fixtures for every documented status are validated against the artifact's schemas, including absent/foreign (`404`), stale or competing conflict (`409`), key mismatch (`409`), undocumented edge and terminal reopen (`409`), stale or expired effect claim (`403 effect_denied`), missing effect authority (`503`), missing protected-retrieval authority and foreign/expired/retention-disabled/unverified memory candidates (`503`), unsupported version, page-limit, method-not-allowed (`405` with `Allow`), oversized (`413`), unavailable (`503`), unhandled (`500`) and exact replay (`replayed: true` with unchanged `committedAt`). Schema-negative fixtures also prove the effect request rejects `schemaVersion`, a short claim digest or a missing claim, that the effect confirmation cannot carry claim material or a later attempt number, and that the memory-search request rejects an overlong query or a vector strategy while a hit cannot carry a `contentRef` or an out-of-range score. All fixtures use fixed identifiers, a fake store and a fixture token verifier; no database, socket or real credential is used.

Layers 1 and 2 are the drift guard: adding a route or route scope without updating the artifact (or vice versa) fails the check. Layer 3 is the client-facing guarantee: future Python clients can generate or validate against the artifact and get the same shapes the tests see.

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
- Admin, migration, runtime and read-only inspector roles remain separate deployment concerns; only the seven scopes above are implemented (`sessions:read`, `sessions:write`, `events:read`, `events:write`, `leases:write`, `executions:write`, `effects:write`).

The service holds no credentials, logs no tokens, and the health route reveals no secrets.

## Bounds and error mapping

- JSON body limit: 1 MiB (`MAX_REQUEST_BYTES`), measured in UTF-8 bytes; exceeding it is `413 payload_too_large` before parsing.
- List page: default 50, maximum 200 (`MAX_PAGE_LIMIT`); cursors must be non-negative integers.
- Path identifiers must be UUIDs; message/event identifiers, event types, content/sensitivity/retention references and optional actor/payload references are length-bounded.

| Condition | HTTP | `error.code` |
|---|---|---|
| Missing/invalid identity | 401 | `unauthenticated` |
| Missing scope or identity mismatch | 403 | `insufficient_scope`, `identity_mismatch`, `effect_denied` |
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
- **Runs.** Creation checks the session owner and inserts the run plus its `run.created` event in one transaction. A duplicate `runId` is `409`; a foreign session is `404`.
- **Transitions.** The transaction reads the scoped run, resolves an existing receipt first, then compares `currentState`/`expectedVersion`, verifies the next event sequence, performs a typed `updateMany` CAS on state and version, inserts exactly one event, the optional checkpoint and the receipt. A zero-row CAS, stale sequence, duplicate checkpoint or duplicate event rolls the whole transaction back. `UNIQUE(run_id, sequence)` on `event` and `UNIQUE(run_id, state_version)` on `checkpoint` are the database backstops.
- **Events.** The append reads the run's current maximum sequence inside the transaction and commits only when the request sequence is exactly the next one. `UNIQUE(run_id, sequence)` is the backstop. A non-next sequence or duplicate `eventId` is `409`.
- **Scope.** Every query filters on the authenticated `ownerId` and `tenantId`; composite foreign keys in the schema are a second line of defence.
- **Replay.** Transition receipts implement exact replay: the same `(owner, tenant, idempotencyKey)` and canonical digest returns the original result with `replayed: true`, while a changed digest is `409`. Message/event routes do not replay; their caller-supplied IDs turn a repeat into a duplicate conflict.

Service authentication uses workload identity or mTLS plus scoped authorization; caller-supplied tenant IDs are cross-checked. Admin, migration, runtime, and read-only inspector roles are separated. Health endpoints reveal no secrets. See [persistence contract](../specifications/persistence-contract.md).

## Store boundary

`PersistenceStore` is a narrow interface (`src/store.ts`). Every method takes the authenticated identity and must scope all access by owner and tenant; absent and foreign records raise the same not-found error. The HTTP handler depends only on this interface, which is why tests inject a fake store and never open a database.

`PrismaPersistenceStore` (`src/prisma-store.ts`) is the only module that issues PostgreSQL SQL. It implements `PersistenceStore` plus the separate optional `EffectAuthorizationStore` capability (`authorizeEffectAttempt`). The HTTP handler depends only on `PersistenceStore` and resolves that capability at request time: a store that does not implement it, or a `PrismaPersistenceStore` constructed without a `TrustedEffectAuthority`, returns `503 persistence_unavailable` for the effect route and writes nothing. There is no caller-supplied policy fallback. A live test against a disposable PostgreSQL 16.16 instance covers cross-owner denial on the session, run and transition paths, concurrent ordinal/sequence allocation, run creation with its admission event, stale and competing CAS with a single winner, exact replay of a duplicate canonical request, key reuse with a changed digest, and rollback of state/event/checkpoint/receipt on a unique conflict (`tests/prisma-live.test.mjs`, opt-in through `YANTRA_FIXTURE_POSTGRES_URL`). Transaction-A admission itself is covered by `tests/effect-transaction-a.test.mjs` and replayed through `tests/effect-authorize-route.test.mjs` for the public route; redemption and settlement stay host-only.

## Verification

From `infra/persistence-service`:

```bash
npm ci
npm run check      # prisma validate/generate, tsc --noEmit, schema + migration + contract checks, build
npm run test       # builds, runs the focused handler tests, then the contract check
npm audit
```

Observed on macOS arm64, Node 24.20.0, Prisma 7.10.1, TypeScript 5.9.3:

- `npm ci` installed 157 packages from the committed lockfile; `npm audit` reported 0 vulnerabilities (all and `--omit=dev`).
- `npm run check` passed: schema valid, client generated, `tsc --noEmit` clean, 32 models / 32 owner-scoped relations / 15 ordering tuples, all six migrations reproducible (initial SHA-256 `baa2597c…38946c`, receipt migration `fc5474a3…842959`, then the additive outcome, evidence, outbound-intent and settlement migrations), build succeeded, and the contract check passed for 16 operations, 16 documented routes, 8 scopes, 33 error fixtures and 25 schema-negative fixtures.
- `npm run test` without a database passed 113 tests and skipped 79 opt-in PostgreSQL tests across thirteen suites, then passed the contract check. The handler suite covers health, auth failure modes, scopes, identity cross-checks, foreign-vs-absent indistinguishability, bounds/version rejection, ordinal/sequence semantics, duplicate conflicts, run creation, state read, checkpoint transitions, stale-version conflicts, exact replay, mismatched-key conflicts, invalid state edges, capability negotiation, owner-scoped checkpoint retrieval, fenced leases, execution settlement and generic 500 mapping; the `effect-authorize-route` suite covers the effect route's scope denial, foreign identity assertion, unknown/malformed fields, stale-claim refusal, missing-authority fail-closed and minimal confirmation; the `memory-search` suite covers the dedicated `memory:read` scope, missing protected-retrieval authority, foreign/expired/retention-disabled/unverified candidates, result/snippet budgets, request bounds, the `keywordSearch: false` default advertisement, and the opt-in `PostgresProtectedMemorySearchStore` fixture composition (required configured backend identity with no default, two stores sharing one scope but differing in backend identity where one's admission is refused by the other before any query, admission denial before any query/content, confirmation after hydration but before the exact renewal and final database re-check for direct callers, denial before the final re-check, revocation/epoch-bump/tombstone/expiry during the final serving confirmation await with no hit directly or at HTTP, synchronous verified/minimized release after the port returns with no extra awaited callback, authenticated scoped bounded search through the real adapter code path with a fixture Prisma client, partial opt-in fail-closed, and scope-gated capability advertisement). The live PostgreSQL fixture adds an opt-in composition test and a live revocation-during-final-confirmation case; it was not executed in this change, the orchestrator runs the disposable PostgreSQL fixture.
- The HTTPS suite binds real TLS on a loopback ephemeral port with a disposable self-signed certificate generated at test time and removed afterwards. It covers a configured identity creating and reading a session, denial of a missing identity without touching the store, malformed UTF-8, an over-limit chunked request returning `413`, TLS 1.2 as the reported floor, clean listener close, a `503 service_overloaded` at the handler admission ceiling with recovery after the slot releases, the admission slot staying held after a `408` and after a client disconnect until a deferred store promise settles, an oversized `Expect: 100-continue` request rejected without `100 Continue`, invalid timer/admission configuration rejected before binding, concurrent idempotent close, and teardown of a socket that never completes the TLS handshake.

No test here asserted mTLS/token introspection, deployment-managed certificate rotation, sustained throughput/load, deployment, or Python interop. The loopback TLS path is covered; the PostgreSQL tests are opt-in and require a migrated disposable fixture. `bash scripts/verify-postgres-fixture.sh` from the repository root ran the whole Node suite (126 passed, 0 skipped) plus 18 Python transition/checkpoint parity tests against a private disposable PostgreSQL 16.16 cluster, and passed.

## Required follow-on verification

1. Extend the opt-in PostgreSQL test to retention/deletion as those routes are added.
2. Implement and test the Python client/adapter against the shared storage contract, including owner/tenant propagation and typed error mapping.
3. Route effect-claim redemption (transaction B) and settlement (transaction C) only after their executor, idempotency and reconciliation semantics are verified, and keep `durableEffectJournal` false until then. The opt-in `PostgresProtectedMemorySearchStore` composition now advertises `keywordSearch` only for an explicitly configured deployment and `memory:read` callers; complete a separately verified deployment (host protected content storage/resolver, production serving authority and tombstone-driven derived deletion) before treating PostgreSQL memory serving as deployed, while the default `POST /v1/memory/search` seam already fails closed without them.
4. Add real token introspection or mTLS verification, certificate rotation, rate limits and correlation IDs at the deployment edge. The listener already provides TLS 1.2, loopback binding, byte/header/time/connection/handler bounds, overload shedding and idempotent graceful close.
5. Keep `contracts/openapi.v1.json` in step as the remaining effect-journal, protected-memory and lease routes land, and generate the Python client from it rather than from hand-written models. The artifact currently covers only the implemented v1 routes.
6. Rehearse migration/restore and retention/deletion before claiming any production readiness (dream_build.md 12.7).


## Disposable PostgreSQL verification

On macOS arm64 with Node 24.20.0, the initial migration applied to a disposable
PostgreSQL 16.16 instance. Before the run-transition routes were added, that run
passed 27 tests (the 26 handler tests plus the opt-in live store test), including
cross-owner read and write denials, ordered concurrent message inserts and
rejection of a competing event at the same sequence.

The additive receipt migration was then applied to the same kind of disposable
instance and the full suite passed 49 of 49 tests before the checkpoint-read
case was added. The second opt-in test covers
run creation with its admission event, authorized state read, a foreign run
denied on both read and transition (`404`), stale and competing CAS with exactly
one winner (`409` for the loser), exact replay of a duplicate canonical request
(same commit instant and digest), idempotency-key reuse with a changed digest
(`409`), and rollback of state, event, checkpoint and receipt when a transition
conflicts, followed by a corrected retry that commits. A third opt-in test was
added with the checkpoint read: it reads the committed boundary for its owner
and expects a foreign principal, a different run boundary and an absent
identifier all to return `404`. That third case must be run against a migrated
disposable fixture; it has not been executed in this change.

Set `YANTRA_FIXTURE_POSTGRES_URL` only to a migrated disposable database with
all committed migrations applied to reproduce the opt-in tests; they create
fixture records. Without the fixture URL the suite reports 83 passed and 30
skipped (113 tests total); the one-command
`scripts/verify-postgres-fixture.sh` run exercises all 113 against a private
disposable PostgreSQL 16.16 cluster. The Python wire client and atomic
transition adapter are available. The full shared Storage adapter remains in progress.
Deployments supply certificate lifecycle, verification policy and load
balancing.
