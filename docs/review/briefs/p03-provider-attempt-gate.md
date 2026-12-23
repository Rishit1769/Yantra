## Goal
Implement bounded global/per-account attempt admission and a separate circuit per provider endpoint/account, per approved dream_build.md §5.6 (1563–1587).
## Decisions already made
Use a typed trusted key of provider, endpoint policy and opaque credential/account identity. No raw credentials. One asyncio lock/condition guards global capacity, per-key capacity, bounded pending count and per-key breaker. Reserve all applicable counters atomically. Use default candidate five transient failures in 60 seconds, 30 second open cooldown, one half-open probe, and explicit finite configuration. Auth/config failures do not trip unrelated accounts; cancellation and abandonment release the permit without inventing provider result. Expired waits leave no reservation. Bound known keys and failure history. Count attempts separately from usage/billing and expose safe state snapshots. This unit does not modify gateway dispatch; later integration supplies normalized errors and lease settlement.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Source §5.6; existing ProviderError subclasses in src/yantra/core/errors.py, runtime admission conventions in runtime/admission.py, existing retries in providers/retries.py.
## Scope
Only src/yantra/providers/attempt_gate.py, tests/unit/test_v1_provider_attempt_gate.py and docs/architecture/provider-attempt-admission.md. Preserve approved spec and sibling files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test independent accounts, global/per-key concurrency, queue pressure, stale cancellation, transient threshold, cooldown and exactly one half-open probe. Test auth failures do not open the circuit and a successful probe closes it. Inject deterministic monotonic time.
## Checks
Bounded focused pytest, Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Pure offline asyncio and fake clock. No live operations.
## Reply
At most eight lines with files, red/green checks and known gaps.
