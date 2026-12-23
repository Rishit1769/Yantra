FORCE-Task: T-F08-postgres-transition-port
FORCE-Domain: postgres-persistence

# Goal
Connect the shared scoped PersistenceTransitionPort to the optional Python PostgreSQL wire client. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and related files first. Do not commit, push or deploy.

## Decisions already made
2f28294 implements typed wire client and live CAS/replay. Approved spec dream_build.md lines 2236–2309, 2478–2489 and 2614–2625. Implement the small atomic transition port only in a new module. Preserve exact host principal, checkpoint/transition versions and event identity. Current service creates an admission event at sequence 1, whereas shared local requests may begin with first state event at 1. Do not silently shift cursors or fabricate a previous event; validate and document explicit run provisioning/boundary where necessary. Service stores typed event metadata plus a payload reference. Use a bounded trusted event-reference producer or equivalent verified storage seam so a changed canonical event payload cannot look like identical replay; refuse an unsupported shape if preserving it is impossible. Validate backend capability/schema and exact returned result before mapping it, and preserve unknown mutation outcomes. Do not claim full Storage, complete remote effect journal, or distributed leases.

## Scope and checks
Only new src/yantra/storage/postgres_transitions.py, tests/unit/test_v1_postgres_transition_port.py and docs/database/postgres-transition-port.md. No wire endpoint/engine/migration edits. Test typed happy path, wrong principal/version/cursor, remote reply mismatch, exact replay, changed payload digest, unavailable and no downgrade. Run focused tests, Ruff and strict Pyright. Report exact commands and concise LANE NOTES.
