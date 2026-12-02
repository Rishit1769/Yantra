# Persistence Architecture

## Storage modes

Three adapters implement one asynchronous persistence port: an in-memory adapter for explicit ephemeral testing, a SQLite adapter for default durable local execution, and an optional authenticated TypeScript/Prisma/PostgreSQL service for shared durability. They share semantics wherever supported, not identical guarantees; `PersistenceCapabilities` reports what a selected backend actually provides.

Python runtime contracts depend on a language-neutral, versioned persistence port. The TypeScript service implements that port using Prisma Client and owns all database queries and Prisma Migrate execution. The Python package must not import Prisma, generated TypeScript types, SQL drivers for application persistence, or database schema assumptions beyond the API contract.

## Memory mode: ephemeral atomic transitions

The in-memory adapter implements the same typed transition boundary as the durable adapters while remaining explicitly non-durable. One store-wide `asyncio.Lock` covers the whole commit: principal and owner scoping, the run/session binding, the compare-and-set on the caller's expected version and current state, the state update, the ordered event append, the optional safe checkpoint and the idempotency receipt. Two writers that expect the same version cannot both commit; the loser receives `StorageConflictError` and no total order is assumed. A transition rejected before its commit point mutates nothing, so a stale, mismatched or cross-owner request never leaves a half-applied state, event cursor or checkpoint.

Idempotency receipts are keyed by the authenticated owner identity and the request's idempotency key. Replaying the same canonical request returns the original committed `TransitionResult` (with `replayed=True` and the original commit instant); reusing the key with a different request digest raises `IdempotencyConflictError`. The adapter reports `atomic_transitions=True` with `durable=False`, `durable_effect_journal=False` and no distributed leases.

Memory mode is a fixture and testing backend, not a recovery mechanism. The lock is in-process only: committed state, event order, checkpoints and receipts are lost at process exit, there is no journal or restart assurance, and one event loop per store is assumed. Consequential external writes therefore require a backend with a verified durable effect journal; they must not be authorized against memory mode. Durable SQLite and the optional Prisma/PostgreSQL service follow the same transition contract separately, with their own transactional compare-and-set and rollback evidence.

## Transport

**Initial transport recommendation: authenticated HTTP/JSON over TLS**, using versioned routes and OpenAPI/JSON Schema generated/validated from shared contract artifacts. It is simple to debug, deploy, proxy, and secure for the expected low-frequency durable operations. gRPC offers generated typed clients and efficient streaming but adds protobuf/toolchain and operational complexity; database drivers in Python would violate ownership; in-process bindings defeat service separation. See the [comparison](../database/persistence-service.md).

Avoid remote calls for transient token chunks, local loop state, and every state tick when only final/safe-boundary durability is required. When persistence is unavailable, durable mode fails closed for writes that cannot be safely buffered, marks outcome unknown where a request may have committed, and does not claim durability. Optional local mode may continue in memory with an explicit non-durable result. Recovery uses idempotency keys, version checks, and reconciliation; no cross-language distributed transaction is assumed.
