FORCE-Task: T-F20-coordinator
FORCE-Domain: distributed

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement the YANTRA v1 F20 distributed task coordination core as a new package `src/yantra/distributed/`. Spec: dream_build.md 26.2, 26.4.1 and the first paragraph of 26.5 (lines 4291-4400); read them first. Do not edit dream_build.md.

# Decisions
- `LeaseStore` Protocol (async) plus `InMemoryLeaseStore` for tests and single-host use. A PostgreSQL-backed store comes later in another task, so keep the protocol CAS-oriented. Every mutation is conditional on (task_id, fence, lease_id) and returns a typed result instead of raising for stale fences.
- `WorkerIdentity` and enrollment: enrollment requires an owner-approved identity, a verified capability manifest, resource limits and a scoped, rotating credential *reference* (never a raw secret). Revocation and rotation invalidate the old credential.
- `TaskEnvelope` is frozen and extra-forbid. It contains owner, run/task id, definition snapshot digest, allowed tools, resource reservation, deadline, policy epoch, artifact refs (scoped, with expiry and sha256 hash) and a monotonically increasing fence. It carries no credentials.
- `Coordinator` assigns only compatible tasks (capability and resources). A claim persists with an expiry and the next fence (strictly increasing per task, including after reassignment).
  - heartbeat renews within the deadline.
  - `authorize_effect` and `settle` validate the live lease and current fence, so a stale worker cannot dispatch or commit (typed StaleFenceError/result).
  - Lease loss stops new effects.
  - An effect recorded as in-flight when the lease is lost becomes OUTCOME_UNKNOWN and requires reconciliation before reassignment. It is never blindly replayed.
  - Settle uses CAS and releases the unused allocation.
  - Cancellation propagates to the worker.
  - Bounded queues apply backpressure with a typed saturation error.
- Reuse existing types where they fit (e.g. src/yantra/runtime/admission.py ResourceVector, and outcome-unknown concepts in src/yantra/runtime/durable_effects.py) without modifying them.
- Use an injectable clock. No new dependencies.

# Scope
src/yantra/distributed/**, tests/unit/test_v1_distributed*.py, docs/features/distributed-workers.md (honest status: in-memory store implemented; PostgreSQL store planned).

# Red first
- A stale worker's settle/authorize is rejected after reassignment.
- A split lease (two claims) gives exactly one winner.
- A network partition (missed heartbeats) expires the lease.
- A duplicate claim is rejected.
- An in-flight effect on lease loss becomes unknown and blocks reassignment until reconciled.
- Fences strictly increase.
- The envelope has no credential fields.
- Incompatible workers are not assigned.
- Revoked workers cannot claim.
- Cleanup releases allocations.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k distributed && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
