# Local Checkpoint Runtime

dream_build.md 13.1 requires a safe boundary to capture immutable definition
refs, task/run state, approved observations, remaining reservations and the
event cursor, and 13.3.1 requires recovery to resume from a *committed*
checkpoint rather than a partial stream. This module is the opt-in local
composition that finally writes and reloads one such checkpoint at a settled
ordinary engine boundary.

`yantra.runtime.checkpoint_runtime` reuses three committed pieces: the
canonical [`RetainedCheckpoint`](safe-checkpoint-recovery.md) metadata, the
[`SafeCheckpointBoundary`](safe-checkpoint-boundary.md) refusal and reload
checks, and the ordered transition compare-and-set plus the principal-scoped
protected artifact store from
[`sqlite-artifact-writer`](sqlite-artifact-writer.md) and
[`artifact-verified-read`](artifact-verified-read.md). It adds no second
encoding, no fallback path and no execution authority.

Status: implemented and unit-tested
(`tests/unit/test_v1_checkpoint_runtime.py`) against a real temporary SQLite
host with a real protected artifact root. Full message/history storage,
observation replay, checkpoints at other boundaries, automatic recovery
dispatch and durable-effect checkpointing are not part of this unit.

## Public surface

```text
LocalCheckpointRuntime.from_host(host, store=..., retention=...) -> LocalCheckpointRuntime
LocalCheckpointRuntime.attach(request, observation=...)          -> TransitionRequest
LocalCheckpointRuntime.reload(session_id=..., run_id=..., checkpoint_id=..., expected_state=...)
                                                                 -> RetainedCheckpoint
LocalCheckpointRuntime.read_committed(session_id=..., run_id=..., checkpoint_id=...)
                                                                 -> (TransitionCheckpoint, RetainedCheckpoint)

LocalCheckpointStore.publish_metadata(retained, artifact_id=...)  -> str   # state_ref
LocalCheckpointStore.read_retained_metadata(checkpoint_id=..., state_ref=...) -> bytes
```

- `CheckpointRetention` — host-provided task identity, definition id/digest,
  policy ref/digest and authority epoch. Every field comes from host
  configuration or committed facts; none is reachable from model output, tool
  arguments or transport settings.
- `CheckpointBoundaryObservation` — the settled-boundary facts the engine
  reports: pending external attempts, whether a model stream is open, and the
  bounded remaining budget. It has no field for message content, stream
  buffers, tool arguments, credentials or provider payloads.

## Where the boundary is

`AgentExecutionEngine` commits one checkpoint per model turn, carried on the
existing `running -> waiting_for_model` transition (`model_waiting`). That
point is settled by construction: the previous tool batch has been recorded and
`effect_tracker.require_resolved()` has passed, the provider invocation has not
started, and this engine never opens a streaming response. The engine derives
the facts itself — `pending_external_attempts` is the tracker's state and
`model_stream_open` is always false because `ModelGateway.generate` returns one
awaited response — so no callback can declare an unsafe boundary safe.

The checkpoint rides an ordinary transition rather than a synthetic one: the
committed `state_version` and `event_cursor` are exactly the ones the
transition produces, which is what `SafeCheckpointBoundary` requires.

## Write path

1. `attach` checks the request scope against the trusted principal and refuses
   a non-settled observation or a terminal `next_state` **before writing
   anything**.
2. An opaque artifact UUID is chosen first and becomes `state_ref`
   (`artifact:<uuid>`). The canonical document is therefore encoded with its
   own locator, so the metadata digest never has to cover a document that
   contains itself.
3. The document is persisted through the host-bound, principal-scoped protected
   artifact writer. `publish_metadata` verifies the committed size and byte
   digest against the staged payload.
4. `SafeCheckpointBoundary.bind_transition` attaches the checkpoint to the
   request; the adapter's single transaction commits the run-version
   compare-and-set, the ordered event, the checkpoint row and the idempotency
   receipt.

The write is bounded by the run's absolute deadline. Once the opt-in runtime
has selected this boundary, the checkpoint is part of the same commit: a
refused attach, a failed protected write or an exhausted deadline fails closed
with a typed storage or deadline error, and the ordinary transition is **not**
committed on its own. A run without the opt-in never reaches the checkpoint
path, so its transitions commit exactly as before. A document whose attach was
refused before publication leaves no artifact; one whose commit was refused
after publication stays an unreferenced orphan that the ordinary artifact sweep
owns, and it never becomes loadable checkpoint evidence.

The remaining budget is retained only where the run actually measured it. A
budget the run does not enforce is `None` ("not retained"), and a token budget
whose spent usage is missing or incomplete is also `None`: the unmeasured
allowance is never claimed as remaining, so recovery cannot allocate against a
figure the run could not verify.

## Reload path

`reload` reads the committed row through the principal-bound
`get_checkpoint`, so a missing or foreign checkpoint fails closed with the
adapter's typed not-found error. The expectation is rebuilt from committed
facts (version, cursor, locator, digest) plus the caller's statement of the
boundary state, and `SafeCheckpointBoundary.reload` then:

1. resolves the locator to a protected artifact id;
2. reads the active, owner-scoped metadata row and takes a bounded read lease
   against that exact version;
3. reads the verified bytes and releases the lease under a bounded shield (a
   failed release leaves a lease that expires on its own);
4. re-canonicalizes the document, recomputes the digest and compares it with
   the committed digest;
5. re-validates scope, state, version, cursor and locator.

A missing, tombstoned, truncated or corrupted artifact raises
`CheckpointEvidenceError`; a mismatched expectation raises
`CheckpointBoundaryMismatchError`; a foreign checkpoint row is never returned
by the scoped lookup. The reload writes nothing and grants no execution
authority: reopening a prior run stays in
[`safe-checkpoint-recovery`](safe-checkpoint-recovery.md), which always
proposes a new linked run with its own allocation, and restore quarantine is
not released here.

## Opt-in and defaults

`AgentExecutionEngine(checkpoint_runtime=...)` is the only switch. Without it,
a host-backed run commits exactly the transitions it committed before: no
checkpoint rows, no artifact writes, no extra branches in the commit path. The
runtime must be bound to the same trusted principal **and** to the exact open
storage view the run commits through; a runtime composed for a different host
is a configuration error even when the principals match, because it would write
checkpoints the run can never reload.

## Verification

`tests/unit/test_v1_checkpoint_runtime.py` covers:

- a settled-boundary checkpoint that reloads after a full host/storage reopen
  with matching owner, digest, state version, event cursor and locator;
- an absent opt-in that produces no checkpoint row and no artifact;
- a runtime composed for a different host store with the same principal,
  refused before any model call or checkpoint/artifact write;
- an injected protected-evidence publication failure at the opted-in boundary,
  which fails closed with no ordinary state advance and no committed checkpoint;
- in-flight external attempts and open model streams refused before any write;
- unknown usage that cannot claim a positive retained token allowance;
- foreign-principal, tombstoned, corrupted and mismatched evidence refused;
- a reload that adds no rows and returns metadata with no observations,
  approvals or execution authority.

## Known limitations

- Only the `waiting_for_model` boundary is checkpointed. Tool-intermediate and
  approval boundaries are not.
- Observations, required evidence and approvals are never retained, so a
  checkpoint currently carries no resumable context; message/history storage is
  a separate unit.
- Exactly-once pruning of orphan artifacts after a refused commit is left to
  the artifact sweep; this module writes no cleanup record of its own.
- The reload takes the boundary state from the caller; the committed digest,
  not the caller, proves the state value.
- `read_committed` is the recovery-shaped read: it returns the committed row
  together with the verified retained document and derives the expected
  boundary state from the digest-covered metadata instead of the caller, because
  the live run has usually settled to a terminal state after the checkpoint was
  written. The boundary still re-reads the bytes and re-verifies digest, scope,
  locator, version and cursor, so nothing unverified reaches a recovery
  proposal. It is exposed through `LocalHost.compose_recovery`; see
  [journal snapshot to recovery admission](recovery-journal-admission.md).
