Domain: persistence-transactions
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
dream_build.md:2634–2776 · Durable effect recovery, safe checkpoint/resume, reconciliation and bounded retries
Initial scope: src/yantra/storage/transitions.py, tests/unit/test_v1_storage_transition_contract.py, docs/architecture/persistence-transition-contract.md
Use the approved task's acceptance checks and verify current state before implementation.

Persistence transition request pins principal scope, run version, existing state, next event and optional safe checkpoint. Store compares both request digest and idempotency key and returns the original committed result. Contract tests do not verify adapter CAS and rollback.


InMemoryStorage and bound views share the atomic transition port on one asyncio lock. Owner scope, CAS, next event, checkpoint uniqueness and replay digest checks occur before mutation. Capabilities explicitly deny durability, effect journal and distributed leases.
