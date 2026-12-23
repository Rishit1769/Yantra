FORCE-Task: T-F08-artifact-verified-read
FORCE-Domain: artifact-persistence

# Goal
Correct reviewed artifact read revalidation. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and preserve scoped diff. Do not commit, push or deploy.

## Delta
Approved dream_build.md lines 1080–1103 and 2601–2616. Current post-read lineage decision uses the same ArtifactAccessContext.current/now even if epoch or expiry changed while reading. Require a local bounded trusted input sampler that can provide fresh current authority/time before and after byte reads. Preserve immutable requested purpose/destination/disclosure and pinned snapshot across the samples. If a required deletion-dependency state cannot be proven or was revoked during access, fail closed via an explicit trusted proof seam rather than assuming these dependencies never matter. Keep metadata recheck outside a retained SQLite snapshot so tombstoning remains observable. Document residual in-flight races precisely.

## Scope and checks
Existing read/byte files, verified-read tests and related docs only. Add regression for epoch advancing during bytes read, expiry during read, missing/revoked dependency evidence and same SQLite handle used inside a stale transaction. Keep current keys/scope and no premature byte exposure. Run focused artifact/lineage tests, Ruff and strict Pyright. Report exact checks and LANE NOTES.
