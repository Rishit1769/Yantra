FORCE-Task: T-F04-context-runtime-assembly
FORCE-Domain: context-compiler

# Goal
At /Users/rishitsingh/Coding /Yantra inspect Git and runtime request path first. Integrate pure compiler b73a0ab into the normal local model-request boundary per approved lines 1678–1751.

# Decisions already made
Derive roles/provenance in the host from existing typed messages, current objective and trusted policy, never from text. Preserve exact tool call/result linkage and pending evidence, selective existing approved tool schemas, shared run/model bounds, provider fallback and checkpoint behavior. Refuse oversized mandatory context before provider call using current typed semantics. Prefer one narrow assembly helper, no duplicate engine or implicit retrieval/secret exposure. If a real upstream context window is unavailable, use existing bounded model metadata and fail closed for explicitly enabled mode rather than invent provider limits.

# Scope
Only src/yantra/context/*, src/yantra/runtime/engine.py, focused engine/context tests and context architecture docs. Memory and skill workers are disjoint; no stage, commit, push, deploy or credentials. Preserve spec.

# Red first
A normal runtime request enforces the compiler, and mandatory overflow results in zero provider calls without changing exact continued tool linkage.

# Checks
Focused context and runtime engine tests, Ruff and Pyright. Preserve existing callers and default policy.

# Parity
Do not add remote retrieval, migration or a new model-selection path.

# Reply
Exact verification, assumptions, limits and LANE NOTES.
