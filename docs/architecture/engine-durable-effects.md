# Engine durable effect dispatch (trusted A/B/C seam)

Status: implemented and unit-tested on macOS against local controlled fixtures.
Windows is unverified. This is the scoped first unit that connects one explicitly configured, exactly approved
consequential tool path to the committed effect journal; provider-result
plumbing, retries and recovery remain pending.

See `dream_build.md` 1205–1225, 1838–1885, 2490–2509 and 2705–2737 and the
reviewed [durable effect coordinator](durable-effect-coordinator.md),
[authorization](sqlite-effect-authorization.md), [redemption](sqlite-effect-redemption.md)
and [settlement](sqlite-effect-settlement.md) contracts.

## Why this exists

The engine already resolved an exact proposal and could require approval, but it
deliberately denied any decision carrying `VERIFIED_DURABILITY` because there was
no durable dispatch claim or effect journal wired into the run loop. This unit
adds exactly one explicit host seam that can dispatch such an effect, and keeps
every other tool on the existing in-process and fixed-worker paths.

## Wiring

`AgentExecutionEngine` takes one optional constructor argument,
`durable_effect_dispatch: DurableEffectDispatch | None`, composed by the host and
never parsed from model-visible configuration.

The journal and live capability come only from the run's own
`LocalHost.effects`. A consequential call is denied with
`DURABILITY_UNAVAILABLE`, before approval, for `engine.run` without a host, for a
memory host, for a host opened without effect support, and for an engine without
the seam. The seam supplies:

- a trusted exact `binding(...)` (owner/tenant/run/task/account/policy/epoch);
- the trusted lease holder identity and host clock;
- `prepare(invocation)`, which returns a `PreparedEffectOperation` for one
  invocation. It receives a copy of the validated, approved arguments.

The prepared operation must repeat the tool name and version, approved target,
invocation ID, proposal digest and argument digest. Any difference refuses the
call before the journal is written.

When a call's exact decision carries `GrantCondition.VERIFIED_DURABILITY`:

1. The normal approval flow obtains a trusted `ApprovalDecision`. The in-memory
   approval store is not consumed; transaction A is the authoritative single-use
   consumption.
2. The registration, policy decision, raw and validated argument digests and
   approval expiry are rechecked before authorization, and again after B,
   immediately before the prepared executor is entered. A post-B mismatch never
   enters the executor and is recorded as unknown.
3. Capability sampling, lease provisioning and approval persistence are bounded
   by the run's absolute deadline.
4. The reviewed `DurableEffectCoordinator` runs A, B, the sealed executor and C.
   There is no fall-through to the direct executor.

## Outcomes and fail-closed rules

- A settled `accepted`/`confirmed` receipt returns
  `{"effect": "settled", "outcome": ...}`. Provider payloads never cross back.
- A missing seam or host support, withdrawn live capability, absent approval, or
  a mismatched binding or prepared operation returns `tool_effect_unavailable`
  without entering the executor.
- A proven before-B non-dispatch returns `tool_effect_not_dispatched`.
- Once B has been attempted, only a confirmed known settlement resolves the
  effect. Otherwise (unknown receipt, lost or failed confirmation, executor
  error, cooperative cancellation or deadline) the run is recorded terminally as
  `OUTCOME_UNKNOWN`, with termination reason `TOOL_FAILURE` and error code
  `tool_effect_uncertain`. No sibling tool call or model turn follows. This
  classification comes from trusted journal calls, never from a result payload.

## Verified by tests

`tests/unit/test_v1_engine_durable_effects.py` uses a real temporary SQLite host
with the measured emergency reserve and a fake trusted executor. It covers one
settled dispatch; unknown receipt, in-executor cancellation and in-executor
deadline each persisted as `OUTCOME_UNKNOWN`; denial without durable host
support; withdrawn capability; and mismatched binding, mismatched prepared
target and replaced registration with no executor call.

## Known limitations

- One consequential dispatch per run and task: the lease is provisioned with
  expected fence `0`, so a second one fails closed as `tool_effect_unavailable`.
- Cancelling the asyncio task that runs the engine (not the cooperative
  `CancellationToken`) propagates without a terminal run transition. The journal
  keeps the unresolved effect and recovery owns the run.
- `PRIVILEGED` effects remain denied.

## Deliberately out of scope

- Real provider clients, credentials, network calls, and provider-result
  inspection; the executor result here is bounded outcome evidence only.
- Retry authority provisioning, recovery runs, reconciliation and restore
  fencing.
- Changing host composition, the common SQLite adapter, checkpoint modules or
  the accepted specification.

## Conservative readings

- The run's existing absolute deadline bounds provisioning, A, B and the
  executor await; the coordinator's finite settlement allowance covers terminal
  C and any conservative unknown.
- The trusted host clock used for authorization evidence must match the
  journal's authority source; a mismatched clock fails closed inside A rather
  than back-dating the effect.
- Effect identity is minted fresh per dispatch in this unit. Retry identity,
  pre-dispatch retry grants and continuation remain separate, so a second
  dispatch is a new effect, never a replay of a consumed claim.
