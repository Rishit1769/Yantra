# PostgreSQL effect settlement (transaction C)

Status: implemented for the one **first** effect attempt committed by
transaction B of the optional TypeScript/Prisma service. Not exposed over HTTP,
not wired to an executor and not a complete effect journal.
`durableEffectJournal` and `distributedLeases` remain `false` in
`PERSISTENCE_CAPABILITIES`.

## Purpose

Transaction B committed the exact outbound intent but proved nothing about the
external effect. Transaction C (dream_build.md 12.5, 13.4) is the receipt commit
after the external boundary:

1. Re-read the persisted B outbound intent and the durable host-owned evidence.
2. Recompute the canonical intent, evidence and receipt digests.
3. Store the minimal receipt, attempt/effect settlement, normalized observation,
   one ordered `effect.settled` event and the batch cursor/CAS in one
   transaction.

`accepted`, `confirmed`, `partial`, `failed` and `unknown` stay distinct.
Acceptance is provider acknowledgment, not completion. A crash after provider
acceptance but before C is reconciled from provider identity/idempotency or
human review; this unit performs no automatic retry.

## Seams

Both methods are host-owned: they are absent from the `PersistenceStore`
interface, the HTTP handler and the route table.

- `PrismaPersistenceStore.recordEffectEvidence(identity, input)` writes one
  write-once `effect_evidence` row between B and C. The store derives the
  canonical evidence digest itself; a caller supplies no digest and no trust
  flag. Evidence is refused unless the effect is `IN_PROGRESS`, the attempt is
  the current attempt with a non-null `dispatched_at` and a committed outbound
  intent, and `observed_at` lies between that intent's `created_at` and the
  database clock read after the locks.
- `PrismaPersistenceStore.settleEffectAttempt(identity, input)` commits C. It
  requires the same `TrustedEffectAuthority` as A and B and fails with
  `persistence_unavailable` (503) without it, before any query runs.

## Settlement rules (one SERIALIZABLE transaction)

Rows are locked in the same stable order as A and B: run, effect, attempt,
outbound intent, evidence, existing settlement. Only after the locks is the
database `clock_timestamp()` read and the host live policy version resampled.
The observation row is inserted only after every validation has passed, inside
the same transaction as the settlement and event.

Rejected fail-closed:

- run/effect/attempt/intent/evidence absent or outside the authenticated
  owner/tenant (`404`, indistinguishable from absent);
- effect not `IN_PROGRESS` at the settled attempt, attempt not the current
  attempt, attempt not `dispatched_at`-marked, or the presented claim digest not
  the stored `dispatch_claim_hash` (`409`);
- binding mismatch for `run_id`/`task_id` (`effect_denied`, 403);
- no committed outbound intent, a recomputed intent digest that does not match
  the stored `intent_digest`, or an intent for another invocation (`409`);
- no durable evidence row for this exact attempt/invocation, or evidence whose
  kind does not authorize the requested outcome (`409`);
- `settled_at` earlier than `observed_at`, or either instant ahead of the
  database clock (`effect_denied`, 403);
- `unknown` without a bounded `uncertaintyReason`, or a non-`unknown` outcome
  carrying one (validation, 400).

Exact replay: when a settlement row already exists for the attempt, C rebuilds
the stored receipt digest from the row plus the immutable evidence row and
compares it with the incoming request and receipt digests. It then requires the
one committed observation row to match that same evidence, trusted-executor and
uncertainty tuple; a missing or re-pointed observation is a fail-closed
`persistence_unavailable`. A byte-identical retry returns the committed result
with `replayed: true` and writes nothing, so the observation is never
duplicated. A different outcome, claim, receipt, continuation or evidence
digest for the same attempt is `409`.

## Cursor and continuation CAS

The optional `continuation` input mirrors the SQLite `BatchContinuation` rules:

- the continuation must belong to the settled effect's run;
- an existing `batch_continuation` row must carry the same response digest and
  the same proposal-digest list;
- `nextPosition` must be exactly the prior position plus one, and the proposal
  digest at the prior position must equal the settled effect's proposal digest;
- the update is a CAS on the prior `next_position`, so a stale cursor conflicts
  and the whole commit rolls back.

The cursor advances only when the effect's original policy binding is still the
live policy **and** the outcome is `accepted` or `confirmed`. A stale policy
freezes the cursor but never discards evidence that already occurred: the
receipt, observation and terminal effect state still commit. `partial`,
`failed` and `unknown` never advance the cursor, so no blind retry is implied.

## Schema

Migration `20261202050000_effect_settlement` is additive and the frozen
`20261202000000_init` migration is untouched. It adds:

- `effect_evidence` — one row per `(effect_id, attempt_number)`, owner/tenant
  scoped, with the derived digest and bounded references;
- `effect_settlement` — one row per `(effect_id, attempt_number)` with the
  receipt and request digests, event sequence, cursor and settled instant;
- `effect_observation` — one row per `(effect_id, attempt_number)` carrying the
  minimal normalized observation (evidence kind/digest, observed instant,
  provider reference, trusted-executor flag and uncertainty reason), matching
  the SQLite `effect_journal_observation` shape;
- `EffectEvidenceKind` enum.

## Verification

Offline contract checks always run. Row assertions require
`YANTRA_FIXTURE_POSTGRES_URL` and are exercised by
`scripts/verify-postgres-fixture.sh`, which starts a private disposable
PostgreSQL cluster, applies the committed migrations and runs the Node suite.
Coverage includes exact replay, distinct dispositions, missing intent, forged
evidence, foreign scope, stale cursor rollback, stale policy, late clock error
rollback, a forced post-observation event conflict (proving no observation or
cursor survives), competing settlements and write-once evidence.

`npm test` runs the Node test files serially (`--test-concurrency=1`). Each file
creates its own transaction-heavy fixture rows, and running several files at
once against one SERIALIZABLE database exhausts the bounded retry budget under
SSI conflicts, producing spurious `the write conflicted with a concurrent
commit` failures in otherwise single-flight scenarios. Contention is confined to
the explicit in-test concurrency cases (`Promise.allSettled`), which still
exercise real CAS races.

## Known limitations

- Only the first effect attempt is admitted; verified pre-dispatch-failure retry
  authority and later attempts remain separate work.
- No executor, provider reconciliation, HTTP route or capability promotion.
- Evidence is a bounded reference plus digests; protected payload storage and
  retrieval, session-wide event query and lifecycle negotiation are not part of
  this unit.
- Cursor advancement is only asserted for `accepted`/`confirmed`; reconciling an
  `unknown` outcome is future work.
