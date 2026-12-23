## Goal
Complete the existing P02 resource pool draft after its worker stopped. Correct inherited resource leaks and unenforced time bounds. Keep the public API in the initial brief.
## Decisions already made
Reject non-finite initialization, close, retry, idle and shutdown times. Apply initialization deadline to gate acquisition plus factory. Independent timeout of waiters must settle with a typed timeout even if a trusted initializer swallows cancellation. Cancel timed-out initializer, reserve that entry until it actually settles, and close any late result exactly once before allowing reuse. Do not multiply cancellation-resistant operations per key. Close should return a failure by the advertised deadline even if closer swallows cancellation, retaining safe task references while cleanup continues. Ensure refcount decrement and shutdown cleanup are cancellation-safe; concurrent shutdown callers must share one operation/report. Do not expose account or key payload values in error strings.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/resources.py around acquire, _initialize, _close_bounded, shutdown. Existing focused tests passed seven on the partial draft.
## Scope
Only resources.py, tests/unit/test_v1_lazy_resources.py, docs/architecture/lazy-resource-lifecycle.md. Preserve the approved spec and sibling host-capacity work. Do not commit, push, deploy, expose credentials or modify unrelated repositories. Host execution, no isolation claims.
## Red first
Test finite setting rejection and initialization capacity wait timing out. Add cancellation-resistant factory and closer fixtures with events and test-controlled release, verifying bounded reporting and exactly-once late cleanup. Test concurrent shutdown and release cancellation.
## Checks
Run focused pytest with a bounded subprocess timeout; Ruff check/format and explicit uv interpreter for Pyright. Do not wait indefinitely on regressions.
## Parity
Pure offline asyncio. Callbacks must avoid blocking the event loop; report unresolved operations whose cancellation cannot be enforced.
## Reply
At most eight lines with files, red/green counts and any unresolved behavior.
