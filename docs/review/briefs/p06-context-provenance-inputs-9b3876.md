FORCE-Task: T-F04-context-provenance-inputs
FORCE-Domain: context-compiler

# Goal
Support bounded host-authorized optional skill, memory and summary segments in the provider request assembly seam. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§7.1–7.4, lines 1678–1740.

# Decisions already made
The pure compiler and bounded runtime assembly are committed through a425fb3. Supplementary content is optional and never gains authority. Provide an explicitly host-owned assembly entry, preserve resource ID/version, owner, retrieval timestamp, source type, sensitivity and trust in the frozen digest, and include only retained bounded provider-visible content using a role/representation that cannot manufacture host-level messages or tool results. Existing policy, active objective and linked protocol evidence remain mandatory. No automatic loading or additional persistence, no ambient calls and no public SDK route. Actual memory/skill composition is later.

# Code map
src/yantra/context/{assembly.py,compiler.py,segments.py}; existing core Message provenance and lineage types. Prefer extending existing representations compatibly.

# Scope
Context files, focused context tests, and docs/architecture/context-compiler.md only. Leave engine, tools, skills, storage and approved spec untouched. No credentials, staging, commits, pushes or deployment.

# Red first
Test fake system labels in supplemental text, foreign owner and prohibited provenance rejection, stable digest changes for provenance, optional trimming before provider rendering, and baseline request identity for no optional content. Bound bytes/count before parsing/tokenization and use existing sanitization.

# Checks
Run context compiler, runtime and cache tests, Ruff lint/format and Pyright. Give exact results.

# Parity
Keep old standalone and runtime call shapes valid. Preserve all typed protocol rules when adding lower-trust data.

# Reply
Changed files, validation, limitations and concise LANE NOTES. Do not stage.
