FORCE-Task: T-F07-skill-deferred-resource-index
FORCE-Domain: skill-registry

# Goal
Support a host-owned metadata-only index and lazy approved exact resource loading in the skill registry. Repository /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant registry interfaces first. Approved §§10.1–10.4, lines 2077–2147, especially §10.3.

# Decisions already made
Current SkillRegistry retains an in-process SkillPackage per record for fixture and explicit temporary mode. Spec requires indexing metadata/digests without bulk package contents. Add bounded host-owned deferred selection using existing manifest/registry policy and exact package verification. Store only bounded metadata and opaque holder reference in deferred paths. Discover and approval-state lookup must never load bytes. Only authorized selected versions and explicit resource paths may ask the host loader after current graph/policy check, and returned bytes/digests are validated. Preserve existing callers' exact return contracts or provide a small optional host path without breaking current integration. No external catalog, dependency installer, execution or default changes. Keep the scope focused and avoid a second independent registry.

# Code map
src/yantra/skills/{registry.py,package.py,manifest.py,supplements.py}; current package bounds, exact full resolution digest, existing tests and skill-engine docs.

# Scope
Skill registry and necessary resource adapter, focused tests/docs. No runtime engine, context, persistence service or SQLite changes. No network, credentials, staging, commits, push or deploy.

# Red first
Test metadata-only indexing/discovery reads zero resource bytes, disallowed graph/pin makes zero reads, selected bounded verified digest reads only authorized paths, corrupt/missing/foreign loader outputs fail closed, and committed in-memory usage remains valid.

# Checks
Run focused skill/runtime supplement tests, Ruff lint/format and Pyright. Report actual counts.

# Parity
Generated approval still requires independent current evaluation and human review, and lazy content never grants authority.

# Reply
Changed paths, checks, limitations and concise LANE NOTES. Do not stage.
