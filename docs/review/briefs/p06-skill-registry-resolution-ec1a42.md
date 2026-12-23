FORCE-Task: T-F07-skill-registry-resolution
FORCE-Domain: skill-registry

# Goal
At /Users/rishitsingh/Coding /Yantra check Git and ec99e0f first. Build bounded local skill registry and dependency resolution with reviewed immutable version locks per approved lines 2077–2151.

# Decisions already made
Reuse exact validated SkillPackage and manifest. No request-owned approved flag; explicit independent host review authority for approving a local/imported candidate. Owner/tenant, immutable per version digest pins, revoked/quarantined denial, runtime compatibility and deterministic dependency versions/depth/count/cycle checks. Scope intersection uses existing policy types, never extends grants; email delivery remains unavailable even declared. No executing resources or including metadata as model authority. A bounded in-process host registry is acceptable for this unit; persistence/CLI and context integration are separate.

# Scope
Only existing src/yantra/skills packages plus focused tests/unit/test_v1_skill_registry.py and skill architecture docs. No network, credentials, staging, commit, push, deploy or approved spec change. Other domains are disjoint.

# Red first
Foreign, unapproved, changed digest, revoked, cyclic and unmet scope requests refuse. Exact approved bounded graph resolves deterministically.

# Checks
Focused skill suites and Ruff/Pyright.

# Parity
No external marketplace or execution.

# Reply
Exact tests, limitations and LANE NOTES.
