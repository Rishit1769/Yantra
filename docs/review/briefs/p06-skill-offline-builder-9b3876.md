FORCE-Task: T-F07-skill-offline-builder
FORCE-Domain: skill-registry

# Goal
Add a builder for creating or editing a candidate, validating its exact immutable files, running bounded offline evaluation cases and importing the candidate in quarantine. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§10.1–10.4.1, lines 2077–2147.

# Decisions already made
42c6b70 supplies host review and exact locks; a473c89 supplies metadata discovery. Reuse manifest parser, package validator and registry quarantine. Offline cases are configured host-owned, bounded and run without model/provider/network/tool execution. Evaluate actual package facts/resources through a constrained declarative case representation or established in-repo seam. Bind outcomes to exact package/case digests, fail closed, never authorize review, activation or grants, and require generated candidates to present separately verified exact passing test evidence before approval if within this scoped adapter. Existing hand-imported local metadata callers should continue working. Draft synthesis from retained workflows belongs to its later explicitly scoped task.

# Code map
src/yantra/skills/{manifest.py,package.py,registry.py,__init__.py}, existing digest helpers. No committed general evaluation engine exists; keep this slice small and skill-specific.

# Scope
Skill builder source, smallest necessary skill-registry integration, focused skill tests and docs/architecture/skill-engine.md. No engine, context, persistence, external services, writes of shared files, staging, commits, pushes, credentials or deployment.

# Red first
Test ordinary local candidate editing creates a new digest and remains quarantined, malformed/generated package rejection, bounded independent offline cases, evidence pinned to exact package, failure remains quarantined, and no capability elevation.

# Checks
Run focused skills pytest, Ruff lint/format and Pyright. State exact counts.

# Parity
Preserve tagless digests and current scoped review/resolve behavior. Cases are local inert checks, never shell or package code.

# Reply
Report changed files, validation, limitations and concise LANE NOTES. Do not stage.
