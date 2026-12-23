FORCE-Task: T-F04-runtime-history-window
FORCE-Domain: context-compiler

# Goal
Correct history model-turn draft in /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §7.1 provenance plus §§7.3–7.5; preserve the existing working draft's limited behavior.

# Issues
Authority now sees only the session/turn request before and after read, so it cannot authorize exact cursor/limits or check current visibility of selected records. Pass immutable exact session/cursor/bounds to the pre-read host authority, then pass the same selection and the finite ordered record IDs to post-read authority. Validate returned window and eligible text first; after final authority, do not await another callback or read. Keep any trusted clock read before final authority; do not pass raw content, metadata or provider extensions to the authority. Same owner/tenant/instance/session/purpose checks stay enforced. Avoid type-ignore by using the already-bound session ID for storage.

The constant source_ref/version makes different sessions and revisions share provenance. Emit compiled provenance that identifies the exact scoped history selection and bounded revision using stable deterministic references/digests under existing source grammars. Keep record/session identities out of model-facing text. Cap renderer bytes as it builds rather than after a large join. Reject oversize without truncating.

# Scope
Only the current scoped context/runtime draft, its tests and context-compiler docs. No new product behavior, unrelated files, spec edits, staging or commits. Require a test proving final authority sees exact references and can deny a revoked record, distinct sessions/windows have distinct provenance, and body remains untrusted. Focused pytest, Ruff/format and Pyright. Include LANE NOTES.
