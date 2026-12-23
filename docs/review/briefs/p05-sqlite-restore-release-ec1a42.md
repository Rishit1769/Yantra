FORCE-Task: T-F09-restore-authority-release
FORCE-Domain: sqlite-persistence

# Goal
At /Users/rishitsingh/Coding /Yantra inspect current Git and exact scoped files first. Implement an explicitly host-authorized release for a fully reconciled SQLite restore under dream_build.md 2607–2612 and 2774–2777. Current verified seams ab9edaf, dc85913, 22ce19f.

# Decisions already made
No boolean switch and no runtime/model access. Require a separate trusted local release authority affirming exact whole snapshot marker, complete retained inventory and current evidence, including exact artifact deletion attestation. Revalidate actual durable dispositions, invalidations, artifacts and outstanding state under the same protected SQLite writer transaction that retires quarantine. Refuse any missing/ambiguous effect or generic revocation whose consumer cannot prove enforcement. On failure leave existing marker readable; never release based on an earlier report or a path alone. Old claims remain permanently fenced. For scopes lacking protected retained inventory or revocation evidence, preserve quarantine. Do not fabricate host data or reach external services.

# Code map
sqlite_restore_retained_evidence.py, sqlite_restore_quarantine.py, existing host reconciliation tests, SQLite backup docs. Prefer adding no new independent trust mechanism, use the existing host proof composition patterns.

# Scope
Only src/yantra/storage/sqlite_restore*.py and new focused tests or existing host-reconciliation tests, docs/architecture/sqlite-backup.md. Unrelated runtime worker is active. No staging, commits, pushing, deployment, credentials, filesystem destruction or approved spec edits.

# Red first
Absent/mismatched authority, stale proof, unknown effect, unenforced revocation, exact rollback and restart denial. Positive exact host evidence permits normal reopen only after durable release, and redeemed or older restored claims never replay.

# Checks
Focused restore, recovery evidence, backup, effect and artifact regression tests plus Ruff and Pyright.

# Parity
If an evidence contract cannot safely support a true release, report the concrete blocker and keep marker untouched.

# Reply
Exact outcomes, checks and LANE NOTES.
