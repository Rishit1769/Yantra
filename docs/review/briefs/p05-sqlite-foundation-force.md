FORCE-Task: T-F08-sqlite-foundation
FORCE-Domain: sqlite-persistence

## Goal
Implement the SQLite async persistence foundation for F08 in /Users/rishitsingh/Coding /Yantra. Read approved dream_build.md §12.1–12.2, §12.7–12.8 and docs/specifications/persistence-contract.md.
## Decisions already made
Reuse the active host Principal, typed Storage/SessionRecord, Message and ExecutionEvent contracts, and shared canonical event readers. Implement in stdlib sqlite3 with one bounded writer owning its connection and short bounded read access. Preserve current in-memory API and all public domain formats. Only host passes a file location and principal. Run/event transitions, effect journal, detailed recovery, disk reserve and activation as runtime default follow separate units.
## Code map
src/yantra/storage/base.py, memory.py, tests/unit/test_storage.py, src/yantra/core/identity.py, core/serialization.py, core/events.py. Existing backend tests define privacy equivalence between missing and foreign. Use source doc and tests for expected sequences and exceptions.
## Scope
Only src/yantra/storage/sqlite.py, tests/unit/test_v1_sqlite_storage.py and docs/architecture/sqlite-storage.md. Implement dedicated SQLite writer construction/close, bounded owner-scoped sessions/messages/events operations with typed outcomes, WAL/fallback validation, foreign keys, FULL synchronization, busy timeout, initial migration ledger checksum and compatible reopen, no blocking on event loop, and short owner-scoped ordered reads. Fail closed if required SQLite guarantees are not available. Avoid SQLite private APIs, raw credential data and new dependencies. No extensions, migrations of unrelated workspaces, release changes, Git staging, commit, push or deploy. Preserve approved spec.
## Red first
Test committed data survives closing/reopening, mismatched ownership remains indistinguishable from missing, immutable message/event order and exact sequence under concurrency, checksum mismatch and missing initialization, bounded writer behavior, truthful cancellation and transaction rollback, and WAL/foreign-key/synchronous evidence on temp-local storage.
## Checks
Use temp paths, unittest-compatible pytest, uv run Ruff lint/format and source Pyright with active uv interpreter. Reuse shared storage tests.
## Parity
Run with stdlib SQLite on this host and report actual SQLite/Python versions. Cross-platform claims require actual host tests. No real user database or credentials.
## Reply
List files, exact checks, verified durability behavior and remaining work. Include no private data.
