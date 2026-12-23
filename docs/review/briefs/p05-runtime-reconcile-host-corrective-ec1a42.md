FORCE-Task: T-F09-runtime-reconcile-host
FORCE-Domain: effect-recovery

# Goal
In /Users/rishitsingh/Coding /Yantra, review the exact existing LocalHost draft and fix the trust boundary. Approved lines 2647–2653 and 2734–2735.

# Decisions already made
Deserializable LocalHostRecoveryRequest currently supplies current approvals and retained references, so it can fabricate missing evidence or replay a stale grant. Move these to a separate host-owned current evidence reader/authority composed once, bounded and exact scope checked. Keep existing fail-closed defaults and authorization revalidation; requests cannot assert availability or approval. Check host close or authority change across async reads; do not permit unbound lifecycle or journal injection through request. No automatic execution or replay. If no production concrete store composition exists, document explicit injection limitation.

# Scope
Existing modified runtime host/checkpoint files, host test and associated docs only. Preserve spec and other lanes. No stage, commit, network reconciliation, push, deploy or credentials.

# Red first
Fake request approvals/references are rejected at parse. Missing or stale current host evidence prevents continuation. Existing exact authority path remains tested.

# Checks
Focused host, journal, checkpoint tests and Ruff/Pyright.

# Parity
Keep old LocalHost callers and teardown behavior.

# Reply
Actual counts, precise limitations and LANE NOTES.
