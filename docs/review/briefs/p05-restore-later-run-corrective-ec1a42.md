FORCE-Task: T-F09-restore-later-run-coverage
FORCE-Domain: sqlite-persistence

# Goal
In /Users/rishitsingh/Coding /Yantra review existing draft first and fix two exact later-only run gaps. Approved dream_build.md 2607–2612 and 2730–2733.

# Decisions already made
A newer attested bundle can omit a previously persisted later-only run because snapshot inventory does not see the retained ledger; its outstanding report can become falsely empty. Refuse withdrawal by checking exact durable retained scopes under the writer transaction before any mutations. Also allow multiple distinct attempt sequences for the same effect within a later-only run, while refusing same effect in a different run, duplicate exact attempt, and claim reuse. Keep exact monotonicity and quarantine, no released store.

# Scope
Existing later-run draft, its tests and SQLite backup doc only. No staging, commits, push, deploy or credentials. Preserve spec and other lanes.

# Red first
Merge an outstanding later-only run, then present an otherwise valid attested bundle omitting it and prove atomic refusal. Same-effect distinct attempts work within one run, while duplicates across runs still fail.

# Checks
Focused restore/backup/effect tests and Ruff/Pyright.

# Parity
Use admitted exact host attestation and current writer boundary.

# Reply
Actual test results and LANE NOTES.
