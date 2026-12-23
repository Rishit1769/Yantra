FORCE-Task: T-F08-critical-writer-queue
FORCE-Domain: sqlite-persistence

# Goal
Reserve bounded SQLite writer capacity for internal settlement and fairly service both lanes. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
See approved dream_build.md 2310–2326 and 2580–2602. 7651d92 and fa0f550 provide one writer thread, writer admission semaphore and atomic transitions. Add prototype 32 reserved critical settlement slots alongside 128 ordinary, implement finite fair scheduling across backlogs and preserve FIFO within each queue. Ordinary paths must not be able to designate themselves critical through public arguments. Keep one connection and dedicated thread, FULL synchronous, current cancellation/backpressure ownership and shutdown drain. Restrict the critical path to a trusted internal SQLite settlement seam for later integration. Queue priority does not prove disk capacity. Disk reserve integration, WAL pressure, migration backup gate and effects remain separate.

## Scope and checks
Only src/yantra/storage/sqlite.py, tests/unit/test_v1_sqlite_critical_queue.py, limited test fixture changes in tests/unit/test_v1_sqlite_storage.py if required, and docs/architecture/sqlite-storage.md. Test ordinary queue saturation cannot consume critical slots, fair progress and in-lane order under saturation, cancellation releases correct slot, and close drains both lanes or returns typed failures. Avoid fragile wall-clock assumptions and use deterministic fixtures. Run Ruff check/format, strict Pyright and SQLite/transition tests. Report exact results and concise LANE NOTES.
