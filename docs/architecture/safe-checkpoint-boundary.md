# Safe Checkpoint Boundary

dream_build.md 3.2, 12.4-12.5 and 13.1 require a checkpoint to describe an
exact committed transition, and recovery to load that checkpoint only after
verifying its owner, definition, policy, state, cursor, locator and retained
evidence. 13.1 fixes the safe boundary *between* steps: never mid-stream and
never with an unresolved external attempt.

`yantra.runtime.checkpoint_boundary` is the small host-only seam between the
canonical [`RetainedCheckpoint`](safe-checkpoint-recovery.md) metadata and the
existing [`PersistenceTransitionPort`](persistence-transition-contract.md)
commit. It adds no second encoding, no fallback path and no execution
authority.

Status: implemented and unit-tested (`tests/unit/test_v1_checkpoint_boundary.py`)
against the real in-memory and SQLite adapters. Engine wiring that decides
where runtime evidence is complete, message/history storage, checkpoints inside
the agent loop, and recovery dispatch are not part of this module.

## Public surface

```text
SafeCheckpointBoundary.from_host(host, reader=...)
SafeCheckpointBoundary.bind_transition(request, retained=..., facts=...) -> TransitionRequest
SafeCheckpointBoundary.commit(request, retained=..., facts=...)        -> TransitionResult
SafeCheckpointBoundary.reload(expectation)                            -> RetainedCheckpoint
```

- `SafeBoundaryExpectation` — the exact identity a caller expects to bind or
  reload: checkpoint, session, run, state, state version, event cursor, opaque
  `state_ref` and metadata digest.
- `SafeBoundaryFacts` — explicit facts the host reports about the candidate
  boundary. It has no field for message content, stream buffers, tool
  arguments, credentials or provider payloads.
- `ProtectedRetainedEvidenceReader` — injected trusted reader returning the
  canonical metadata bytes committed for one checkpoint at one locator.

The principal, storage port and evidence reader are fixed at construction and
are never accepted per operation. `from_host` binds the boundary to the host's
trusted principal and its principal-bound storage; both adapters already
provide the shared transition port and the committed-checkpoint lookup.

## Bind and commit

`bind_transition` is pure and evaluates in a fixed order:

1. the transition request binds the boundary's authenticated principal;
2. the retained metadata belongs to the same owner, tenant, session and run as
   the request;
3. retained state, committed state version and event cursor equal the
   transition's `next_state`, `next_version` and `expected_event_sequence`;
4. reported facts equal `SafeBoundaryExpectation.from_retained(retained)`,
   which requires a stable protected state locator — metadata without
   `state_ref` cannot be a resumable boundary;
5. the boundary facts are safe: protected state committed first, no pending
   external attempt, no open model stream;
6. the request did not already carry a checkpoint. An existing checkpoint is
   never replaced.

The attached `TransitionCheckpoint` copies `checkpoint_id`, `run_id`,
`state_version`, `event_cursor`, the metadata digest as `digest`, and the
locator as `state_ref`. The whole request is then re-validated through
`TransitionRequest`, so the existing structural, state-machine and checkpoint
invariants still apply and the request digest covers the attachment.

`commit` binds and then calls `PersistenceTransitionPort.transition`. The
adapter's single transaction covers the run-version compare-and-set, the
ordered event, the checkpoint row and the idempotency receipt. A conflicting or
refused commit therefore leaves no checkpoint and no event behind; the
compare-and-set is not weakened by attaching a checkpoint.

## Exact authorized reload

`reload` performs no write and grants no authority to execute:

1. the persisted row is read through the principal-bound
   `get_checkpoint(session_id, checkpoint_id)`; a missing, foreign or wrong
   session fails closed as the adapter's `RecordNotFoundError`;
2. the row must equal the expectation on checkpoint, run, state version, event
   cursor, locator and digest;
3. evidence is read through the injected trusted reader. Missing, unreadable,
   empty, non-text, non-object or non-canonical evidence is refused;
4. the canonical digest of the document must equal the persisted checkpoint
   digest, and the decoded `RetainedCheckpoint` must agree with it;
5. the decoded metadata must belong to the bound principal and match the
   expectation on checkpoint, session, run, state, version, cursor and
   locator.

A reload returns opaque retained metadata only. Recovery that would continue a
run stays in `yantra.runtime.recovery`, which always proposes a new linked run
and never reopens a prior execution.

## Failure modes

All errors derive from `CheckpointBoundaryError` (`StorageError`) with stable
codes:

| Error | Code | Meaning |
| --- | --- | --- |
| `CheckpointScopeDeniedError` | `checkpoint_scope_denied` | Request or metadata belongs to another principal, session, run or checkpoint. |
| `CheckpointBoundaryMismatchError` | `checkpoint_boundary_mismatch` | Identity, state, version, cursor, locator or digest disagrees with the exact transition. |
| `CheckpointEvidenceError` | `checkpoint_evidence_invalid` | Retained evidence is missing, malformed, corrupt or not canonical. |
| `CheckpointUnsafeBoundaryError` | `checkpoint_unsafe_boundary` | The boundary is in flight or partial, or has no stable locator. |

Cancellation is a `BaseException` and is not converted by the evidence reader
wrapper.

## Trust and safety notes

- Every input is a persisted fact or an explicit host observation; nothing is
  inferred from model output, prompt text, tool arguments or provider payloads.
- The metadata document is bounded canonical JSON; the digest check makes
  tampering and substitution detectable before any field is trusted.
- A checkpoint cannot describe a terminal state, and `SafeBoundaryFacts` cannot
  assert a mid-stream or unresolved-attempt boundary; such metadata fails
  validation rather than being recorded as a resume point.
- The reader is injected by the host, never reachable from model-facing tools
  or transport configuration, and must return metadata bytes only.
