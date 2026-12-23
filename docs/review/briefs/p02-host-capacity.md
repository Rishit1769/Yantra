## Goal
Provide the host capacity and pressure-feedback adapter for P02 admission, as scoped in approved dream_build.md lines 1253–1435.
## Decisions already made
Use injectable monotonic clock and sampler, bounded cache validity, explicit unknown measurements, disk free and CPU availability in stdlib, and a conservative portable fallback (one lightweight task, no memory-heavy work on unknown RAM). Implement a safe local macOS RAM probe using fixed OS command arguments (no shell, deadline and fixed small output) or documented standard-library/OS primitive. Blocking OS sampling runs outside the event loop with at most one active sample per controller. Expose injectable platform data for Windows/Linux until independently verified, with unknown rather than invented values. Provide controller logic for the spec's RAM headroom/emergency reserve and pressure thresholds as prospective configurable defaults; hold recovery hysteresis, clamp to configured physical ceiling and never reclaim active leases. Refresh on explicit admission/completion or a host-driven bounded busy tick; no eager infinite polling. Reuse AdmissionScheduler.set_capacity and expire_deadlines. No execution engine edits. Attach tests using injected data and controlled time with explicit unknown and hard-pressure cases.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Approved spec §4.5 and §4.7, src/yantra/runtime/admission.py, docs/architecture/resource-admission.md. Add runtime/host_capacity.py and focused test/doc.
## Scope
Only src/yantra/runtime/host_capacity.py, tests/unit/test_v1_host_capacity.py and docs/architecture/host-capacity.md. Do not edit admission or resource pool files. Preserve approved spec. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Write tests for unknown fallback, measured bounded vector and headroom, stale samples rejecting heavy capacity, high pressure with hysteresis and capacity shrink leaving an existing lease untouched.
## Checks
Run focused pytest with bounded runtime, Ruff check and format, and Pyright explicit uv interpreter. No live providers.
## Parity
Confirm actual macOS read-only probe where possible. State exactly which measurements are mocked and which other OS paths remain unsupported.
## Reply
At most eight lines with files, red/green checks and limitations.
