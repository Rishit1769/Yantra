FORCE-Task: T-F10-sqlite-memory-hydration
FORCE-Domain: retained-memory

# Goal
Correct the remaining final authority and storage TOCTOU gaps in the SQLite hydration draft. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and exact draft files. Approved §§14.2–14.5, lines 2815–2877.

# Decisions already made
Keep pre-read exact metadata/purpose authority and byte/digest verification. Post-read currently uses the original authority sample and checks DB evidence only before the second authorization; a policy version change or tombstone landing during the final callback can still emit the old snippet. Re-sample live trusted policy/authority after reading before checking the exact payload, and perform a final DB-only scoped exact metadata/epoch/tombstone/content digest and fresh expiry check after the last callback before returning. Ensure the recheck observes committed revocation, not a stale reader snapshot, and avoid a second raw content read if possible. Preserve input bounds and all previous rejection semantics.

# Code map
src/yantra/storage/sqlite_memory.py _hydrate/_recheck and reader operations, tests/unit/test_v1_sqlite_memory_hydration.py.

# Scope
Existing five draft paths only. No new public APIs, migrations, other storage changes, credentials, staging, commit, push or deployment.

# Red first
Test original authority flips to a new sample with changed policy during read and a concurrent deletion lands inside the last approval callback. Neither can release content. Keep exact concurrent foreign/tombstone/digest tests and prove normal content returns.

# Checks
Run focused SQLite memory suites, Ruff lint/format and Pyright with exact counts.

# Parity
No release from restored or default service state. Keep private hydrated result typed.

# Reply
Changed paths, actual checks and concise LANE NOTES. Do not stage.
