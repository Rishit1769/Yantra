FORCE-Task: T-F08-memory-transitions
FORCE-Domain: persistence-transactions

## Goal
Implement ephemeral atomic state transitions for P05 in /Users/rishitsingh/Coding /Yantra. Read Git and approved §12.1, §12.4 and §13.1. HEAD 00b0401 includes transition contract.

## Decisions already made
Reuse existing in-memory owner-scoped views, single shared asyncio lock, state/event/version types and transitions.py. The same lock must apply owner checks, version comparison, state update, ordered event append, optional safe checkpoint and idempotency record. A retry with the same canonical request returns the committed response and changed digest fails. Memory has no durable journal or restart assurance. Legacy storage methods and ordering remain. Do not coordinate with or modify SQLite or Prisma workers' files.

## Code map
src/yantra/storage/memory.py, transitions.py, base.py and tests/unit/test_storage.py. Use normal principal-bound view fencing.

## Scope
Only src/yantra/storage/memory.py, tests/unit/test_v1_memory_transitions.py and docs/architecture/persistence-architecture.md. No persistence filesystem, live effects or runtime changes. Preserve approved spec. Do not commit, push or deploy.

## Red first
Concurrent writers from the same expected version have one winner, same key/digest replay has one event, conflicting digest fails, illegal/cross-owner transitions do not mutate state, and checkpoint/result state commit together.

## Checks
Focused and legacy storage pytest, Ruff, strict Pyright using uv.

## Parity
Ephemeral fixture proof only. Durable SQLite and optional service follow separately.

## Reply
Summarize affected files, checks and limitations.
