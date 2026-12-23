FORCE-Task: T-F06-restricted-worker
FORCE-Domain: workspace-execution

## Goal
Harden the fixed trusted handler subprocess lifecycle in /Users/rishitsingh/Coding /Yantra under approved §9.1–9.3 and §9.6.1. Read Git status and existing worker implementation/tests first.

## Decisions already made
Reuse current structured argv and fixed allowlisted handler, bounded IPC, clean environment and cancellation cleanup. Reject an unknown handler before process launch even if the lower boundary is called directly. Use a per-invocation private temporary cwd, clean it after child termination and report cleanup failure without implying stronger OS isolation. Keep comparison with platform verified isolation explicit. No command-string, new handler or shell path.

## Code map
src/yantra/tools/subprocess_boundary.py and _worker.py, execution.py for typed status, tests/unit/test_secure_tool_execution.py and related existing tests. Inspect actual names and signatures before editing. Keep established private spawn hooks used by tests compatible or update fixtures only as necessary.

## Scope
src/yantra/tools/subprocess_boundary.py, src/yantra/tools/execution.py and src/yantra/tools/executor.py only if a cleanup status is needed, tests/unit/test_v1_restricted_worker.py, docs/security/secure-tool-runtime.md. No user workspace I/O, subprocess beyond fixed named handlers, real networking, platform claim expansion, credentials, dependencies or unrelated changes. Preserve spec. No commit, push or deploy.

## Red first
Unknown handler never spawns, cwd is per-invocation and removed after success/timeout/cancellation, environment excludes synthetic secret variables, cleanup failure is explicitly reported. Use actual existing child in controlled temporary resources where supported.

## Checks
Focused and original worker tests, Ruff and strict source Pyright using uv.

## Parity
Report actual local platform only. Standalone restricted subprocess does not enforce untrusted code isolation.

## Reply
Concise checks and remaining boundaries, no real paths or data.
