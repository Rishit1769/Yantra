FORCE-Task: T-F09-runtime-reconcile-sqlite-adapters
FORCE-Domain: effect-recovery

# Goal
In /Users/rishitsingh/Coding /Yantra, check Git and exact files first. Bind verified LocalHost recovery 8fa0401 to actual scoped SQLite lifecycle and bounded journal reads, spec 2644–2653.

# Decisions already made
Reuse existing SQLite pooled read machinery, _read_run_state and read_effect_recovery_evidence. Explicit LocalHost artifact root configuration may expose existing protected opt-in, default unchanged. Use explicit trusted bound recovery policy/current evidence inputs; no request-created trust or synthetic lifecycle. Actual public host entry needs positive real temporary SQLite and denial for closed/nondurable/wrong-scope/unavailable. Preserve earlier async freshness and checkpoint evidence. No recovery execution or networking.

# Code map
src/yantra/runtime/{host,checkpoint_runtime}.py, src/yantra/storage/{sqlite,sqlite_effects}.py and tests/unit/test_v1_host_recovery.py.

# Scope
Only the named runtime and SQLite adapter files, focused host tests and local host architecture doc. Another worker owns sqlite_restore*.py. Do not touch it. Never stage, commit, push, deploy or expose credentials. Preserve spec.

# Red first
Host-created real SQLite read ports admit the exact safe checkpoint without opening an independent/raw path. Scoped denial, missing authority and all previously verified recovery restrictions survive.

# Checks
Focused host/checkpoint/SQLite recovery tests, Ruff and Pyright.

# Parity
No migration or public capability drift; avoid calling other worker's code.

# Reply
Exact tests, limitations and LANE NOTES.
