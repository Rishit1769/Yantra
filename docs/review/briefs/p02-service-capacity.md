## Goal
Add host-configured provider request and worker capacity to the verified P02 capacity controller, from dream_build.md §4.5–4.7 (1253–1435).
## Decisions already made
Add finite nonnegative integer provider-request and worker-slot caps to HostCapacityPolicy. Leave both zero by default because provider and worker availability requires trusted configuration. Provider concurrency can be configured for lightweight work; worker capacity must remain zero while RAM is unknown/stale or under critical pressure. Under warning, serialize optional workers by limiting to at most one. Critical pressure admits no new provider or worker work. Preserve configured CPU/memory/disk logic and existing callers. Do not infer any true sandbox or provider entitlement. The engine integration consumes these counters separately in a follow-up task.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/host_capacity.py HostCapacityPolicy, _compute_capacity; ResourceVector in runtime/admission.py. Existing host capacity tests.
## Scope
Only host_capacity.py, tests/unit/test_v1_host_capacity.py and docs/architecture/host-capacity.md. Preserve approved spec and disjoint worker files. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test trusted configured service caps on normal measured host, unknown memory disables worker caps, and warning/critical pressure constrains caps without reclaiming existing leases.
## Checks
Bounded focused pytest for host capacity, Ruff check/format, strict Pyright explicit uv interpreter.
## Parity
Offline injected observations, no live tools or services.
## Reply
At most eight lines with changed files and red/green tests.
