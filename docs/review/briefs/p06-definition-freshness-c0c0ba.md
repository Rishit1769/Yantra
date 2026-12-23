FORCE-Task: T-F04-definition-reuse-freshness
FORCE-Domain: context-compiler
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Cached definition lease and LRU checks use separate files from the runtime history adapter and can be independently verified now.

# Goal
In /Users/rishitsingh/Coding /Yantra harden the scoped definition cache's existing live-authority read and listing. Check Git and exact files first. Approved 1745–1753. No runtime integration or new cache-key surface in this slice.

# Correction
ScopedDefinitionCache.fetch and keys currently check clock, digest and identity before invoking the live callback, then return the old entry even if expiry elapses or the callback reenters and deletes or replaces the entry. Recheck time and exact retained entry after the callback before serving, including listings. Keep eviction/miss semantics and do not discard a replacement inserted during an old authorization check. Preserve existing app-facing API, avoid locks held across callbacks, handle clock regression deterministically and keep work bounded and other keys unaffected. Prefer tiny changes to established internal cache lookups over new abstractions.

# Scope and checks
Only src/yantra/context/definitions.py, tests/unit/test_v1_context_scoped_definition_cache.py and docs/architecture/context-engine.md if needed. Do not edit context-compiler.md or other lane files. Test expiry/regression during authorization, deletion and replacement during successful and denied callbacks for fetch/list, no evicting replacement, and LRU parity. Run relevant pytest, Ruff and Pyright. Do not stage or commit. Include LANE NOTES.
