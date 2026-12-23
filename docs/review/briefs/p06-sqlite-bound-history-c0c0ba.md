FORCE-Task: T-F04-sqlite-bound-history
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra make the committed bounded SQLite history reader usable from normal SQLiteStorage and BoundSQLiteStorage instances under the existing bound principal. Approved lines 1678–1753 (especially 1713–1726). Check HEAD and scoped files first; b8f4c74 is verified.

# Implementation
Reuse _PrincipalBoundSQLiteOperations and the existing _engine.submit_read pattern with read_session_history_window. Avoid runtime/storage import loops and unnecessary new abstractions. The host supplies session ID and optional limits or cursor; the principal comes from the existing bound instance. Keep existing list_messages behavior and storage protocol compatible. Retain reader-pool, shutdown and restore quarantine behavior. Update the scoped architecture doc to reflect the host entry point. Runtime composition is a later step and should not be changed here.

# Scope and tests
Only src/yantra/storage/sqlite.py, tests/unit/test_v1_sqlite_history_window.py and docs/architecture/context-compiler.md. Existing tests should exercise the public bound reader wherever possible; keep low-level projection/laziness tests. Test same-scope pagination, foreign same-owner/other-tenant denial through bound views, and closed reader behavior. Run focused history and SQLite tests, Ruff and Pyright. Do not stage, commit or edit the approved spec. Include LANE NOTES.
