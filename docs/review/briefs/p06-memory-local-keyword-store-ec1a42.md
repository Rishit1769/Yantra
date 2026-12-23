FORCE-Task: T-F10-memory-local-keyword-store
FORCE-Domain: retained-memory

# Goal
At /Users/rishitsingh/Coding /Yantra inspect current Git and protected memory contracts. Implement the explicitly ephemeral bounded in-memory keyword candidate/hydration adapter from approved lines 2285–2292 and 2838–2860.

# Decisions already made
Owner/tenant bound trusted writes must pass explicit consent/provenance/retention against current host policy. Bounded total records and bytes before allocation, tokenize only authorized content, deterministic lexical matching/ranking, no vector/external calls. Reads isolate scope and expiry. Revoke/delete atomically so the same record immediately vanishes from both search and hydration, with no ways to return stale or same-id replaced content through earlier candidates. Wire existing retrieval and host authority ports without inventing a default durable backend. Durable SQLite/PG adapters follow.

# Scope
Only existing src/yantra/memory/ files, tests/unit/test_v1_memory_local_store.py, memory-engine docs. No runtime/gateway or other lanes; no staging, commit, push, deploy, networking or credentials. Preserve spec.

# Red first
Owner cross-scope denial, query actually matches lexical text, bounds/deletion/immediate stale hydration refusal, no silent retention.

# Checks
Focused memory tests plus Ruff/Pyright.

# Parity
Ephemeral explicit use only. No provider or storage outside process.

# Reply
Exact behavior/tests, remaining limits and LANE NOTES.
