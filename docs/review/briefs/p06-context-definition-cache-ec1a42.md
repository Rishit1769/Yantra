FORCE-Task: T-F04-context-definition-cache
FORCE-Domain: context-compiler

# Goal
At /Users/rishitsingh/Coding /Yantra inspect Git and verified compiler/runtime first. Implement bounded immutable definition reuse from approved section 7.3 lines 1711–1719.

# Decisions already made
Owner/tenant/version/digest isolate exact verified compiled definitions; bound total bytes and entries, deterministic LRU eviction, never cache caller text or current authorization decisions. Cache reusable host definitions only. Validate provided digest from canonical payload before insertion and never substitute on mismatch. Add a narrow usable cache seam and, if an existing definition-only entry permits it, integrate without touching other lanes or weakening policy. Don't invent definitions or provider behavior.

# Scope
Only src/yantra/context/* and focused tests/unit/test_v1_context_definition_cache.py plus context docs. No engine or tools edits, credentials, staging, commits, deployment or spec changes.

# Red first
No cross-owner/tenant retrieval, invalid digest refused, eviction respects exact capacities and access order. Bound preparation before allocation.

# Checks
Focused pytest, Ruff and Pyright.

# Parity
No retrieval, persistence or network request.

# Reply
Exact changes, tests, omissions and LANE NOTES.
