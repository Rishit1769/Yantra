## Goal
Finish the existing uncommitted P02 admission draft. Review the current files and previous worker diff first.
## Decisions already made
Keep the scheduler contract from p02-admission.md. Fix queue-bounds test fixture by holding one available slot while other eligible requests wait; impossible demand must still reject. Fix the capacity-one nested fixture and any hanging path with deterministic bounded checks. Review queue cancellation, expired wait cleanup and bounded retired history. Preserve the consumer API unless needed for correctness; document the host timer requirement if external expiration remains. Run pytest with a bounded shell timeout using the standard library subprocess timeout if necessary.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. Files src/yantra/runtime/admission.py, tests/unit/test_v1_admission.py. Initial test evidence: test_queue_bounds_are_explicit_global_and_per_root fails because the fixture has zero total execution capacity. Another test hung after seven passes, so run tests individually when diagnosing.
## Scope
Only src/yantra/runtime/admission.py, tests/unit/test_v1_admission.py and docs/architecture/resource-admission.md. Preserve all sibling work and the approved specification. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Reproduce the queue fixture failure and identify any separately hanging case with a bounded run. Use assertions and event barriers to ensure tests cannot hang indefinitely.
## Checks
uv run pytest -q tests/unit/test_v1_admission.py under a bounded runner, Ruff check and format, and Pyright explicit interpreter for source.
## Parity
Pure Python deterministic asyncio, no live services.
## Reply
At most eight lines with root causes, fixes, red/green checks and remaining integration.
