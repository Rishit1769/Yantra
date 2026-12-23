FORCE-Task: T-F07-skill-registry-resolution
FORCE-Domain: skill-registry

# Goal
Correct the remaining trust gaps in the verified-in-isolation but uncommitted registry draft. Repository /Users/rishitsingh/Coding /Yantra. Check current Git and the four draft files before editing. Scope §§9.2–9.5, approved lines 2077–2151.

# Decisions already made
Preserve existing manifest, registry behavior, and required-tools checks from the previous output. SkillReviewRequest currently omits owner and tenant, so identical package review facts can match across scopes. The call-supplied authority currently selects its own verifier. Move the verifier into trusted SkillRegistry construction and bind each exact request to the actual record owner and tenant. Missing verifier must fail closed on approval/revocation while permitting quarantined imports. No production caller outside tests.

# Code map
Read approve/revoke, SkillReviewRequest, SkillReviewAuthority, SkillReviewVerifier and _require_verification. Existing tests already have a fake exact review source. Keep it host-installed in tests.

# Scope
Only src/yantra/skills/{registry.py,__init__.py}, tests/unit/test_v1_skill_registry.py and docs/architecture/skill-engine.md. No staging, commits, pushes, credentials or deployment. Leave concurrent SQLite work alone.

# Red first
Show the same identity/version/digest reviewed in owner A or tenant X cannot authorize owner B or tenant Y. Show per-operation labels cannot install a permissive verifier. Preserve fail-closed behavior when review is absent, stale or throws.

# Checks
Run targeted registry and manifest pytest, Ruff lint and format and Pyright. Report exact commands and state.

# Parity
Review labels are metadata; actual host policy and availability still restrict resolved graph. The skill never grants authority.

# Reply
Provide exact delta, checks and LANE NOTES, and return promptly.
