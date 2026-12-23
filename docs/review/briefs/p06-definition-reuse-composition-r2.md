FORCE-Task: T-F04-definition-reuse-composition
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra, make the host context boundary actually use the existing route-bound `ScopedDefinitionCache` (`put_bound`/`fetch_bound`, `DefinitionBinding`, committed 5bca690) for immutable skill definition reuse, so a composed reuse is bound to exact owner/tenant, account, source revision, grant, provider-policy revision, skill digest, model/tokenizer revision, purpose and destination. Spec: dream_build.md §7.3 (lines 1709-1739) and §7.5 (1740-1760). Run `git status --short` and `git log -3 --oneline` first; tree should be clean at 1ad202d or later.

# Decisions already made
- Composition point: `src/yantra/skills/supplements.py` `SkillSupplementAdapter` (the pinned skill supplement source). Add an OPTIONAL constructor-injected `ScopedDefinitionCache` plus a trusted host route-binding provider (typed callable/Protocol returning `DefinitionBinding` for the current request, or None). No cache injected => behaviour, outputs and tests byte-for-byte unchanged.
- On a request: build `DefinitionKey` (kind SKILL, digest = existing pinned skill digest), call `fetch_bound`; on hit reuse the cached payload; on miss load exactly as today, then `put_bound`. The live authorization check and all existing pin/digest/manifest validation still run on every request; the cache never skips authorization or widens scope. Any cache/binding error or missing binding => fall back to the uncached path (never fail open, never serve stale), with no exception text leaked.
- Skill digest in the binding must equal the pinned digest; mismatched route dimensions are a miss.
- No new authority, credentials, persistence, or provider calls. No changes to definitions.py semantics.

# Scope
May edit: src/yantra/skills/supplements.py, src/yantra/skills/__init__.py (exports only), new tests in tests/unit/test_v1_skill_definition_reuse.py, docs/architecture/context-engine.md (one short paragraph). Off-limits: src/yantra/context/*, src/yantra/storage/*, src/yantra/memory/*, src/yantra/runtime/* (another worker owns memory/runtime), dream_build.md. Do not stage or commit.

# Red first
Test that two identical requests with an injected cache load the skill once and serve the second from cache; then that changing each binding dimension (account, provider_policy_version, tokenizer_version, destination, skill_digest) forces a reload; that live denial on the second request returns no content; and that no cache => identical output to today.

# Checks
uv run pytest -q tests/unit -k "skill or definition" ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files changed with line anchors, test counts, then LANE NOTES:.
