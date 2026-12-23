FORCE-Task: T-F07-skill-deferred-runtime
FORCE-Domain: skill-registry

# Goal
Compose existing metadata-only skill resolution and selective resource loading into the actual host supplement and dispatch guards. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and scope first. Approved §§10.2–10.4, lines 2114–2147.

# Decisions already made
6274caf exposes same registry metadata-only index and load_selected_resources. Existing SkillSupplementAdapter and PinnedSkillDispatchGuard currently resolve fully materialized packages; lower-trust selected context must request only explicit paths, and dispatch checks need no bytes. Reuse the existing validated graph. Bind the captured root and whole resolution digest before any loader callback, and preserve each current policy, revocation and available tool check. Keep the legacy public resolve return shape and old in-process callers. Do not relax generated candidate evaluation or introduce new runtime authority.

# Code map
src/yantra/skills/{registry,supplements}.py, related tests and docs. Use existing checked graph rather than a duplicate resolver.

# Scope
Only skill registry/supplement source, focused tests, skill-engine docs. No runtime engine, context definitions, storage, creds, approved spec, staging, commits, pushes or deploy.

# Red first
Drive normal engine supplement port with a deferred package: metadata resolve and tool dispatch perform zero loader reads, valid supplement requests only selected path, wrong graph digest/revoked dependency makes zero reads, bounded cross-scope and context behavior preserved.

# Checks
Run focused skill and context runtime tests, Ruff lint/format and Pyright. Give exact outcomes.

# Parity
No broad library loading, no authority changes, no default external dependency.

# Reply
Changed paths, tests, limitations and concise LANE NOTES. Do not stage.
