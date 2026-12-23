## Goal
Add an atomic lease partition operation to the existing P02 scheduler so an admitted run can keep retained memory accounted while releasing its execution slot. Follow approved dream_build.md §4.5–4.7 (1253–1435).
## Decisions already made
Use a scheduler split operation on a live matching lease and an explicit nonzero retained-memory vector that is a strict subset of the original demand. Under the existing lock, validate exact scheduler lease identity/generation, check any replacement task identity, then atomically retire the original and publish two fresh generation-bound leases whose vectors add up to its demand. Keep original task identity for the active portion, use a new distinct caller-provided task ID for the retained portion, and preserve owner/root and acquisition time semantics. Existing releases remain safe and idempotent. No I/O or callbacks under the lock; do not grant intermediate capacity. Reuse existing vector arithmetic and errors. This task provides the scheduler primitive; engine integration is separate.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/admission.py and tests/unit/test_v1_admission.py. Existing docs/architecture/resource-admission.md. Do not edit engine files in the state worker scope.
## Scope
Only admission.py, test_v1_admission.py and resource-admission.md. Preserve approved spec. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test that waiting work cannot see transient freed memory during a split. After releasing the active segment, another task may execute while full memory demand is still blocked. Release the second segment then verify wake and no leaks. Reject stale, zero, equal and oversized requests with no ledger mutation.
## Checks
Bounded focused pytest for admission; Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Deterministic offline asyncio, no platform probes.
## Reply
At most eight lines with files, red/green checks and limitations.
