## Goal
Connect the verified frozen evidence ranker to the existing gateway's explicitly approved automatic routing. Follow approved dream_build.md §6.1–6.5 (1588–1675).
## Decisions already made
Preserve manual and automatic-static behavior. An opt-in scoring strategy must be bound into the existing exact routing approval fingerprint by an optional strategy digest. Old fingerprints without a strategy remain valid. The gateway takes an immutable trusted strategy and evidence snapshot; validate digest and existing approval before ranking. Apply existing hard filters first, enhanced to exclude known context-window and output-limit violations when estimates are present. Rank only eligible catalog entries and expose the bounded strategy version/digest in RoutingDecision; do not write raw evidence provenance into gateway audit metadata. A request without usable comparable evidence follows configured static order for unknown models. No new fallback permissions, provider activity or runtime policy authority. Leave later provider data-lineage policy wiring to the planned context/integration phases.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/providers/gateway.py _select_automatic; src/yantra/routing/policy.py ModelRoutingPolicy/RoutingDecision; src/yantra/routing/evidence.py rank_eligible_routes, RoutingStrategy; test_gateway_foundation.py.
## Scope
Only gateway.py, routing/policy.py, routing/evidence.py where a minimal strategy helper is needed, tests/unit/test_v1_gateway_routing.py and docs/features/model-routing.md. Preserve approved spec. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Exercise normal gateway generate with approved strategy, assert top eligible evidence-ranked model, stale or unapproved strategy rejects before invoke, high-scoring incompatible model is excluded, missing evidence uses static order, and legacy exact approval fingerprint stays stable.
## Checks
Bounded pytest focused plus existing gateway and evidence tests. Ruff lint/format and strict Pyright explicit uv interpreter.
## Parity
Mocked catalog, capability and completion. No external credentials.
## Reply
At most eight lines with files, red/green checks and integration gaps.
