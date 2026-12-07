# PostgreSQL effect authorization (transaction A)

Status: implemented for one pre-provisioned **first** effect attempt in the
optional TypeScript/Prisma service. It is not exposed over HTTP and is not a
complete effect journal. `durableEffectJournal` and `distributedLeases` remain
`false` in `PERSISTENCE_CAPABILITIES`.

## Purpose

Transaction A commits the authority for one consequential external action
before any network call (dream_build.md 12.4-12.5, 13.4):

1. Revalidate scope, exact proposal, current policy and freshness.
2. Consume exactly one approval, record the first attempt and a bounded
   single-use dispatch-claim hash, and append the authorization event.

The logical effect and its immutable tuple (run, task, proposal digest,
target, operation, account, policy version, idempotency reference) are
pre-provisioned with the admission intent. Transaction A never constructs an
effect from caller data; an absent exact scoped effect is refused. It
deliberately does **not** redeem the claim, dispatch, retry, settle a receipt or
serve a route. Those are separate units.

## Seam

`PrismaPersistenceStore.authorizeEffectAttempt(identity, input)` is a
host-owned method, intentionally absent from the `PersistenceStore` interface,
the HTTP handler and the route table. The store is constructed with an optional
`TrustedEffectAuthority` supplying only the live policy version:

```ts
new PrismaPersistenceStore(client, {
  sample: () => ({ policyVersion: livePolicyVersion() }),
});
```

Without it, every call fails with `persistence_unavailable` (503) before any
query runs. There is no caller-supplied clock or policy fallback, and the claim
is never accepted from a model, HTTP body, external callback or provider. Time
always comes from the database, never from the host or the caller.

## Admission rules (one SERIALIZABLE transaction)

Rows are locked in a stable order: run, task, tool execution/linked TOOL
invocation, pre-provisioned effect, latest worker lease, approval. Only after
every lock is held does the store read the database `clock_timestamp()` (the
same timing authority used by lease acquisition) and synchronously sample the
host live policy version.

Rejected fail-closed:

- run/task/execution/effect/approval absent or outside the authenticated
  owner/tenant (`404`, indistinguishable from absent);
- terminal run or task; run deadline passed (`effect_denied`, 403);
- execution not `PROPOSED`; task/invocation run or task mismatch; non-`TOOL`
  invocation (`409`); execution account not the exact authorized account
  (`effect_denied`, 403);
- stored effect not `PROPOSED`, or `current_attempt` not the expected version
  (`0`); a second attempt is not admitted by this unit (`409`); any immutable
  binding mismatch (run, task, target, operation, account, proposal digest,
  policy version, idempotency reference) (`effect_denied`, 403);
- stored or asserted policy version not the live sampled policy; stale stored
  effect policy (`effect_denied`, 403);
- lease not the latest fencing generation, wrong worker, or expired
  (`effect_denied`, 403);
- approval hash/principal mismatch or expired (`effect_denied`, 403), or
  already consumed (`409`);
- claim issued after the database clock, expired, longer than
  `MAX_EFFECT_CLAIM_SECONDS` (30 s), or outliving the lease, approval or run
  deadline (`effect_denied`, 403);
- recomputed `effectClaimDigest(binding)` not equal to the supplied
  `dispatchClaimHash` (`effect_denied`, 403).

## Committed by transaction A

- approval `consumed_at` set with an exact predicate (one consumption only);
- first `effect_attempt` row with `attempt_number = 1`, the execution's linked
  invocation ID and `dispatch_claim_hash`, `dispatched_at` left null;
- compare-and-set of the pre-provisioned effect from `PROPOSED` to `AUTHORIZED`
  with `current_attempt = 1` under an exact version/digest/policy predicate; no
  effect is inserted;
- one `effect.authorized` run event at the next sequence, actor = verified
  subject.

The single-use claim itself is returned to the trusted caller; only its
canonical hash is persisted. The digest covers the claim UUID, owner/tenant,
effect, run, task, execution, invocation, approval, attempt number, proposal
digest, policy version, target, operation, account, immutable idempotency
reference, lease ID, fencing version, worker and the claim lifetime.

## Failure semantics

Every rejection or forced failure rolls the transaction back: no approval is
consumed, no effect advances, no attempt/claim hash is recorded and no
authorization event is appended. A duplicate event ID, attempt invocation ID or
effect key surfaces as a conflict after the bounded retry, with the same
rollback. The returned result is never produced for a failed admission.

## Verification

Executed on this host from `infra/persistence-service`:

- `npm run check` — Prisma validate/generate, `tsc --noEmit`, schema and
  migration invariants, build and contract check passed (14 operations).
- `npm test` — 81 tests: 65 passed, 16 skipped. The 16 skipped tests are the
  live PostgreSQL cases (9 pre-existing, 7 new); no PostgreSQL instance or
  `YANTRA_FIXTURE_POSTGRES_URL` was available on this host, so the committed-row
  assertions (exactly-once consumption, CAS, concurrent claims, rollback) have
  **not** been executed against a real database. They run under
  `YANTRA_FIXTURE_POSTGRES_URL` against a disposable, migrated instance.

## Known limitations

- First attempt only; verified pre-dispatch-failure retry authority, claim
  redemption (transaction B), dispatch, settlement and recovery are separate.
- The approval schema carries no policy-version column, so the stored effect
  row and the asserted value are both checked against the live sample; an
  approval cannot independently prove a policy version beyond its exact
  proposal hash and execution binding.
- The exact effect row, including its immutable idempotency reference, must be
  pre-provisioned before admission. There is no creation path in this unit.
- No HTTP route, no Python client wiring, no live fixture executed here.
