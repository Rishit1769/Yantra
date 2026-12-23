FORCE-Task: T-F04-context-selective-schema-exposure
FORCE-Domain: context-compiler

# Goal
Integrate deterministic selective complete schema disclosure into bounded local runtime requests. Repository /Users/rishitsingh/Coding /Yantra. Check Git and current relevant files first. Approved scope §§7.2/7.5, lines 1698–1709 and 1741–1753.

# Decisions already made
dcd51c2 established bounded runtime assembly. Today assembly marks all schemas mandatory. Distinguish host-designated required names from optional authorized schemas, preserve old standalone assembly callers' required default, rank optional schemas against trusted catalogue metadata and current objective, and preserve complete schemas and required tool protocol pairs. Reuse existing metadata and deterministic compiler ordering. Never expose a schema excluded by current policy. Keep tool dispatch authorization unchanged.

# Code map
src/yantra/context/assembly.py and compiler.py; runtime engine _generate_request/_assemble_context/_schemas and existing ToolDefinition metadata. Existing runtime context tests exercise real provider calls.

# Scope
Context assembly and minimal engine integration, focused context tests and docs/architecture/context-compiler.md. Do not change approved spec, tool dispatch, skills, memory or persistence. No staging, commits, pushes, deployment or credentials.

# Red first
Prove deterministic selection when optional schemas overflow, required schema fitting/failure before provider call, policy-denied exclusion, and preserving the required linked transcript. Use realistic bounded inputs and check provider arguments.

# Checks
Run context runtime and compiler tests, Ruff lint and format and Pyright. Report exact results.

# Parity
Explicit host configuration only. Keep the established no-context path and complete valid request schema representation.

# Reply
List exact changed files, tests and concise LANE NOTES. Leave unrelated changes untouched.
