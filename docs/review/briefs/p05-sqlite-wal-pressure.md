FORCE-Task: T-F08-sqlite-wal-pressure
FORCE-Domain: sqlite-persistence

# Goal
Add controlled SQLite WAL checkpointing and pressure admission on the actual writer. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and related source first. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2310–2326 and 2580–2599 specify 1000 pages or 16 MiB candidate passive checkpoint, 64 MiB soft threshold, protected live readers and continuing critical settlement. f64370a has separate ordinary and critical commands on one writer; 14f0cd4 gates migration with a pre-upgrade backup. Set and verify autocheckpoint on the actual writer connection; current setup-only connection roundtrip does not prove that. Use bounded passive checkpointing on the writer at the size threshold, report typed pressure, reject ordinary writes when WAL remains pinned over the soft threshold while preserving critical settlement. Never truncate frames needed by a reader. Treat physical preallocated WAL length and outstanding logical frames coherently so a previously checkpointed but reusable WAL does not permanently block progress. Use the current reader transaction ownership and diagnostics where practical. No DiskReserve wiring in this task. No public per-command critical flag.

## Scope and checks
Only sqlite.py and narrowly scoped new module if necessary, tests/unit/test_v1_sqlite_wal_pressure.py, SQLite test fixtures if required, docs/architecture/sqlite-storage.md. Tests can inject thresholds and use real pinned readers, with bounded waits. Exercise persistence under pressure, no unsafe truncation, ordinary failure and recovery, critical admission, actual writer settings and rollback journal behavior. Run focused SQLite suites, Ruff, strict Pyright. Report exact results and concise LANE NOTES.
