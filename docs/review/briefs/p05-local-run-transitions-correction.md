FORCE-Task: T-F08-local-run-transitions
FORCE-Domain: runtime-host

# Goal
Correct the reviewed host-backed run durability and deadline behavior. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and preserve prior review changes. Do not commit, push or deploy.

## Delta
Approved dream_build.md lines 1328–1365, 1380–1393 and 2485–2489 require absolute monotonic run deadline, bounded cleanup and atomic confirmed transitions. The first diff starts the run timeout after ensure_session and lets every host storage await wait indefinitely for slots. Set the host-backed deadline before session acquisition and thread it through execution; bound session lookup/create and nonterminal transition waits by the same deadline. Terminal persistence needs a documented finite settlement allowance so timeout/cancellation can record an outcome under a bounded shield where safe. A timed-out commit may still finish on the writer, so return a typed storage uncertainty without attempting a second state transition from an unconfirmed version. Keep direct legacy engine behavior. Sanitize durable error code fields so provider-defined detail cannot leak or make persistence invalid. Add targeted deterministic tests for session and nonterminal/terminal stalled paths, no provider dispatch after deadline, and no false successful return after ambiguous commit.

## Scope and checks
Existing engine, transition event tests/docs from this task only. Use established timeout and cancellation patterns. Independently running lanes own SQLite and effect files; do not edit them. Run focused host/engine/serialization checks, Ruff, strict Pyright, and report exact commands/results plus concise LANE NOTES.
