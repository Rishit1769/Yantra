# Persistence Contract

The planned TypeScript persistence service owns the language-neutral PostgreSQL contract. Its operations include create/get session, create/get run, compare-and-set run transition with event append, append/list events by cursor, create/get checkpoint, record model/tool attempt, approval lifecycle, workflow/task records, and retention/deletion requests. Each mutation carries tenant context, request ID, idempotency key where meaningful, expected version, and schema version.

Service errors normalize to validation, unauthorized, forbidden, not-found, conflict/stale-version, unavailable, deadline, quota, and unknown. The service enforces tenant filters on every query. HTTP request replay is safe only where the endpoint's idempotency semantics explicitly define it. Multi-entity operations use a local PostgreSQL transaction inside the service; no distributed transaction spans Python/provider/tool and database. Contract changes are additive within major version; destructive schema/API migration requires compatibility window. See [service transport](../database/persistence-service.md).

## In-memory ownership boundary

The Python in-memory adapter binds each storage view to an immutable `Principal` that carries owner, tenant, instance, channel or device, policy reference, and trust level. The host constructs the principal from its authentication result. The principal's owner and tenant determine access to existing sessions.

`InMemoryStorage()` uses an instance-private principal whose owner is also its effective tenant. Trusted host code can call `InMemoryStorage.bind_principal(principal)` to obtain a `BoundInMemoryStorage` view of the same store. The view assigns ownership on creation and checks exact owner and tenant equality before accessing an existing session. Absent and foreign sessions produce the same typed `RecordNotFoundError` for lookups and updates. Creation enforces global session ID uniqueness, and all views share global event ID uniqueness and per-run event ordering.

`bind_principal` is reserved for trusted host code. Session metadata cannot override the principal's ownership. This pre-release API addition covers in-memory session, message, and event access.
