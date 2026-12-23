FORCE-Task: T-F09-restore-effect-quarantine
FORCE-Domain: sqlite-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra continue 9ea9185 durable SQLite quarantine. Before editing, check current Git status and exact scoped diffs. Approved anchors dream_build.md 2598–2611, 2644–2653 and 2754–2777. Preserve approved bytes and Status.

# Decisions already made
Retain existing fail-closed ordinary open for quarantined restored DBs. Implement the host-only retained-evidence merge and pre-restore claim invalidation seam under one exact writer transaction bound to marker provenance, current scope and trusted authoritative evidence. Missing, incomplete, contradictory, expired or foreign evidence must leave the restored store quarantined and unable to replay writes. Merge only monotone current revocation/deletion tombstones and applicable post-backup evidence, invalidate old claims and classify every unresolved outcome conservatively. If classification cannot complete, preserve quarantine. Do not introduce unblock boolean or a caller-owned trusted assertion. Do not introduce network activity, forced replay or a new policy model.

# Code map
Read sqlite_restore_quarantine.py, sqlite_backup.py, effect_sql.py and sqlite_effects.py. Use current protected restore and canonical exact effect evidence representations. Respect other in-flight changes.

# Scope
Only src/yantra/storage/sqlite_restore_quarantine.py, sqlite_backup.py and new focused supporting module if necessary, tests/unit/test_v1_sqlite_restore_quarantine.py or new focused tests/unit/test_v1_sqlite_restore_retained_evidence.py, docs/architecture/sqlite-restore-quarantine.md. Ask in output if a shared resource outside scope is necessary. Never stage, commit, push or deploy. Do not expose credentials or touch unrelated repos.

# Red first
Demonstrate refusal and persisted quarantine on incomplete retained evidence and any unclassifiable possible dispatch; exact provenance, rollback, stale claims denied after restart, monotone retained scoped evidence and idempotence, missing evidence cannot replay, no disposition of unreconciled effects to confirmed.

# Checks
Run focused quarantine and backup, effect writer and SQLite storage regressions, Ruff format/lint and Pyright. Use local standalone fixtures only.

# Parity
Macro completion remains contingent on exact approved memory and artifact restore rules. Keep future host authority explicit and sanitized.

# Reply
Report actual behavior, checks, skipped obligations, and LANE NOTES candidates.
