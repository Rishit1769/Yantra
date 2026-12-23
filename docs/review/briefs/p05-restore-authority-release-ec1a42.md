FORCE-Task: T-F09-restore-later-run-coverage
FORCE-Domain: sqlite-persistence

# Goal
At /Users/rishitsingh/Coding /Yantra, check Git first and extend ab9edaf with the missing SQLite retained-record coverage for runs that exist only after the backup. Approved dream_build.md 2607–2612 and 2774–2777.

# Decisions already made
Do not release quarantine in this unit. Discover whether existing trusted retained records can represent later-only scoped runs without fabricating snapshot rows. Reuse exact host attestation, inventory, effect evidence and atomic reconciliation. Invalidate every known later-only claim and conservatively report outstanding outcomes. Refuse malformed, foreign, duplicate, stale or conflicting evidence without partial writes. No caller-owned authority or blind replay. If the seam cannot safely prove scope, report the precise gap. Retained-source composition, artifact revocations and release stay tracked.

# Code map
sqlite_restore_retained_evidence.py, sqlite_restore_quarantine.py, existing host reconciliation tests and SQLite backup docs.

# Scope
Only src/yantra/storage/sqlite_restore_retained_evidence.py, tests/unit/test_v1_sqlite_restore_host_reconciliation.py and docs/architecture/sqlite-backup.md. Runtime recovery worker is independent. No staging, commits, pushes, deployments or credentials. Preserve approved spec.

# Red first
An attested later-only run with an ambiguous attempt remains outstanding and its exact claim is fenced. A mismatched owner/tenant, repeated effect or claim, and missing authority must be refused. No snapshot run fabrication or ordinary open.

# Checks
Run focused restore and backup tests, Ruff lint/format and Pyright.

# Parity
Use existing durable protected file and writer boundary.

# Reply
Report tests, exact remaining gaps and LANE NOTES.
