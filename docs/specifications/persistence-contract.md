# Persistence Contract

The TypeScript persistence service owns the language-neutral PostgreSQL contract. Implemented operations are create/get session, authenticated capability advertisement, create/get run, compare-and-set run transition with event append and optional checkpoint, append/list events by cursor, and owner-scoped checkpoint read. Planned operations are model/tool attempt recording, approval lifecycle, workflow/task records, schedules, leases and retention/deletion requests. Each mutation carries tenant context from authentication, request ID and schema version; transitions additionally carry an idempotency key and expected state version.

Service errors normalize to validation, unauthorized, forbidden, not-found, conflict/stale-version, unavailable, deadline, quota, and unknown. The service enforces tenant filters on every query. HTTP request replay is safe only where the endpoint's idempotency semantics explicitly define it. Multi-entity operations use a local PostgreSQL transaction inside the service; no distributed transaction spans Python/provider/tool and database. Contract changes are additive within major version; destructive schema/API migration requires compatibility window. See [service transport](../database/persistence-service.md).

## Published artifact

The implemented operations above are published as OpenAPI 3.1 at [openapi.v1.json](../../infra/persistence-service/contracts/openapi.v1.json) (`info.version` `1.0.0`, bearer security, `application/json` only, optional `X-Yantra-Api-Version: 1`). It is the reference for a future Python client: request/response field names, bounds, enums (run states, roles, provenance, error codes), the exact transition replay fields and the documented status per route. It intentionally omits the deployment origin, token formats and the planned operations listed above, and it does not substitute for the live PostgreSQL behaviour documented in [persistence-service.md](../database/persistence-service.md).

`npm run check:contract` keeps the artifact honest against the implementation in three layers: route/method and scope drift against `src/http.ts`; a per-operation dispatch with exactly the artifact's declared scope (and denial with a different one); and request/response fixtures for every documented status, replayed through the real handler and validated against the artifact's schemas. Adding, removing or re-scoping a route without updating the artifact fails the check, and a response the handler produces but the artifact does not describe fails it too. The check uses fixed fixture identifiers, a fake store and a fixture token verifier; it needs no database, socket or credential.

## Run creation, state read and transition

`POST /v1/runs` requires `sessions:write`, takes `sessionId` and `definitionVersion`, and atomically inserts a run in `created` at state version `0` plus its `run.created` event at sequence `1`. `GET /v1/runs/{id}` requires `events:read` and returns the authenticated owner's `state`, `stateVersion`, `eventCursor` and bounded definition/deadline/budget fields. A run outside the verified owner/tenant is indistinguishable from an absent run (`404`).

`POST /v1/runs/{id}/transitions` requires `events:write` and accepts a bounded request:

| Field | Meaning |
|---|---|
| `schemaVersion` | Optional; `"1"` or `yantra.persistence-transition.v1`. Any other value is `unsupported_api_version`. |
| `currentState`, `nextState` | Must be an edge in `yantra.core.states`; terminal states never reopen. Version `0` is only coherent with `created`. |
| `expectedVersion` | Exact CAS value of `run.state_version`; a stale caller gets `409`. |
| `nextVersion` | Optional; when present it must equal `expectedVersion + 1`. |
| `expectedEventSequence` | Must equal the run's next event sequence and the supplied event's `sequence`. |
| `event` | Bounded event identifier, schema version `1`, UTC timestamp and optional opaque actor/payload references. |
| `checkpoint` | Optional safe boundary: UUID, digest (64 lowercase hex), optional opaque `stateRef`; `stateVersion`/`eventCursor` must describe the commit. |
| `idempotencyKey` | Bounded owner-scoped key. |

One transaction resolves an existing receipt, compares both `currentState`/`expectedVersion`, verifies the event cursor, performs a typed `(state, stateVersion)` compare-and-set, inserts exactly one event, the optional checkpoint and the receipt. Any stale version, competing writer, duplicate event/checkpoint or zero-row CAS rolls the transaction back; no partial state, event or checkpoint remains. State, event and checkpoint become visible together or not at all.

The replay receipt is keyed by `(ownerId, tenantId, idempotencyKey)` and stores a canonical SHA-256 digest of the normalized request beside the committed result. Repeating the same canonical request returns the original result with `replayed: true` and the original commit instant; reusing the key with any changed field is `409`. The digest includes identity, run/session, both states, both versions, event cursor, event fields, checkpoint and key, so a replay cannot substitute different evidence. A request that never committed leaves no receipt and may be corrected under the same key.

## Capability negotiation and checkpoint retrieval

`GET /v1/capabilities` requires `events:read` and returns the negotiated persistence surface a runtime needs before admission (dream_build.md 12.1). The envelope `schemaVersion` is the string API version `"1"`; the nested `capabilities.schemaVersion` is the numeric backend schema version. `durable` and `atomicTransitions` are `true`; `durableEffectJournal`, `keywordSearch`, `vectorSearch` and `distributedLeases` are `false` because those routes are not implemented. The payload is a static, verified description of implemented behaviour, not a liveness probe; `/v1/health` remains the unauthenticated readiness check. A runtime must still refuse a capability it requires and does not receive.

`GET /v1/runs/{id}/checkpoints/{checkpointId}` requires `events:read` and returns the exact committed safe boundary under the authenticated owner/tenant and path run. One query filters on checkpoint id, run and owner/tenant together, so an absent checkpoint, a foreign checkpoint and a checkpoint attached to a different run are the same `404`. The response is minimized to `checkpointId`, `runId`, `stateVersion`, `eventCursor`, `digest`, optional `stateRef` and `createdAt`; it does not echo the principal. Both path segments must be UUIDs, and a malformed segment is `400 invalid_request`. A transition returns its committed `checkpointId`, so recovery reads that exact boundary or replays the same idempotency key; the service does not guess a nearest boundary.

## In-memory ownership boundary

The Python in-memory adapter binds each storage view to an immutable `Principal` that carries owner, tenant, instance, channel or device, policy reference, and trust level. The host constructs the principal from its authentication result. The principal's owner and tenant determine access to existing sessions.

`InMemoryStorage()` uses an instance-private principal whose owner is also its effective tenant. Trusted host code can call `InMemoryStorage.bind_principal(principal)` to obtain a `BoundInMemoryStorage` view of the same store. The view assigns ownership on creation and checks exact owner and tenant equality before accessing an existing session. Absent and foreign sessions produce the same typed `RecordNotFoundError` for lookups and updates. Creation enforces global session ID uniqueness, and all views share global event ID uniqueness and per-run event ordering.

`bind_principal` is reserved for trusted host code. Session metadata cannot override the principal's ownership. This pre-release API addition covers in-memory session, message, and event access.
