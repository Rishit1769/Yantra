FORCE-Task: T-F04-indexed-context-history
FORCE-Domain: context-compiler

# Goal
Finish the current recovered history window patch in /Users/rishitsingh/Coding /Yantra. Check current Git and the scoped files before edits. Approved dream_build.md lines 1678–1753, particularly indexed, bounded history and indivisible protocol pairs.

# Correction
Existing scoped files are the previous partial worker output. Independent focused pytest reports 18 passed, one failure. The SQL projection test uses a 64-byte budget even though small.to_json() is larger. Use its actual encoded byte length as the bound so the control fits and 4096-byte payload doesn't cross into Python. Preserve fail-closed behavior for corrupt payload and arbitrary cursors. Check and test the case where a previously completed prefix is followed by a standalone oversized entry: a bounded prefix should page successfully, and the next fetch should fail on the oversized entry. Do not introduce a way to cut an open tool group. If the role of an oversized row cannot be determined safely while a group is open, retain fail-closed behavior. Match documentation to actual semantics.

# Scope and checks
Only src/yantra/storage/sqlite_history.py, tests/unit/test_v1_sqlite_history_window.py, and docs/architecture/context-compiler.md. No commits, edits to approved spec, or runtime integration. Run targeted pytest, Ruff lint and format checks on scoped Python, and report exact outcomes with LANE NOTES. Other lanes own different paths.
