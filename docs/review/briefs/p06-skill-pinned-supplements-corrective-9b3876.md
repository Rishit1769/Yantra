FORCE-Task: T-F07-skill-pinned-supplements
FORCE-Domain: skill-registry

# Goal
Close independent review gaps in the uncommitted skill supplement adapter. Repository /Users/rishitsingh/Coding /Yantra. Check Git and current three draft files. Approved §§10.2–10.4 and 7.1–7.4, lines 2114–2147 and 1678–1740.

# Decisions already made
Keep scoped per-turn exact resolution and bounded selected text. Current pin compares only root package/manifest digests; bind and verify the immutable resolution digest for the entire dependency graph and effective capability set. Current adapter uses only its host catalogue callback for tool availability; intersect it with authorized_tool_names from this authenticated engine turn before resolution. A globally present tool excluded for this turn cannot satisfy a requirement. Preserve no-tools packages and default no-port behavior. No code execution or dispatch changes.

# Code map
src/yantra/skills/supplements.py SkillResourceSelection and _resolve_exact, registry SkillResolution.resolution_digest, runtime SupplementRequest.authorized_tool_names, tests/unit/test_v1_skill_supplements.py.

# Scope
Only existing three draft files. No engine, context, storage, secret, staging, commit, deployment or push changes.

# Red first
Test same root pin with changed dependency closure digest fails before loading and a host-available tool absent from this turn fails. Verify allowed intersection and normal no-tools package. Preserve revoked version and pin-mutation tests.

# Checks
Focused skill and runtime context suites, Ruff lint/format and Pyright. Give actual counts.

# Parity
Keep immutable resource bytes and no privilege increase.

# Reply
Changed paths, actual checks and concise LANE NOTES. Do not stage.
