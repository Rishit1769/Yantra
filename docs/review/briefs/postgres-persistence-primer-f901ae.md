Domain: postgres-persistence
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
Initial scope: infra/persistence-service, docs/database/prisma.md
Use the approved task's acceptance checks and verify current state before implementation.

The optional Node package under infra/persistence-service owns Prisma 7, PostgreSQL schema/migration and generated client. The lock fixes a transitive Effect advisory and the clean staging npm audit passed. Schema checks and reproducible migration generation are offline and share no live DB URL. Bootstrap requires environment-provided DATABASE_URL only for real runtime or migration operations. No service endpoints or live PostgreSQL migrations have been tested. Keep the Python boundary versioned/authenticated and preserve the shared storage contract.


31c934b adds transport-neutral /v1 authenticated session, message and event handlers with an injected verifier and owner-scoped Prisma queries. Test with npm run check and npm test from infra/persistence-service. Opt-in YANTRA_FIXTURE_POSTGRES_URL exercises the migration-backed store on a disposable instance. Live PostgreSQL 16.16 verified owner denial, concurrent message ordering and competing appends. TLS listener and Python storage client remain separate tasks.


The optional startHttpsServer listens on loopback by default, TLS 1.2 minimum, with host-supplied certificate/key/store/verifier. A listener-wide admission cap is held until work actually settles, including after a response times out or disconnects. Strict UTF-8, bounded headers/bytes/time and teardown of pre-handshake sockets are tested. npm run check and npm test from infra/persistence-service; loopback TLS requires local openssl and migrated fixture is opt-in. Deployment owns identity verification policy and certificate lifecycle.


The service adds authenticated run create/read and CAS transition with ordered event/checkpoint plus owner-scoped canonical replay. Receipt table migration is additive; init checksum is unchanged. Run-state edges match Python core. The live PostgreSQL test proves scoped denial, CAS concurrency, exact replay and late rollback. Cross-language client and complete durable effect, search and lease operations are separate.


Versioned OpenAPI 3.1 artifact at infra/persistence-service/contracts/openapi.v1.json describes current HTTP handler operations. npm run check/test both run check:contract after build. The checker matches the route table against the artifact and dispatches real handler fixtures for scope/parity, success/error and replay shapes. Update artifact, route table and fixture contracts together.


PostgresServiceClient is optional HTTPX client for current wire v1. It has one bounded deadline covering token acquisition/I/O, fixed HTTPS origin/path IDs, response identity encoding and raw byte caps, strict envelopes and uncertain mutation failures. Live loopback TLS with a verified local cert and migrated PostgreSQL 16.16 passed. Ref-only messages/events are not the full Python Storage contract. Test tests/unit/test_v1_postgres_client.py.


PostgresTransitionPort adapts atomic transitions only, requires separately provisioned run with event cursor starting after the admission event, and maps exact confirmed receipt with no automatic fallback. PayloadRef always includes canonical event digest even when a trusted producer supplies a locator. Full Storage requires protected payload storage/retrieval and session-wide event query, plus lifecycle negotiation. Tests in tests/unit/test_v1_postgres_transition_port.py.


Authenticated GET /v1/capabilities advertises implemented backend guarantees, distinct from readiness. GET /v1/runs/{runId}/checkpoints/{checkpointId} reads the exact committed boundary under owner, tenant and run; both require events:read. Node checks cover 12 routes and all 54 passed with the live fixture. Update the Python port to use negotiation and expose exact checkpoint reads.


The Python adapter negotiates authenticated schema and intersects advertised features with its implemented atomic transition and checkpoint API. Live TLS fixtures verify CAS, replay, checkpoint mapping and owner scope.


The authenticated lease route requires leases:write and takes worker identity from the verified subject. Lock exact scoped task row before reading clock_timestamp(). Renewal requires latest active worker/fence; terminal or expired cases fail closed. Real PostgreSQL checks cover races and post-lock timing. Keep distributed capability false until protected writes enforce fencing.


POST execution outcome consumes a pre-dispatched owner/tenant TOOL invocation, atomically stores terminal failed/unknown plus immutable exact replay receipt; success requires separately verified scoped evidence. Migration 020000 execution_receipt is additive and frozen. Use fresh PostgreSQL for concurrent settle and replay coverage.
