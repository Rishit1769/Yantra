## Goal
Implement the keyed resource lifecycle primitive from approved dream_build.md §2.4 and §2.6 (lines 861–952) for optional components that already have trusted factories.
## Decisions already made
Use a typed async pool with immutable keys containing account reference, trust domain, transport and config version. Bound entries, initialization and close durations. Same key concurrent acquisitions share one initialization; one caller cancellation does not cancel shared work. A factory acquires initialization capacity through a trusted injected async context manager before creation and releases it when creation settles. No lock is held over factory/close awaits. Initialization failures propagate to waiters, release capacity, and allow bounded retry on later acquisition after configured cooldown/no indefinite loops. Lease release is idempotent, with refcounts and idle-only generation-checked eviction. Shutdown closes to admission, cancels pending initialization, waits a finite time for leases, closes resources only without active users and reports unresolved entries. No optional imports and no platform/browser/provider revision.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Existing provider transport lifecycle in src/yantra/providers/http.py; new primitive src/yantra/runtime/resources.py. Scope is generic lifecycle, not adapter or scheduler replacement. Relevant tests in tests/unit.
## Scope
Only src/yantra/runtime/resources.py, tests/unit/test_v1_lazy_resources.py and docs/architecture/lazy-resource-lifecycle.md. Do not touch admission.py or other in-progress files, dream_build.md, other repositories, credentials, Git commits, push or deployment. Host execution, no isolation claims.
## Red first
Test same-key single flight, different keys isolated, cancelled waiter leaves other lease safe, failed init retry/cooldown and reserved-capacity release, idle removal chooses zero-reference entry only, shutdown denies acquisition and reports an active lease or cancellation-resistant initializer. Use event barriers and controlled clocks.
## Checks
uv run pytest tests/unit/test_v1_lazy_resources.py; Ruff check and format, Pyright explicit uv interpreter on changed source.
## Parity
Pure Python deterministic async tests. No live provider calls.
## Reply
At most eight lines with files, red/green checks and remaining integration work.
