# Persistence Transition Contract

Status: implemented as a pure contract (`yantra.storage.transitions`). No persistence backend is implemented or verified by this document.

## Purpose

The runtime needs one atomic commit that advances a run's state, appends its event and records a safe-boundary checkpoint. dream_build.md 12.1 requires that operation from one interchangeable `PersistencePort`; 12.3-12.4 define the relational boundary and the single-transaction rule; 13.1 defines what a checkpoint may contain.

This module fixes the request/response shape, the coherence rules and the idempotency semantics. Each durable adapter — memory, SQLite and the optional Prisma/PostgreSQL service — still implements the actual compare-and-set, uniqueness and rollback guarantees.

## Public surface

| Type | Role |
|---|---|
| `TransitionRequest` | One CAS-guarded transition: owner/tenant, session, run, expected and next version, current and next state, expected event sequence, ordered event, optional checkpoint, idempotency key. |
| `TransitionCheckpoint` | Opaque typed reference to a safe boundary: checkpoint ID, run, state version, event cursor, canonical digest and an optional scheme-prefixed `state_ref`. |
| `TransitionResult` | Committed outcome: run/session/owner, state, committed version, event sequence, checkpoint ID, request digest, replay flag, commit time. |
| `PersistenceCapabilities` | Negotiated guarantees and backend schema version. |
| `PersistenceTransitionPort` | Narrow async protocol with `capabilities()` and `transition(request)`. |
| `resolve_idempotent_replay` | Pure replay rule: identical canonical request returns the original result; any mismatch is a typed conflict. |
| `encode_transition_request` / `decode_transition_request` | Bounded canonical JSON for storage or transport. |

Existing `yantra.storage.base.Storage` method signatures are unchanged. An adapter opts into this contract by also implementing `PersistenceTransitionPort`; no `Storage` caller needs to change.

## Structural invariants

Construction fails closed. Malformed requests raise `pydantic.ValidationError`; an undocumented state edge raises `InvalidStateTransitionError`.

- `next_version == expected_version + 1`; version `0` is coherent only with `created`.
- The current state must be non-terminal and `current_state -> next_state` must exist in `yantra.core.states`. Terminal states never reopen.
- `event.session_id`, `event.run_id` and `event.sequence` must match the request's session, run and `expected_event_sequence`, so an event cannot be appended at the wrong cursor or under another run.
- A checkpoint, when present, must describe the boundary this commit produces: same run, `state_version == next_version`, `event_cursor == expected_event_sequence`.
- The checkpoint digest is exactly 64 lowercase hex characters. `state_ref` must be a scheme-prefixed opaque reference (for example `artifact:sha256:...`); absolute paths, whitespace and empty references are rejected. The contract never opens the reference.
- Models are frozen and forbid unknown fields, so a caller cannot attach an authorization flag or an extra payload key that an adapter might later trust.

`TransitionRequest.for_principal` fills the owner and tenant from an authenticated `Principal`, and `require_principal` rejects a request that claims a different owner. Owner and tenant are never derived from model output or resource metadata.

## Idempotency and digest

`request_digest` is a SHA-256 digest over the canonical encoding of the whole normalized request, including the idempotency key, event payload and checkpoint, under the versioned schema `yantra.persistence-transition.v1`.

- Equivalent requests (same values, independent object construction, different mapping insertion order) digest identically.
- Event timestamps are normalized to UTC for the digest, so the same instant digests identically regardless of the offset spelling.
- Any semantic change — event payload, states, versions, cursor, checkpoint, key — changes the digest.

`resolve_idempotent_replay(request, stored)` returns the stored result with `replayed=True` only when the key, digest, owner, session, run and committed version all agree. A stored result for another key raises `StorageConflictError`; a reused key with a different canonical request raises `IdempotencyConflictError`. A conflict is never a fresh commit.

## Capabilities and schema negotiation

`PersistenceCapabilities` reports `durable`, `atomic_transitions`, `durable_effect_journal`, `keyword_search`, `vector_search`, `distributed_leases` and `schema_version`. Every boolean defaults to `False`, so an adapter must opt in.

`require_transition_support()` raises `PersistenceCapabilityError` when `atomic_transitions` is false, and `PersistenceSchemaError` when the backend schema is below `MIN_SUPPORTED_BACKEND_SCHEMA_VERSION` (expired) or above `SUPPORTED_BACKEND_SCHEMA_VERSION` (unknown). Memory mode may report `atomic_transitions=True` with `durable=False`; the two are separate conditions because consequential external writes require a durable journal, not just an in-process lock.

## Recovery semantics

A checkpoint marks a safe boundary, not a stream snapshot. Recovery loads a committed checkpoint, revalidates definition, policy and owner, inspects unresolved external attempts and reconciles or marks the outcome unknown before resuming from observations with remaining budget. A terminal failed or unknown run is not reopened; a linked recovery run carries the evidence instead.

## Adapter obligations

Not enforced here; required of every durable adapter and its contract tests:

1. Validate the request against the authenticated principal and the stored owner/tenant.
2. Compare-and-set both `expected_version` and `current_state`; a stale caller gets a conflict, never last-write-wins.
3. Append the event at the next unique `(run_id, seq)` and reject a duplicate event ID.
4. Commit state, event, optional checkpoint and the request digest in one transaction; a partial commit is a failure.
5. Store the digest beside the idempotency key and apply `resolve_idempotent_replay`.
6. Map backend failures to typed errors; never acknowledge a commit before durability.
7. Keep backend schema migrations versioned so `capabilities()` reports an accurate `schema_version`.

## Known limitations

- This is a fixture-only domain contract. Real CAS, unique ordering, rollback and crash behaviour are unverified until each adapter is implemented and tested.
- The digest covers database-normalized values, not provider-specific encodings; adapters must not rewrite the request before digesting.
- Checkpoint content is opaque; the contract does not validate that a referenced state blob is complete or readable.
- No migration, backup or retention behaviour is specified here.

Wire requests must include an explicit schema version. State and event
counters use bounded integers compatible with SQLite and PostgreSQL.
