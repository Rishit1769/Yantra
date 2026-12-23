FORCE-Task: T-F10-sqlite-memory-query-work-bound
FORCE-Domain: retained-memory

# Goal
In /Users/rishitsingh/Coding /Yantra constrain SQLite F10 keyword lookup work before sorting or joining. Approved 14.3, lines 2838–2844 and migration rules 2559–2569. Check Git and relevant files first. Restore release verified at 7251074; use the existing memory query and frozen v5 migration. No other lane touches storage.

# Design
The current token-prefix index lacks memory_id and multi-term ORDER BY can scan all matching rows before LIMIT. Add only an additive change on the established SQLite migration path, with a covering index on (owner_id, tenant_id, token, memory_id). Preserve v1–v5 statements/checksums and normal pre-upgrade backup behavior. For each of the already bounded unique search terms, seek the exact scoped token and obtain at most the existing global sample limit in indexed memory_id order. Merge bounded term prefixes into the same prior global (memory_id, token) prefix before ranking, retention filtering and metadata join. Prove equivalence and preserve cap, deterministic scores and API in edge cases. A per-term subset of size at most the global bound is sufficient to recover the exact global prefix. Never select content. Keep work proportional to bounded query terms/sample plus indexed seeks and specify supported fallback/refusal only where existing schema rules warrant it.

# Scope and checks
Only src/yantra/storage/{sqlite,sqlite_memory,sqlite_memory_schema}.py, directly affected SQLite schema/query/upgrade tests and docs, including separate index docs if needed. Do not alter restore authority or runtime files. Check actual EXPLAIN uses covering term seeks and no temp sort within each term; add large prefix deterministic scan-work evidence (SQLite progress handler on disposable fixture is acceptable) and preserve fresh/upgrade/v5 backup coverage. Report focused tests, Ruff, Pyright and LANE NOTES. No staging, commits, real DB or approved spec edits.
