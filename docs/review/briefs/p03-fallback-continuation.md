## Goal
Implement deterministic cross-provider message reconstruction and lineage checks for F03 in /Users/rishitsingh/Coding /Yantra from approved dream_build.md §6.4–6.5 and the existing lineage contract.
## Decisions already made
Validate the immutable history that will actually be forwarded. Destination policy is supplied by trusted host data using the existing Lineage/DerivedLineage, ConfigEpoch and authorize_lineage_access APIs. Keep per-message identifiers and validated tool proposal/result pairs. Strip source provider extension/signature and opaque provider-specific options on cross-provider continuation. Reject reasoning-only messages whose required history cannot be represented, orphan or mismatched tool results, and unresolved proposals. No new model or tool call, remote action, policy decision, or synthesized observation is allowed in this reconstruction.
## Code map
src/yantra/core/messages.py contains role and typed content models. src/yantra/core/lineage.py and docs/specifications/lineage-contract.md contain the shared disclosure verifier. src/yantra/providers/base.py defines ModelRequest. Another worker owns gateway.py; the orchestrator will wire your helper in the next coherent unit.
## Scope
Only src/yantra/routing/continuation.py, tests/unit/test_v1_routing_continuation.py and docs/architecture/fallback-continuation.md. Expose a small pure typed builder for cross-provider history taking the request, trusted source/destination and optional host lineage authority validated per source when configured. Fail closed on any lineage denial, stale epoch, required relationship loss or malformed history. Preserve request ID and content order. Inspect actual built-in translations for unsupported history rather than certifying universal interoperability. Do not edit gateway, the approved spec or unrelated files. Do not commit, push or deploy.
## Red first
Test preserving normal multi-tool turns and result identities, rejection of orphan, duplicate and unresolved call IDs, removal of private extensions and vendor options, refusal of reasoning-only fallback, denial for a prohibited lineage destination even under otherwise valid configuration, and allowance after exact trusted checks.
## Checks
Run the focused suite, Ruff lint/format, and source Pyright with the active uv interpreter. Exercise existing typed message and lineage tests for compatibility.
## Parity
Use mocked data only. Distinguish the helper from later gateway wiring and actual provider capability and no live claims.
## Reply
List precise files, actual checks and provider representability assumptions. Omit private payloads and credentials.
