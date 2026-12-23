FORCE-Task: T-F09-original-retry-authority
FORCE-Domain: effect-recovery

# Goal
Persist a verified original retry grant in transaction A so a subsequent proven non-dispatch can use it. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant source first. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2500–2509 and 2728–2737. 8d626aa requires persisted retry authority and exact before-B non-dispatch proof on later attempts. There is no production entry for persisting original authority; current tests seed it. Reuse the existing RetryAuthority and effect_journal_retry_authority table without changing schema (immutable main SQLite migration in a parallel lane). Accept optional retry authority only through an explicit trusted host-verified argument or equivalent bounded original authorization seam, never deriving a new grant from the retry request. Initial A must bind original digest, policy, expiry and finite maximum before consumption and persist the grant atomically with the first approval debit and attempt. Preserve one-time approval invocation binding; reject a late or inflated insertion. Record only exact bounded evidence. A later engine integration must authenticate the independent grant before passing it, and this unit must not enable any external dispatch.

## Scope and checks
Only effect_sql.py, focused tests/unit/test_v1_effect_sql_original_retry.py and related effect docs. Do not edit sqlite.py, sqlite_effects.py, or migration constants. Test typed positive initial grant, rollback with approval, stale/mismatched/expired grants, absence refusing retries, no proof refusing retries, late grant denied and valid bounded retry through real journal without raw seeding. Run focused effect tests, Ruff and strict Pyright. Report exact results and LANE NOTES.
