FORCE-Task: T-F07-skill-discovery
FORCE-Domain: skill-registry

# Goal
Add bounded scoped metadata discovery to the verified skill registry. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and registry/manifest first. Approved §§10.1, 10.3–10.4, lines 2077–2146.

# Decisions already made
42c6b70 establishes host-owned exact scoped review, quarantine and immutable packages. Discovery returns only bounded metadata (name, tags where supported, capability, version, provenance, permissions, compatibility and review state). It supplies no bytes or authority and never activates a skill. Use existing manifest/schema conventions; any optional tags must be backwards compatible and preserve exact prior digest semantics. Deterministic bounds/cursor or bounded deterministic output, scope from Principal, reject invalid filters. Package builder and runtime integration remain separate.

# Code map
src/yantra/skills/{manifest.py,registry.py,package.py,__init__.py}, existing capability and compatibility fields, tests/unit/test_v1_skill_registry.py, docs/architecture/skill-engine.md.

# Scope
Only skill metadata discovery and necessary backward-compatible manifest surface if required, focused tests and skill-engine docs. No updates to unrelated lanes, approved spec, credentials, remote service, pushes, deployment, staging or commits.

# Red first
Show cross-owner and cross-tenant metadata is excluded; filters work by name, tags, declared capabilities and exact version; quarantine/revocation are visible only as status; truncation/paging and deterministic order hold.

# Checks
Run focused skill pytest, Ruff lint/format and Pyright. Report exact results.

# Parity
Keep existing package digest and lock behavior for already-valid tagless manifests. Preserve approval and current policy checks at resolution and dispatch.

# Reply
Changed files, tests, limitations and concise LANE NOTES. Do not stage.
