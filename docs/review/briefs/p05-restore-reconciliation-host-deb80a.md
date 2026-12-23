FORCE-Task: T-F09-restore-reconciliation-host
FORCE-Domain: sqlite-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra, plan and implement the narrow host reconciliation entry point after b8ae83d. Before editing check current Git and exact scoped diffs. Approved lines 2604–2612, 2644–2653, 2773–2777.

# Decisions already made
The committed merge verifies an exact host attestation and marks old claims while never releasing. Host reconciliation needs authoritative current retained records bound to marker and complete restore scope, including post-backup-only effects and revocation/deletion evidence. Missing, stale, incomplete, contradictory or unresolved evidence must preserve quarantine and bar replay. Reuse established evidence and storage contracts. Do not introduce a generic unblock/force boolean or invent a new trust architecture. If no existing trustworthy source or complete enforcement path exists, implement only a safe concrete seam or report the exact blocker without fabricating evidence or releasing quarantine.

# Code map
Read sqlite_restore_retained_evidence.py, sqlite_restore_quarantine.py, sqlite_backup.py, normal SQLite open, effect recovery evidence. A concurrent PostgreSQL worker owns infra/persistence-service.

# Scope
Only src/yantra/storage/sqlite_restore*.py, sqlite_backup.py, scoped new restore tests or existing restore tests, and docs/architecture/sqlite-backup.md. Explain required out-of-scope backend integration rather than modifying it. No stage, commit, push, deploy, or credential exposure. Preserve approved bytes.

# Red first
Cover an incomplete authoritative inventory, a post-backup-only potentially completed effect, stale claims, and missing/foreign revocations. No effects can replay or writable open occur on any uncertain input.

# Checks
Focused SQLite restore, backup and effect evidence tests, Ruff and Pyright. Report counts.

# Parity
Local host only. Keep protected artifact contracts and prior emitted evidence intact.

# Reply
Report behavioral gaps and concise LANE NOTES.
