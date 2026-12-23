FORCE-Task: T-F08-local-storage-lifecycle
FORCE-Domain: runtime-host

# Goal
Compose the local persistence lifecycle as part of the runtime host, using SQLite by default and explicit ephemeral memory. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant source before editing. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 850–871, 2233–2309 and section 12.2 anchor this unit. fa0f550 offers SQLiteStorage.open and principal-bound transition capabilities; in-memory implements the same transition port with durable false. The current low-level AgentExecutionEngine stays compatible. Build a small async host composition boundary with trusted principal and explicit host data path, deterministic acquisition and close, and capability negotiation. SQLite initialization failure propagates as typed failure, never an implicit memory downgrade. Avoid introducing a process-global host, implicit HOME writes, provider initialization or new dependencies. Document public usage and limitations. Event sourcing inside the run loop, durable effect execution, remote backend and CLI changes are follow-up work.

## Code map and scope
Allowed files src/yantra/runtime/host.py, src/yantra/runtime/__init__.py, tests/unit/test_v1_local_host.py, docs/architecture/local-host-persistence.md. Avoid edits to engine.py, storage/sqlite.py and unrelated files. Use existing transition, identity and storage classes. Close acquired storage if startup fails after acquisition; cancellation must preserve ownership. Consumption should not have to import an internal adapter directly.

## Red first and checks
Tests for default SQLite across close/reopen, explicit memory semantics, incompatible capability or broken path fail closed, and idempotent close. Run focused pytest, Ruff check+format and strict Pyright. Report exact commands, results, and LANE NOTES.
