FORCE-Task: T-F08-state-contract
FORCE-Domain: persistence-transactions

## Goal
Define the typed persistence transition and safe-checkpoint contract in /Users/rishitsingh/Coding /Yantra. Read current Git, approved §12.1, §12.3–12.4 and §13.1, then existing State, Event, Principal and serialization types.

## Decisions already made
Use a narrow async capability/transition protocol. One CAS-guarded request binds authenticated owner/session/run, expected and next state versions, an ordered event and optional checkpoint plus idempotency key and canonical digest. Enforce structural coherence, terminal state semantics, bounded and versioned canonical payload encoding. Optional checkpoint storage remains an opaque typed reference where appropriate. Existing Storage method signatures stay compatible. No persistence backend implementation in this unit.

## Code map
src/yantra/storage/base.py and memory.py, src/yantra/core/states.py, events.py, serialization.py, identity.py. Use existing records where they fit rather than inventing a parallel state lifecycle. SQLite and Prisma workers use their own disjoint files.

## Scope
Only src/yantra/storage/transitions.py, tests/unit/test_v1_storage_transition_contract.py and docs/architecture/persistence-transition-contract.md. No backend, runtime state machine changes, DB access, deployment, optional dependencies or secrets. Preserve the approved spec. Do not commit or push.

## Red first
Reject inconsistent owner/run/session, invalid version increment/terminal transitions, invalid event sequence, wrong checkpoints and expired/unknown schema. Test deterministic digest for equivalent canonical requests, changed payload rejection semantics and capability modeling.

## Checks
Focused tests, Ruff and strict source Pyright with uv.

## Parity
Fixture-only domain tests. Actual CAS, unique ordering and rollback must be enforced in each durable adapter.

## Reply
List files, exact checks, reused contracts and downstream implementation obligations.
