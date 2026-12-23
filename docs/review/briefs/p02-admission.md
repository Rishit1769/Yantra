## Goal
Implement the first P02 resource admission unit from approved dream_build.md §4.5–4.7 (1253–1435). Build the reusable scheduler used by later engine wiring.
## Decisions already made
Use an immutable validated capacity/demand vector with named nonnegative integer dimensions for execution, memory, CPU, disk, provider and worker reservations. Acquire all dimensions atomically under one asyncio lock; no network, persistence or user callback under it. Use UUID task and root identifiers plus host UUID owner and monotonic deadline. Reject impossible demand and duplicate queued/held task IDs, bound queue globally and per root, and provide typed admission errors using existing error conventions. Preserve FIFO within eligible root candidates and rotate feasible owner/root candidates so a blocked root cannot stall other roots. Include a generation-bound lease with idempotent release, context manager support, cancellation-safe queue removal and release when cancellation races a grant. Cancellation/expiry must wake eligible waiters and leave no reservation. Support capacity updates without retroactively reclaiming leases. Keep state transitions, platform sampling, retained memory and distinct service lease wiring for the later planned tasks.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Existing run flow under src/yantra/runtime/engine.py, contracts in src/yantra/runtime/models.py, errors in src/yantra/core/errors.py. New scheduler src/yantra/runtime/admission.py with focused tests.
## Scope
Edit only src/yantra/runtime/admission.py, tests/unit/test_v1_admission.py and docs/architecture/resource-admission.md. Preserve approved specification and unrelated files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Exercise nested parent release and child then parent re-admission at capacity one, multi-resource atomicity, bounded queue, cancellation racing grant, expired deadline and stale/double release. Include another owner proceeding while a queued vector cannot fit. Avoid timing-dependent sleeps in tests.
## Checks
uv run pytest tests/unit/test_v1_admission.py and focused Ruff lint/format. Use Pyright with the explicit interpreter from uv run python.
## Parity
Pure Python. Keep sampling injectable by the later host adapter; no platform dependencies or live services.
## Reply
At most eight lines reporting files, red/green checks and remaining integration work.
