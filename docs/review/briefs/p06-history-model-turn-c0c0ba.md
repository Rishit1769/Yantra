FORCE-Task: T-F04-runtime-history-window
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra feed one explicitly opted-in, scoped SQLite history window per model turn through the existing HostSupplementPort and bounded compiler. Check Git and relevant files first. Approved §§7.1–7.5 lines 1678–1753. Storage entry point is verified at 3d941bc.

# Design
Extend SupplementRequest additively with optional session_id; engine populates its actual run session, existing supplement consumers remain valid. Add a private host-composed adapter for a principal-bound storage view, exact same session and explicit exclusive cursor/limits. It must check owner/tenant/instance, request session and current trusted host selection authority before read or disclosure. Read one window only, no scanning, fallback or fetching further pages. Use an optional HISTORY supplement with untrusted provenance and bounded visible text. Keep the whole historic window indivisible as a single data record; do not reconstruct live tool calls, promote historic system/developer constraints, send arguments/observations that lack separate disclosure evidence, or forward provider metadata, raw IDs unrelated to citation, or private reasoning. For this slice allow only ordinary user/assistant text without tool protocol content and refuse a mixed/unsupported window as a unit. Active run's real protocol pairs, objective, policy, and budgeting remain unchanged. Existing caller/default behavior is unchanged when the explicit port is absent.

# Scope and checks
Only the new context/runtime adapter, supplement schema, minimal engine session wiring, scoped tests and context-compiler architecture doc. No memory, restore, storage changes, deployment, staging or commits. Prove normal engine sees only same-session bounded history after host admission, no read for foreign or missing proof, closes on revoked authority, refuses noneligible mixed windows and never promotes history to trusted role. Keep mandatory content and optional budget tests. Run focused tests, Ruff/format and Pyright. Include LANE NOTES.
