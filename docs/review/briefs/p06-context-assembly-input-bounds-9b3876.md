FORCE-Task: T-F04-context-assembly-input-bounds
FORCE-Domain: context-compiler

# Goal
Bound raw history, schema metadata and input representation work before expensive rendering and estimation at the normal context assembly entry. Repository /Users/rishitsingh/Coding /Yantra. Check Git and current files first. Approved §§7.2–7.5, lines 1698–1753.

# Decisions already made
a425fb3 selects complete authorized schemas; 2b3ea50 and 4089905 add host supplementary context. Compiler caps segments but assembly currently eagerly materializes raw message/schema inputs and tokenizes objective before that cap. Inspect existing typed message limits, then add cheap early appropriate count/byte guards and an explicit bounded history input shape, retaining mandatory recent objective, policy and linked tool groups. Prefer existing cap constants, deterministic behavior and clear typed failure for oversized mandatory/raw material. Preserve innocuous ordinary callers, canonical output and current trust invariants. Indexed persistent history adapter is separate.

# Code map
src/yantra/context/assembly.py _units/_render/_objective_tokens, segments.py, compiler MAX_SEGMENTS, existing schemas and tests. No provider or runtime API redesign.

# Scope
Context assembly source, focused tests and docs/architecture/context-compiler.md. Do not change SQLite/storage, tool registry, skill packages, credentials, approved spec, staging, commits, push or deployment.

# Red first
Show oversized raw input refuses without invoking estimator or rendering all records, invalid optional schema fails safely, and cap-edge complete linked protocol/required schema remains intact. Preserve policy denial behavior.

# Checks
Run focused context tests, Ruff lint/format and Pyright. Report exact results.

# Parity
Existing context-disabled runtime behavior and normal bounded request digests stay stable. No bulk input loading in this seam.

# Reply
Exact changed files, checks, limitations and concise LANE NOTES. Do not stage.
