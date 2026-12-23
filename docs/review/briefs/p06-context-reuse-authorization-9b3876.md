FORCE-Task: T-F04-context-reuse-authorization
FORCE-Domain: context-compiler

# Goal
Supply guarded reusable immutable context definitions with live authorization and expiry on cache hits, including grant/source/model policy scoping. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and definition cache first. Approved §§7.3 and 7.5, lines 1711–1719 and 1741–1753.

# Decisions already made
4d553c0 supplies bounded owner+tenant version/digest LRU of immutable trusted definitions; it remains a private pure primitive and caches no access decisions. Add a minimal host-owned cache accessor or extend the existing cache for scoped reusable definition selection, with current authorization and lineage check on every served hit, exact approved context dimensions where applicable, bounded TTL and explicit invalidation. Credentials, protected retrieved text and authorization decisions cannot enter it. Share existing key/digest bounds and avoid building a second storage/cache architecture. Preserve previous direct/pure behavior for current tests where appropriate.

# Code map
src/yantra/context/definitions.py, core lineage/identity access conventions and relevant context tests. Avoid trusting model or per-call assertions as authority.

# Scope
Context definitions source, tests and context-compiler docs. No runtime, storage, skill or tool edits. No approved spec changes, credentials, staging, commits, pushes or deployment.

# Red first
Prove wrong scope/tenant and stale revision/grant/policy don't hydrate, a previously cached item still consults current trusted authorization, expiration wins with stable tested clock, and revoked entries cannot leak through listing or cache hits. Include cache entry/byte and mutable-input regression.

# Checks
Run focused cache/compiler tests, Ruff lint/format and Pyright. Report exact results.

# Parity
Keep default optional behavior, pure deterministic bytes and normal scope contracts. No cache used for protected retrieved payloads.

# Reply
Changed files, exact checks, limitations and concise LANE NOTES. Do not stage.
