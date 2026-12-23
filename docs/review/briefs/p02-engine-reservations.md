## Goal
Account for retained run memory and actual model/worker work separately from execution permits, in the existing P02 engine path. Approved §4.5–4.7 (1253–1435).
## Decisions already made
Add trusted engine constructor options retained_memory_bytes (nonnegative int, default 0) and explicit provider/worker admission toggles (default off for existing caller compatibility, require an AdmissionScheduler when enabled). Retained memory is part of the initial atomic grant, then split into its own lease with AdmissionScheduler.split; subsequent active reacquisition omits that retained portion. Preserve scope, release execution leases before waits, and always release retained lease at final settlement including cancel/deadline. An enabled provider request takes one provider_requests permit only while actually awaiting the gateway, after releasing execution, and releases before active reacquisition. An enabled worker request takes one worker_slots permit only for an authorized subprocess handler at actual dispatch (never while waiting for approval or on denied tools); keep existing runtime authorization, TTL rechecks and executor limits. Use generation-safe release and make child/outer cancellation settle every grant. Do not claim hardware enforcement. No storage or distributed code.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/engine.py existing acquire/release execution closures and exact effect dispatch. Scheduler split and ResourceVector in runtime/admission.py. Existing subprocess boundary metadata in src/yantra/tools/base.py and execution port. HostCapacityPolicy service caps in runtime/host_capacity.py.
## Scope
Only runtime/engine.py, tests/unit/test_v1_engine_reservations.py and docs/architecture/agent-execution-engine.md. Preserve approved spec and legacy consumers. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test retained memory during a blocked provider await, independent execution slot availability, one provider request at a time across two runs, no service reservation before trusted approval and zero reservations after cancellations/deadline. Avoid external providers and isolate subprocess behavior with the existing controlled fixture if worker coverage requires one.
## Checks
Bounded pytest for new tests and existing engine suites plus Ruff lint/format and explicit interpreter strict Pyright.
## Parity
Deterministic offline domain tests. No kernel or external isolation claims.
## Reply
At most eight lines listing changed files, failures fixed, checks and remaining requirements.
