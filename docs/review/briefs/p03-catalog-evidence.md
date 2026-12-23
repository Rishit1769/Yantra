## Goal
Implement the remaining F02 catalog lifecycle and pricing provenance in /Users/rishitsingh/Coding /Yantra. Read approved dream_build.md §5.3 and §5.5–5.6, particularly the TTL, account/version and immediate invalidation rules.
## Decisions already made
One registered adapter is one provider account/configuration context at a time. Bind cached records to trusted registration identity and credential/policy epoch, never to credential values. Keep existing discovery/peek/get/invalidate entry points. Use default TTL 900s, with bounded time and entries. Preserve unknown pricing information and explicitly carry version/date/currency metadata when known. A cached-input price of exactly zero is a valid price.
## Code map
src/yantra/providers/catalog.py contains ModelCatalog, ModelCatalogEntry and ModelPricing. registry.py owns registrations. Inspect tests/unit/test_gateway_foundation.py and direct catalog use. A separate worker owns gateway.py and already calls catalog peek, so keep that signature usable and do not edit gateway.
## Scope
Only src/yantra/providers/catalog.py, src/yantra/providers/registry.py, tests/unit/test_v1_catalog_evidence.py and docs/architecture/provider-catalog-evidence.md. Make replacement and explicit grant invalidation discard stale discovery even when a provider ID is reused. Keep explicit refresh. Discovery should have a finite timeout independent of adapter behavior and avoid global lock during unrelated provider I/O, with bounded coordination and no leaked tasks. Prevent stale in-flight discovery from repopulating the cache after invalidation or registry change. Preserve current client contracts and spec bytes. Do not commit, push or deploy.
## Red first
Test default TTL, refresh and adapter replacement, concurrent invalidation and late completion, mismatched provider identities, discovery deadline, unrelated discovery concurrency, model limit, missing/zero pricing semantics and immutable dated version metadata.
## Checks
Run new tests and test_gateway_foundation.py, Ruff lint and format, and source Pyright with the active uv Python interpreter. Use mocked adapters only.
## Parity
No live API, credentials or paid transactions. Do not infer undocumented capability from an adapter/model name or fabricate costs, dates, or verification provenance.
## Reply
Report files, actual check results and known limitations in eight lines without raw credentials or provider payloads.
