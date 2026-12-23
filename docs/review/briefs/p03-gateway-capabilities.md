## Goal
Complete the public gateway capability/discovery contract and close media downgrade gaps for F02 in /Users/rishitsingh/Coding /Yantra. Read approved dream_build.md §5.1–5.4 and §6.1.
## Decisions already made
Expose additive gateway async capability description and a bounded catalog listing API over the existing registry and catalog. Describe must expose actual tri-state capability and known limits without forcing network discovery. Unknown required capability fails before dispatch. Add explicit text/vision/audio declarations to the existing ProviderCapabilities and preserve model-specific metadata merge. Existing text-only calls that require no newly named capability carry on. Built-in adapters currently use text; never promise image/audio encoding unless the implementation already maps it. Do not silently drop MediaRefContent or transmit opaque references to an incapable provider. Configured custom provider implementations can carry explicit true capability and accept the typed media block.
## Code map
src/yantra/providers/gateway.py already contains _check_capabilities, _select_automatic and ModelCatalog operations. src/yantra/core/contracts.py defines tri-state capabilities and merge logic. src/yantra/core/messages.py defines MediaRefContent. providers/base.py defines ModelRequest and adapters/common.py contains text serialization. Inspect built-in capability defaults and usage of merge_capabilities.
## Scope
Only src/yantra/providers/gateway.py, src/yantra/core/contracts.py, src/yantra/providers/base.py, src/yantra/providers/adapters and src/yantra/providers/mock.py as needed, tests/unit/test_v1_gateway_capabilities.py and docs/specifications/model-provider-contract.md. Reuse existing contracts and routing policy with stable semantics. If media input is unsupported, reject at preflight with a safe typed error. Do not implement media retrieval, new protocols, external demos, or live API checks. Do not modify approved spec bytes, unrelated files or existing tests. Do not commit, push or deploy.
## Red first
Cover cached and uncached capability description, auto/manual/fallback media selection using hard constraints, unknown media kinds, request detection from typed media blocks without relying on declared required capabilities, explicit media denial in built-in text-only adapters, and bounded catalog listing without live calls. Use only mocked fixtures.
## Checks
Run new and baseline gateway, provider and conformance tests, Ruff lint/format and strict source Pyright with active uv interpreter.
## Parity
Test independent of platform or provider account. Keep existing live claims and identify explicit evidence gaps.
## Reply
Report changed files, exact checks and results, and remaining capability limits. Include no values from credentials or real request payloads.
