# SQLite effect authority provisioning (trusted approval and lease writes)

Status: implemented and tested on local SQLite fixture databases. Journal
migrations, the runtime trust source for retry authority, the runtime
approval/lease lifecycle and the database writer pool are not implemented.

This document describes the two trusted internal writers in
`yantra.storage.effect_sql` that persist the authority transactions A and B
consume:

- `persist_trusted_approval` — one host-bound approval grant.
- `provision_lease_fence` — one host lease fence insert or monotone rotation.

Both are host/boundary seams. They are not model tools, not CLI commands and
not transport endpoints, and neither mints retry authority. They complement
[transaction A](sqlite-effect-authorization.md) and the
[effect journal contracts](effect-journal-contract.md).

## Why these writers exist

The approved specification requires transaction A to revalidate the current
policy, scope, immutable proposal digest, deadline and live lease, and then
consume exactly one approval (`dream_build.md` 1199–1210, 2490–2509,
2710–2737). Prior to this unit the tests seeded `effect_journal_approval` and
`effect_journal_lease` with raw SQL, so nothing proved that a *real* trusted
approval or lease could be represented in the schema at all, or that a model
or transport could not fabricate one.

These writers close that gap without adding a public surface: they accept the
existing `ApprovalRequest`/`ApprovalDecision` types from
`yantra.tools.approvals` plus the existing `EffectBinding`/`LeaseFence` shapes,
and they persist only typed facts and canonical digests.

## Trusted approval grant

```python
persist_trusted_approval(
    connection,
    *,
    principal: Principal,
    request: ApprovalRequest,
    decision: ApprovalDecision,
    binding: EffectBinding,
    sample_authority: Callable[[], TrustedAuthority],
) -> TrustedApprovalGrant
```

The grant is refused unless every one of the following holds:

1. The authenticated `Principal` owns the effect binding (owner and tenant)
   and the `ApprovalRequest` carries a **complete** principal identity
   (`owner_id`, `tenant_id`, `instance_id`) that matches it exactly. A legacy
   request that omits the identity is refused; a model cannot present one.
2. The request belongs to the binding's run and carries an
   `ExactDispatchBinding`, whose principal, policy version and authority epoch
   equal the binding's. The request's tool name and argument digest equal the
   exact proposal's, and the proposal account equals the binding account.
3. The transient preview binds the actual invocation, the argument digest, the
   exact proposal digest and the deadline, and its effect class, resource,
   account, policy version and authority epoch equal the trusted proposal and
   binding.
4. The `ApprovalDecision` references the same `request_id`, has status
   `APPROVED`, repeats the request's `authorization_sha256`, names the actual
   `execution_id` (the same value as the invocation), carries a complete
   approver identity matching the request, and carries a `preview_sha256`
   equal to `approval_preview_digest(preview)`.
5. `sample_authority()` is called **after** `BEGIN IMMEDIATE`; the binding's
   policy version and authority epoch must equal the live values, and
   `request.expires_at` must still be in the future relative to the sampled
   clock.

Only then is one row inserted, with `state = GRANTED`, `version = 1`,
`effect_id = NULL`, `consumed_at = NULL` and the invocation pinned in
`invocation_id`. The row's primary key is the immutable `request_id`, so a
second call conflicts instead of re-granting. Transaction A advances the same
row to `CONSUMED` (`version = 2`) exactly once.

Persisted approval columns are limited to the owner/tenant, approval id,
version, state, expiry, run/task, proposal digest, policy version, authority
epoch, the pinned invocation, the argument and authorization digests, the
preview digest, the approver identity, and the provisioning time. The preview
(and therefore the rendered argument text) is never written.

### Transaction A invocation pin

Transaction A now refuses a first-attempt authorization whose invocation does
not equal the approval's pinned `invocation_id` (legacy fixture rows with a
`NULL` pin keep their previous behavior). Retries deliberately skip the pin:
a retry re-confirms the approval already consumed by attempt 1 and carries its
own fresh invocation identity.

## Lease fence provisioning and rotation

```python
provision_lease_fence(
    connection,
    *,
    principal: Principal,
    request: LeaseProvisioningRequest,
    sample_authority: Callable[[], TrustedAuthority],
) -> LeaseFence
```

`LeaseProvisioningRequest(binding, holder_id, expected_fence, expires_at)`
describes one insert or rotation. The function:

- requires the authenticated principal to own the binding's owner/tenant;
- samples the trusted clock, policy version and authority epoch under
  `BEGIN IMMEDIATE`, and requires the binding's policy/epoch to be live;
- requires `now < expires_at <= now + MAX_LEASE_LIFETIME` (15 minutes), so a
  caller cannot mint an effectively permanent fence;
- inserts fence `1` only when no row exists and `expected_fence == 0`;
- otherwise requires `expected_fence` to equal the persisted token and
  advances it by exactly one with an owner/run/tenant/fence CAS;
- allows a different holder to take over only once the persisted lease has
  expired; a live lease held by another host is refused;
- never reactivates an old token: the previous holder's fence no longer
  matches the persisted row, so transaction A denies it.

The returned `LeaseFence` is exactly what transaction A consumes.

## Schema

`EFFECT_JOURNAL_SCHEMA_VERSION` advances from 5 to 6. The change is additive:
`effect_journal_approval` gains `argument_sha256`, `authorization_sha256`,
`preview_sha256`, `approver_principal_id`, `approver_tenant_id`,
`approver_instance_id` and `provisioned_at`; `invocation_id` already existed and
is now populated at grant time. No existing column, constraint or table is
changed, and raw-SQL fixtures that omit the new columns continue to work.

`ensure_effect_journal_schema` still uses `CREATE TABLE IF NOT EXISTS`. A
database created at version 5 therefore needs a real migration (an additive
`ALTER TABLE`, or a rebuild) before these writers may insert; the migration
ledger remains an integration obligation and is not implemented here.

## Guarantees verified by tests

`tests/unit/test_v1_effect_authority_provisioning.py` proves:

- one genuine trusted approval and lease, provisioned without raw SQL, flow
  through transaction A: the lease comes back as `fence(1)` and the approval is
  consumed once with the actual invocation recorded;
- the persisted database bytes contain neither the preview text nor the preview
  consequences, while the argument, authorization and preview digests are
  stored;
- a decision with a different preview digest, a missing approver or execution
  identity, a denied status or a mismatched authorization digest is refused
  with no row written;
- a foreign principal/tenant, an expired deadline, a stale policy/epoch and an
  approval request for another run are refused with no row written;
- a consumed grant cannot be re-provisioned or reset to `GRANTED`;
- transaction A refuses an approval pinned to a different invocation and then
  succeeds with the pinned one;
- lease rotation is monotone and requires the current token; a stale expected
  token conflicts;
- a live lease cannot be stolen by another holder, an expired one can fail
  over with the next token, and the old holder's stale fence is then refused by
  transaction A;
- lease expiry must be live and within `MAX_LEASE_LIFETIME`, and owner-scope or
  stale-policy requests are refused before writing;
- provisioning never writes `effect_journal_retry_authority` (only transaction A
  persists an authenticated original grant, and only with the first
  authorization), and a retry with caller-supplied authority but no persisted
  original authority is denied;
- two connections racing to provision the same approval commit exactly once,
  and two racing rotations produce exactly one fence advance.

## Assumptions and conservative readings

- The approver identity is the authenticated principal's identity, matching
  `InMemoryApprovalStore.consume`, which compares the decision's approver
  identity with the stored request identity. A future multi-approver workflow
  would need its own contract change.
- `request_id` is the immutable single-use approval id consumed by transaction
  A. The spec calls it "pending approval ID"; the approval store already keys
  single consumption on this value.
- `MAX_LEASE_LIFETIME = 15 minutes` is a local design bound, not a spec value.
  It only caps how far ahead a caller may set an expiry.
- A different holder may take over an expired lease; this is the standard
  fencing failover and still requires the next token, so the dead holder cannot
  act with its old fence.
- The lease writer takes `EffectBinding` for scope and policy/epoch only; it
  does not require the effect to exist yet.

## Deliberately out of scope

- Journal migration tooling and the migration ledger (version 5 → 6).
- The runtime trust source that authenticates an original retry grant before
  transaction A persists it, and retry-authority provisioning outside the first
  authorization (for example re-issuing a budget for an effect already
  authorized without one). Transaction A otherwise continues to require the
  authority persisted with the original authorization.
- The runtime approval/lease lifecycle (who calls these writers, when, and how
  a suspended run resumes), and the single-writer integration.
- Rejection, expiry, revocation and release transitions of live rows beyond
  what transaction A/B already validate.
- Windows verification. Tests run on macOS with local temporary databases.

The effect binding itself must match the authenticated owner and tenant. The approved preview repeats the exact tool version and scope set, which the journal checks against the proposal before accepting the grant.
