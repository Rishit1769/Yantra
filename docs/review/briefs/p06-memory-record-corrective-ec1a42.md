FORCE-Task: T-F10-memory-record-policy
FORCE-Domain: retained-memory

# Goal
In /Users/rishitsingh/Coding /Yantra inspect exact worker draft and repair admission authority. Spec 2780–2861.

# Decisions already made
Current write admission trusts caller-provided consent and ignores declared retention policy version/ref; credential provenance can be relabelled ordinary. Ensure retention policy matches trusted principal policy ref/live version, no lowering provenance classification or extending source expiry, reject future timestamps. Explicit consent and broader-scope grants must be validated by a separately bound host authority over exact record/query (default absent refuses privileged case). No consent/grant bool in request can itself authorize. Preserve ordinary bounded owner-scoped keyword read semantics.

# Scope
Existing new memory files, memory tests and memory-engine docs only. Preserve other lanes/spec. No staging, commits, pushes, deploy, credentials or networking.

# Red first
Caller-constructed consent/grant cannot authorize; stale policy, downgraded credential provenance, and TTL beyond source fail. Exact host-authorized case passes.

# Checks
Focused pytest, Ruff and Pyright.

# Parity
No storage or implicit persistence.

# Reply
Actual checks, limitations, LANE NOTES.
