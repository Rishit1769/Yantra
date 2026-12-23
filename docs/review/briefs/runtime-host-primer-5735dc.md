Domain: runtime-host
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
Initial scope: src/yantra/runtime/host.py, tests/unit/test_v1_local_host.py, docs/architecture/local-host-persistence.md
Use the approved task's acceptance checks and verify current state before implementation.

Public LocalHost.open uses an explicit host path and trusted Principal with SQLite default and explicit memory. It binds the existing Storage and PersistenceTransitionPort, negotiates capabilities and owns cleanup through close. tests/unit/test_v1_local_host.py covers reopen and cancellation. Engine state/event persistence and consequential execution remain to be wired.


AgentExecutionEngine.run(host=...) uses a principal-bound transition journal, state/event CAS and a single absolute run deadline. Terminal persistence has a bounded allowance. Cancel an expired adapter wait without retrying from unknown state. Only normalized runtime codes enter durable events. Test tests/unit/test_v1_local_run_transitions.py. Full message/history storage, checkpoints/recovery and verified durable effects remain separate.


Recovery contract in runtime/recovery.py validates the persisted digest, current owner/epoch, complete scoped attempt evidence, needed retained refs and positive allocation, then proposes a new linked run with no execution. No implicit reuse of original approval or run. Test tests/unit/test_v1_safe_recovery.py. A trusted loader and actual backend reconciliation must feed this before dispatch.


Explicit LocalHostEffectConfig pairs authority and a measured reserve. Use live effects.capability for admission; keep the owner-bound journal for protected settlement after capability withdrawal.


SafeCheckpointBoundary binds existing transition and retained metadata to exact principal/run/session/version/cursor and protected state ref. Reject open streams, in-flight external attempts or uncommitted evidence. Exact reload checks the committed digest and metadata scope. Do not infer new execution authority from a loaded checkpoint.


Optional checkpoint boundary requires bound host storage, complete usage and durable metadata; reload verifies the scoped artifact bytes before decoding.
