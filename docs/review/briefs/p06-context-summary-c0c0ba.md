FORCE-Task: T-F04-summary-provenance
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra implement the bounded host-supplied derived-summary seam described in approved dream_build.md 1699–1748. Inspect Git and scoped files first. The compiler already accepts summaries as optional untrusted HostSupplement; bind expiry, confidence and original references on one additive adapter that feeds the existing path. Keep the existing legacy supplement shape and renderer behavior.

# Decisions
The host supplies one typed finite summary with its exact owner/tenant, revision, bounded ordered original message references, finite confidence in [0,1], UTC expiry and validated text. The trusted caller supplies a clock and current authorization binding for the exact summary and all original references; fail closed on expired, malformed, missing or cross-owner authorization before releasing a supplement. Use existing provenance/segment values, avoid rendering anything as trusted system policy, and preserve the full validated citation metadata on a host-side immutable record. No automatic generation, background work, external calls, durable writes, removal of source messages, effect evidence or edits to the runtime engine. Deterministic, bounded output and sanitized errors.

# Scope and checks
New context summary module and focused unit tests, context package exports if necessary, and docs/architecture/context-compiler.md. No unrelated changes or staging/commit. Prove a valid record composes through the existing host context path with optional untrusted text, and refuse stale, revoked, oversized, duplicate and foreign evidence. Check that existing context budget and mandatory tool-pair behavior is preserved. Run focused tests, Ruff lint/format and Pyright. Report exact outcomes and LANE NOTES.
