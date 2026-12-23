## Goal
Implement a deterministic, evidence-guided routing ranker over already eligible models per approved dream_build.md §6.3–6.5 (1616–1675). This unit does not modify gateway dispatch.
## Decisions already made
Reuse the existing ModelRoutingPolicy eligibility filter. The ranker accepts only already eligible ordered candidates plus frozen per-task-class evidence and versioned explicit strategy. Require a comparable held-out cohort and explicit sample counts; the initial candidate sample threshold is 20. Unknown metrics use static order without invented scores. Normalize latency and cost with configured finite fixed bounds and use a versioned deterministic score with stable preference tie break and model reference. Preserve evidence provenance in the result, keep unknown separate and reject malformed or duplicate evidence. No policy grants from the ranker; existing fallback/approval remains unchanged. Put gateway activation behind separate integration later.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/routing/policy.py choose_automatic and RoutingDecision; catalog ModelCatalogEntry; core canonical serialization and existing tests.
## Scope
Only a routing/evidence.py implementation, tests/unit/test_v1_routing_evidence.py and docs/architecture/routing-evidence.md. Preserve approved spec and other worker outputs. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test repeated runs with frozen inputs produce identical rank/digest, insufficient/missing evidence follows configured preference, tied scores obey order, and evidence for an ineligible model does not enter results or grant selection.
## Checks
Bounded focused pytest plus Ruff lint/format and strict Pyright using explicit uv interpreter.
## Parity
Offline deterministic fixtures only. No paid inference, auto-activation or benchmarks.
## Reply
At most eight lines with files, red/green checks and gaps.
