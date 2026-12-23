FORCE-Task: T-F04-context-reuse-authorization
FORCE-Domain: context-compiler

# Goal
Correct the remaining clock and enumeration exposure in the uncommitted scoped cache accessor. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and four draft files. Approved §§7.3/7.5, lines 1711–1719 and 1741–1753.

# Decisions already made
Preserve the existing reusable immutable primitive, owner/tenant scope, stable digests and exact admission. Public scoped calls currently accept a per-call now override that can defeat expiry, expose the raw cache property, and keys() consults TTL but not current authorization. Remove caller clock overrides on guarded API (use injected host clock alone), remove direct primitive exposure from the guarded accessor, and use the same live authorization+lineage check for keys and fetch. Denial/exception returns no contents or metadata and must not leak host messages. Preserve exact dimensions for lookup; if existing primitive stores only one admission per identity, explain replacement versus concurrent scoped keys or implement minimal exact separate identity without duplicating cache. Reuse bounded bookkeeping.

# Code map
src/yantra/context/definitions.py ScopedDefinitionCache/DefinitionCache, test_v1_context_scoped_definition_cache.py, context-compiler docs.

# Scope
Only existing four draft files. No runtime, storage, skills, networking, credentials, staging, commit, push, approved spec or deployment changes.

# Red first
Prove listing after independent authority revocation reveals nothing before any fetch. Prove per-call clock cannot resurrect expired entry. Test exceptions do not leak content/authorization messages, wrong scope isolation, byte and entry limits.

# Checks
Run scoped/cache/compiler tests, Ruff lint/format and Pyright. Report exact outcomes.

# Parity
Primitive's committed same-scope semantics remain valid. Guarded reuse never serves protected retrieved content or cached access decisions.

# Reply
Exact changes/checks and concise LANE NOTES. Do not stage.
