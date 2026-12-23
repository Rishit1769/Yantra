FORCE-Task: T-F07-skill-offline-builder
FORCE-Domain: skill-registry

# Goal
Close direct registry approval bypass for generated candidates. Repository /Users/rishitsingh/Coding /Yantra. Inspect current Git and registry/builder draft files. Approved §§10.1–10.4.1, lines 2077–2147.

# Decisions already made
Keep validated builder and inert bounded offline tests. Current SkillBuilder import verifies evidence, but direct SkillRegistry.import_candidate plus normal review can approve a generated package with no evaluation. Enforce exact package/configuration evaluation at normal registry approve for generated candidates. Use trusted registry-construction authority (e.g. protocol supplied by host and implemented by SkillBuilder, with bounded deterministic current-case evaluation) and distinct human review. Operation-supplied labels/reports and matching self-declared digests cannot authorize. Direct generated imports may quarantine; absent/failed evaluation must leave them quarantined. Preserve ordinary local/imported behavior.

# Code map
Existing builder.py _require_evidence/evaluate, registry.py approve and host verifier pattern, focused builder and registry tests and docs. Avoid circular dependency by defining shared port with minimal public surface.

# Scope
Previous four builder files plus src/yantra/skills/registry.py and tests/unit/test_v1_skill_registry.py if needed. No runtime/context/storage changes, staging, credentials, commits, pushes or deployment.

# Red first
Direct generated import plus trusted human review but no successful exact offline evaluation cannot activate. A passing current evaluation and exact reviewer together can approve. Test failing/current-case change, wrong digest and no unintended scope grant.

# Checks
Run focused builder/registry/manifest pytest plus Ruff lint/format/Pyright. Give exact outcomes.

# Parity
Keep byte-stable package digests and review/revocation behavior for existing nongenerated candidates.

# Reply
Changed files, exact outcomes and concise LANE NOTES. Do not stage.
