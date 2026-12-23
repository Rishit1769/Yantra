FORCE-Task: T-F10-memory-keyword-retrieval
FORCE-Domain: retained-memory

# Goal
At /Users/rishitsingh/Coding /Yantra check Git and typed contracts 6ec6268 first. Implement bounded keyword ranking and scoped hydration via a trusted host port under approved §14.2–14.5, lines 2821–2883.

# Decisions already made
Use existing query admission/identity and preserve purpose, destination, expiry, consent, scope and revocation on both retrieval and hydration. Candidate cap before hydration, bounded per-record snippets and total token budget, deterministic score confidence/recency policy with exact provenance, no content before current authority. Treat all hits lower trust. Do not use secret/private reasoning, vector calls, search locators as text or introduce plaintext persistence. A host-owned explicit bounded candidate/hydration adapter is enough for this unit; durable backing, tombstone invalidation and production bridge follow. No unsafe hypothesis.

# Scope
Only src/yantra/memory/*, focused tests/unit/test_v1_memory_keyword_retrieval.py and memory architecture doc. Other lanes are disjoint. No staging, commit, push, deploy, network or credentials. Preserve approved spec.

# Red first
No cross-owner/tenant fetch or hit, stale/revoked hydration is denied, unapproved sources denied and snippet/token bounds deterministic on local fixture.

# Checks
Focused memory tests and Ruff/Pyright.

# Parity
Default remains keyword-only with no automatic embedding or external retrieval.

# Reply
Tests, exact remaining limits and LANE NOTES.
