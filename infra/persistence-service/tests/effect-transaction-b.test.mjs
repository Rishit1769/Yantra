/**
 * Durable effect-journal transaction B over the optional PostgreSQL backend.
 *
 * Transaction A is committed first; transaction B binds that persisted claim by
 * its canonical digest and redeems it exactly once, committing outbound intent
 * and one ordered event. Every row assertion is skipped unless
 * YANTRA_FIXTURE_POSTGRES_URL points at a disposable, migrated database (the
 * same opt-in fixture as prisma-live.test.mjs). Payload, capability and
 * "no trusted authority" checks always run.
 *
 * These tests never call the store through HTTP and never exercise an executor:
 * transaction B ends at the durable outbound intent.
 */

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  EFFECT_AUTHORIZED_EVENT_TYPE,
  EFFECT_REDEEMED_EVENT_TYPE,
  MAX_EFFECT_ATTEMPTS,
  PERSISTENCE_CAPABILITIES,
  PrismaPersistenceStore,
  closePersistenceClient,
  createPersistenceClient,
  effectClaimDigest,
  effectOutboundIntentDigest,
  parseRedeemEffectClaim,
} from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const POLICY = "policy.v1";

function identityFor(subject = "fixture-worker-b") {
  return { subjectId: subject, ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
}

function authority(policyVersion = POLICY) {
  return { sample: () => ({ policyVersion }) };
}

async function readDbNow(client) {
  const rows = await client.$queryRaw`SELECT clock_timestamp() AS "now"`;
  return rows[0].now;
}

/** Build the exact transaction-A admission input used to mint a real claim. */
function admissionInput(source, identity, overrides = {}) {
  const { claim: claimOverride, claimHash, ...rest } = overrides;
  const base = source.dbNow ?? Date.now();
  const issuedAt = new Date(base - 2_000).toISOString();
  const expiresAt = new Date(base + 20_000).toISOString();
  const input = {
    effectId: source.effectId,
    runId: source.runId,
    taskId: source.taskId,
    executionId: source.executionId,
    approvalId: source.approvalId,
    proposalDigest: source.proposalDigest,
    target: source.target,
    operation: source.operation,
    policyVersion: POLICY,
    idempotencyRef: source.idempotencyRef,
    expectedVersion: 0,
    leaseId: source.leaseId,
    fencingVersion: 1,
    eventId: randomUUID(),
    ...rest,
    claim: {
      claimId: randomUUID(),
      dispatchClaimHash: "",
      issuedAt,
      expiresAt,
      ...claimOverride,
    },
  };
  input.claim.dispatchClaimHash =
    claimHash ??
    effectClaimDigest({
      claimId: input.claim.claimId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      effectId: input.effectId,
      runId: input.runId,
      taskId: input.taskId,
      executionId: input.executionId,
      invocationId: source.invocationId,
      approvalId: input.approvalId,
      attemptNumber: 1,
      proposalDigest: input.proposalDigest,
      policyVersion: input.policyVersion,
      target: input.target,
      operation: input.operation,
      accountRef: input.accountRef ?? null,
      idempotencyRef: input.idempotencyRef,
      leaseId: input.leaseId,
      fencingVersion: input.fencingVersion,
      workerId: identity.subjectId,
      issuedAt: input.claim.issuedAt,
      expiresAt: input.claim.expiresAt,
    });
  return input;
}

/** The exact transaction-B payload reconstructed from A's committed result. */
function redemptionInput(source, identity, authorized, overrides = {}) {
  const input = {
    effectId: source.effectId,
    runId: source.runId,
    taskId: source.taskId,
    executionId: source.executionId,
    invocationId: source.invocationId,
    approvalId: source.approvalId,
    attemptNumber: 1,
    proposalDigest: source.proposalDigest,
    policyVersion: POLICY,
    target: source.target,
    operation: source.operation,
    accountRef: source.accountRef ?? undefined,
    idempotencyRef: source.idempotencyRef,
    leaseId: source.leaseId,
    fencingVersion: 1,
    workerId: identity.subjectId,
    claim: {
      claimId: authorized.claimId,
      dispatchClaimHash: authorized.dispatchClaimHash,
      issuedAt: authorized.claimIssuedAt,
      expiresAt: authorized.claimExpiresAt,
    },
    eventId: randomUUID(),
    ...overrides,
  };
  return input;
}

/** Provision one owner-scoped run/task/TOOL invocation/execution/lease/approval. */
async function provisionWork(client, store, identity, options = {}) {
  const {
    taskStatus = "PENDING",
    runState,
    leaseExpiresInSeconds = 3_600,
    approvalExpiresInSeconds = 3_600,
    runDeadlineInSeconds,
    accountRef = null,
  } = options;
  const dbNow = await readDbNow(client);
  const sessionId = randomUUID();
  const runId = randomUUID();
  const taskId = randomUUID();
  const invocationId = randomUUID();
  const executionId = randomUUID();
  const approvalId = randomUUID();
  const leaseId = randomUUID();
  const proposalDigest = randomUUID().replaceAll("-", "").repeat(2);
  const target = "resource:calendar/primary";
  const operation = "calendar.create_event";

  await store.createSession(identity, { sessionId, retentionPolicy: "fixture" });
  await store.createRun(identity, {
    runId,
    sessionId,
    definitionVersion: "fixture.v1",
    ...(runDeadlineInSeconds === undefined
      ? {}
      : { deadline: new Date(dbNow.getTime() + runDeadlineInSeconds * 1_000).toISOString() }),
    event: {
      eventId: randomUUID(),
      sequence: 1,
      type: "run.created",
      occurredAt: new Date().toISOString(),
    },
  });
  if (runState !== undefined) {
    await client.run.update({
      where: { runId_ownerId_tenantId: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId } },
      data: { state: runState },
    });
  }
  await client.task.create({
    data: { taskId, runId, ownerId: identity.ownerId, tenantId: identity.tenantId, status: taskStatus },
  });
  await client.invocation.create({
    data: {
      invocationId,
      runId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      taskId,
      kind: "TOOL",
      requestDigest: "a".repeat(64),
    },
  });
  await client.toolExecution.create({
    data: {
      executionId,
      invocationId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      toolRef: "fixture.tool",
      accountRef,
      status: "PROPOSED",
    },
  });
  await client.workerLease.create({
    data: {
      leaseId,
      taskId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      workerId: identity.subjectId,
      fencingVersion: 1,
      expiresAt: new Date(dbNow.getTime() + leaseExpiresInSeconds * 1_000),
    },
  });
  await client.approval.create({
    data: {
      approvalId,
      executionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      proposalHash: proposalDigest,
      principalRef: identity.ownerId,
      expiresAt: new Date(dbNow.getTime() + approvalExpiresInSeconds * 1_000),
    },
  });
  return {
    sessionId,
    runId,
    taskId,
    invocationId,
    executionId,
    approvalId,
    leaseId,
    proposalDigest,
    target,
    operation,
    accountRef,
    dbNow: dbNow.getTime(),
  };
}

async function provisionEffect(client, identity, source) {
  const effectId = randomUUID();
  await client.effect.create({
    data: {
      effectId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      runId: source.runId,
      taskId: source.taskId,
      proposalDigest: source.proposalDigest,
      accountRef: source.accountRef,
      target: source.target,
      operation: source.operation,
      state: "PROPOSED",
      currentAttempt: 0,
      policyVersion: POLICY,
      idempotencyRef: `fixture:effect:${effectId}`,
    },
  });
  source.effectId = effectId;
  source.idempotencyRef = `fixture:effect:${effectId}`;
  return effectId;
}

/** Provision, admit through transaction A, and return B's exact input. */
async function authorize(client, store, identity, options = {}) {
  const source = await provisionWork(client, store, identity, options);
  await provisionEffect(client, identity, source);
  const admitted = admissionInput(source, identity, options.admission ?? {});
  const authorized = await store.authorizeEffectAttempt(identity, admitted);
  return {
    source,
    admitted,
    authorized,
    input: redemptionInput(source, identity, authorized, options.redemption ?? {}),
  };
}

async function counts(client, source) {
  return {
    attempts: await client.effectAttempt.count({ where: { effectId: source.effectId } }),
    intents: await client.effectOutboundIntent.count({ where: { effectId: source.effectId } }),
    redeemedEvents: await client.event.count({
      where: { runId: source.runId, type: EFFECT_REDEEMED_EVENT_TYPE },
    }),
    approvals: await client.approval.count({ where: { executionId: source.executionId } }),
  };
}

async function assertNothingRedeemed(client, source, input) {
  const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
  assert.equal(effect.state, "AUTHORIZED", "a failed redemption must not advance the effect");
  const attempt = await client.effectAttempt.findFirst({ where: { effectId: source.effectId } });
  assert.equal(attempt.dispatchedAt, null, "a failed redemption must not mark dispatch");
  assert.equal(
    await client.effectOutboundIntent.count({ where: { effectId: input.effectId } }),
    0,
    "a failed redemption must not persist outbound intent",
  );
  assert.equal(
    await client.event.count({ where: { runId: source.runId, type: EFFECT_REDEEMED_EVENT_TYPE } }),
    0,
    "a failed redemption must not append the redeemed event",
  );
}

// --------------------------------------------------------------------------
// Always-run contract checks (no database access)
// --------------------------------------------------------------------------

test("transaction B validates its trusted payload before any database access", () => {
  const identity = identityFor();
  const source = {
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    invocationId: randomUUID(),
    approvalId: randomUUID(),
    effectId: randomUUID(),
    proposalDigest: "b".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    idempotencyRef: "fixture:effect:1",
    leaseId: randomUUID(),
  };
  const authorized = {
    claimId: randomUUID(),
    dispatchClaimHash: "c".repeat(64),
    claimIssuedAt: new Date(Date.now() - 1_000).toISOString(),
    claimExpiresAt: new Date(Date.now() + 20_000).toISOString(),
  };
  const valid = redemptionInput(source, identity, authorized);
  assert.deepEqual(parseRedeemEffectClaim(valid), { ...valid, accountRef: undefined });
  assert.throws(() => parseRedeemEffectClaim({ ...valid, effectId: "not-a-uuid" }), { status: 400 });
  assert.throws(
    () => parseRedeemEffectClaim({ ...valid, proposalDigest: "B".repeat(64) }),
    { status: 400 },
  );
  assert.throws(() => parseRedeemEffectClaim({ ...valid, attemptNumber: 0 }), { status: 400 });
  assert.throws(
    () => parseRedeemEffectClaim({ ...valid, attemptNumber: MAX_EFFECT_ATTEMPTS + 1 }),
    { status: 400 },
  );
  assert.throws(() => parseRedeemEffectClaim({ ...valid, fencingVersion: 0 }), { status: 400 });
  assert.throws(() => parseRedeemEffectClaim({ ...valid, hidden: true }), { status: 400 });
  assert.throws(
    () => parseRedeemEffectClaim({ ...valid, claim: { ...valid.claim, extra: "x" } }),
    { status: 400 },
  );
  assert.throws(
    () => parseRedeemEffectClaim({ ...valid, claim: { ...valid.claim, expiresAt: "soon" } }),
    { status: 400 },
  );
});

test("the outbound-intent digest binds the exact attempt, destination and claim", () => {
  const intent = {
    effectId: randomUUID(),
    invocationId: randomUUID(),
    attemptNumber: 1,
    claimDigest: "d".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    idempotencyRef: "fixture:effect:1",
    createdAt: new Date().toISOString(),
  };
  const digest = effectOutboundIntentDigest(intent);
  assert.match(digest, /^[0-9a-f]{64}$/);
  for (const mutation of [
    { effectId: randomUUID() },
    { invocationId: randomUUID() },
    { attemptNumber: 2 },
    { claimDigest: "e".repeat(64) },
    { target: "resource:calendar/other" },
    { operation: "calendar.delete_event" },
    { idempotencyRef: "fixture:effect:2" },
    { createdAt: new Date(Date.now() + 1_000).toISOString() },
  ]) {
    assert.notEqual(effectOutboundIntentDigest({ ...intent, ...mutation }), digest, JSON.stringify(mutation));
  }
});

test("transaction B is unavailable without trusted authority and refuses later attempts", async () => {
  const identity = identityFor();
  const source = {
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    invocationId: randomUUID(),
    approvalId: randomUUID(),
    effectId: randomUUID(),
    proposalDigest: "f".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    idempotencyRef: "fixture:effect:3",
    leaseId: randomUUID(),
  };
  const authorized = {
    claimId: randomUUID(),
    dispatchClaimHash: "a".repeat(64),
    claimIssuedAt: new Date(Date.now() - 1_000).toISOString(),
    claimExpiresAt: new Date(Date.now() + 20_000).toISOString(),
  };
  const input = redemptionInput(source, identity, authorized);
  const unavailable = new PrismaPersistenceStore({});
  await assert.rejects(unavailable.redeemEffectClaim(identity, input), {
    status: 503,
    code: "persistence_unavailable",
  });
  const store = new PrismaPersistenceStore({}, authority());
  await assert.rejects(
    store.redeemEffectClaim(identity, { ...input, attemptNumber: 2 }),
    { status: 409 },
  );
});

test("effect-journal capabilities stay false until the full journal exists", () => {
  assert.equal(PERSISTENCE_CAPABILITIES.durableEffectJournal, false);
  assert.equal(PERSISTENCE_CAPABILITIES.distributedLeases, false);
});

test("serializable writes retry a typed driver conflict and sanitize exhaustion", async () => {
  const identity = identityFor();
  let attempts = 0;
  const store = new PrismaPersistenceStore({
    async $transaction() {
      attempts += 1;
      const error = new Error("driver detail", {
        cause: { kind: "TransactionWriteConflict" },
      });
      error.name = "DriverAdapterError";
      throw error;
    },
  });
  await assert.rejects(
    store.createRun(identity, {
      runId: randomUUID(),
      sessionId: randomUUID(),
      definitionVersion: "fixture.v1",
      event: { eventId: randomUUID(), sequence: 1, type: "run.created" },
    }),
    { status: 409, message: "the write conflicted with a concurrent commit" },
  );
  assert.equal(attempts, 3);
});

// --------------------------------------------------------------------------
// Live PostgreSQL checks (opt-in disposable fixture)
// --------------------------------------------------------------------------

test("transaction B redeems one exact claim and commits outbound intent", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source, authorized, input } = await authorize(client, store, identity);

    const result = await store.redeemEffectClaim(identity, input);

    assert.equal(result.effectState, "IN_PROGRESS");
    assert.equal(result.attemptNumber, 1);
    assert.equal(result.invocationId, source.invocationId);
    assert.equal(result.executionId, source.executionId);
    assert.equal(result.approvalId, source.approvalId);
    assert.equal(result.claimId, authorized.claimId);
    assert.equal(result.dispatchClaimHash, authorized.dispatchClaimHash);
    assert.equal(result.leaseId, source.leaseId);
    assert.equal(result.fencingVersion, 1);
    assert.equal(result.workerId, identity.subjectId);
    assert.equal(result.eventSequence, 3);
    assert.equal(result.eventId, input.eventId);
    assert.equal(result.outboundIntent.claimDigest, authorized.dispatchClaimHash);
    assert.equal(result.outboundIntent.attemptNumber, 1);
    assert.equal(result.outboundIntent.createdAt, result.dispatchedAt);
    assert.equal(
      result.outboundIntent.digest,
      effectOutboundIntentDigest(result.outboundIntent),
    );

    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
    const attempt = await client.effectAttempt.findFirst({ where: { effectId: source.effectId } });
    assert.ok(attempt.dispatchedAt instanceof Date);
    assert.equal(attempt.dispatchClaimHash, authorized.dispatchClaimHash);
    const intents = await client.effectOutboundIntent.findMany({
      where: { effectId: source.effectId },
    });
    assert.equal(intents.length, 1);
    assert.equal(intents[0].invocationId, source.invocationId);
    assert.equal(intents[0].claimDigest, authorized.dispatchClaimHash);
    assert.equal(intents[0].intentDigest, result.outboundIntent.digest);
    const events = await client.event.findMany({
      where: { runId: source.runId },
      orderBy: { sequence: "asc" },
    });
    assert.deepEqual(events.map(({ sequence }) => Number(sequence)), [1, 2, 3]);
    assert.equal(events[1].type, EFFECT_AUTHORIZED_EVENT_TYPE);
    assert.equal(events[2].type, EFFECT_REDEEMED_EVENT_TYPE);
    assert.equal(events[2].eventId, input.eventId);
    assert.equal(events[2].actor, identity.subjectId);

    // No executor, receipt or settlement happened here: the execution is still
    // pre-dispatch and the invocation has no outcome.
    const execution = await client.toolExecution.findUnique({
      where: {
        executionId_ownerId_tenantId: {
          executionId: source.executionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
    });
    assert.equal(execution.status, "PROPOSED");
    const invocation = await client.invocation.findUnique({ where: { invocationId: source.invocationId } });
    assert.equal(invocation.outcome, "PENDING");
    assert.equal(
      await client.executionReceipt.count({ where: { executionId: source.executionId } }),
      0,
    );

    // A second call cannot produce a second dispatch permit.
    const before = await counts(client, source);
    const approval = await client.approval.findUnique({ where: { approvalId: source.approvalId } });
    const consumedAt = approval.consumedAt.getTime();
    await assert.rejects(store.redeemEffectClaim(identity, input), { status: 409 });
    assert.deepEqual(await counts(client, source), before);
    assert.equal(
      (await client.approval.findUnique({ where: { approvalId: source.approvalId } })).consumedAt.getTime(),
      consumedAt,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction B refuses missing, forged and foreign claims", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const foreignOwner = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const foreignTenant = { ...identity, tenantId: randomUUID() };
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });

    // Absent A rows are indistinguishable from a foreign scope.
    let source = await provisionWork(client, store, identity);
    await provisionEffect(client, identity, source);
    const missingEffect = randomUUID();
    const missing = {
      ...redemptionInput(
        { ...source, effectId: missingEffect },
        identity,
        {
          claimId: randomUUID(),
          dispatchClaimHash: "0".repeat(64),
          claimIssuedAt: new Date(Date.now() - 1_000).toISOString(),
          claimExpiresAt: new Date(Date.now() + 20_000).toISOString(),
        },
      ),
      effectId: missingEffect,
    };
    await assert.rejects(store.redeemEffectClaim(identity, missing), { status: 404 });

    const admitted = await authorize(client, store, identity);
    source = admitted.source;
    const input = admitted.input;

    // Wrong owner or tenant sees no run at all.
    await assert.rejects(store.redeemEffectClaim(foreignOwner, input), { status: 404 });
    await assert.rejects(store.redeemEffectClaim(foreignTenant, input), { status: 404 });
    // Wrong worker is rejected before any query.
    await assert.rejects(
      store.redeemEffectClaim(identity, { ...input, workerId: "fixture-worker-other" }),
      { status: 403 },
    );

    for (const [overrides, status] of [
      [{ claim: { ...input.claim, claimId: randomUUID() } }, 403],
      [{ claim: { ...input.claim, dispatchClaimHash: "1".repeat(64) } }, 409],
      [{ claim: { ...input.claim, issuedAt: new Date(Date.now() + 60_000).toISOString() } }, 403],
      [{ claim: { ...input.claim, expiresAt: new Date(Date.now() - 1_000).toISOString() } }, 403],
      [{ proposalDigest: "2".repeat(64) }, 403],
      [{ target: "resource:calendar/other" }, 403],
      [{ operation: "calendar.delete_event" }, 403],
      [{ idempotencyRef: `fixture:effect:${randomUUID()}` }, 403],
      [{ policyVersion: "policy.stale" }, 403],
      [{ leaseId: randomUUID() }, 403],
      [{ fencingVersion: 2 }, 403],
      [{ invocationId: randomUUID() }, 409],
      [{ approvalId: randomUUID() }, 404],
      [{ executionId: randomUUID() }, 404],
    ]) {
      await assert.rejects(store.redeemEffectClaim(identity, { ...input, ...overrides }), { status });
      await assertNothingRedeemed(client, source, input);
    }

    // A stale live policy sample fails even when the asserted version matches.
    const staleStore = new PrismaPersistenceStore(client, authority("policy.v2"));
    await assert.rejects(staleStore.redeemEffectClaim(identity, input), { status: 403 });
    await assertNothingRedeemed(client, source, input);

    // An approval not consumed by A cannot be redeemed.
    await client.approval.update({
      where: { approvalId: source.approvalId },
      data: { consumedAt: null },
    });
    await assert.rejects(store.redeemEffectClaim(identity, input), { status: 403 });
    await assertNothingRedeemed(client, source, input);
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction B refuses superseded, revoked and stale fences", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });

    // A newer fencing generation supersedes the claim's fence.
    let admitted = await authorize(client, store, identity);
    await client.workerLease.create({
      data: {
        leaseId: randomUUID(),
        taskId: admitted.source.taskId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        workerId: identity.subjectId,
        fencingVersion: 2,
        expiresAt: new Date(admitted.source.dbNow + 3_600_000),
      },
    });
    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 403 });
    await assertNothingRedeemed(client, admitted.source, admitted.input);

    // A removed lease is a revoked fence.
    admitted = await authorize(client, store, identity);
    await client.workerLease.delete({ where: { leaseId: admitted.source.leaseId } });
    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 403 });
    await assertNothingRedeemed(client, admitted.source, admitted.input);

    // An expired lease is refused after the post-lock clock is read.
    admitted = await authorize(client, store, identity);
    await client.workerLease.update({
      where: { leaseId: admitted.source.leaseId },
      data: { expiresAt: new Date(admitted.source.dbNow - 1_000) },
    });
    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 403 });
    await assertNothingRedeemed(client, admitted.source, admitted.input);

    // A claim that expires while the redemption waits on the run row lock is
    // measured from the post-wait database clock, not from request arrival.
    const claimBase = (await readDbNow(client)).getTime();
    admitted = await authorize(client, store, identity, {
      admission: {
        claim: {
          issuedAt: new Date(claimBase - 2_000).toISOString(),
          expiresAt: new Date(claimBase + 2_500).toISOString(),
        },
      },
    });
    let releaseLock;
    const lockReady = new Promise((resolve) => {
      releaseLock = resolve;
    });
    const blocker = client.$transaction(
      async (tx) => {
        await tx.$queryRaw`
          SELECT "run_id" FROM "run"
          WHERE "run_id" = ${admitted.source.runId}::uuid
          FOR UPDATE
        `;
        releaseLock();
        await tx.$queryRaw`SELECT 1 AS "slept" FROM pg_sleep(3)`;
      },
      { timeout: 8_000 },
    );
    await lockReady;
    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 403 });
    await blocker;
    await assertNothingRedeemed(client, admitted.source, admitted.input);
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction B refuses terminal runs, terminal tasks and redeemed claims", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });

    // A terminal state reached after authorization still stops redemption.
    for (const kind of ["run", "task"]) {
      const admitted = await authorize(client, store, identity);
      if (kind === "run") {
        await client.run.update({
          where: {
            runId_ownerId_tenantId: {
              runId: admitted.source.runId,
              ownerId: identity.ownerId,
              tenantId: identity.tenantId,
            },
          },
          data: { state: "FAILED" },
        });
      } else {
        await client.task.update({
          where: {
            taskId_ownerId_tenantId: {
              taskId: admitted.source.taskId,
              ownerId: identity.ownerId,
              tenantId: identity.tenantId,
            },
          },
          data: { status: "COMPLETED" },
        });
      }
      await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 403 });
      await assertNothingRedeemed(client, admitted.source, admitted.input);
    }

    const admitted = await authorize(client, store, identity);
    await store.redeemEffectClaim(identity, admitted.input);
    const before = await counts(client, admitted.source);
    const approval = await client.approval.findUnique({
      where: { approvalId: admitted.source.approvalId },
    });
    const consumedAt = approval.consumedAt.getTime();
    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 409 });
    assert.deepEqual(await counts(client, admitted.source), before);
    assert.equal(
      (
        await client.approval.findUnique({
          where: { approvalId: admitted.source.approvalId },
        })
      ).consumedAt.getTime(),
      consumedAt,
    );
    assert.equal(before.attempts, 1);
    assert.equal(before.intents, 1);
    assert.equal(before.redeemedEvents, 1);
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction B admits exactly one of two concurrent redemptions", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const secondClient = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const secondStore = new PrismaPersistenceStore(secondClient, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const admitted = await authorize(client, store, identity);

    const outcomes = await Promise.allSettled([
      store.redeemEffectClaim(identity, admitted.input),
      secondStore.redeemEffectClaim(identity, admitted.input),
    ]);
    assert.equal(outcomes.filter(({ status }) => status === "fulfilled").length, 1);
    const rejected = outcomes.find(({ status }) => status === "rejected");
    assert.equal(rejected.reason.status, 409);

    const after = await counts(client, admitted.source);
    assert.equal(after.attempts, 1);
    assert.equal(after.intents, 1);
    assert.equal(after.redeemedEvents, 1);
    const effect = await client.effect.findUnique({ where: { effectId: admitted.source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
  } finally {
    await closePersistenceClient(client);
    await closePersistenceClient(secondClient);
  }
});

test("transaction B rolls back completely on a late write error", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const admitted = await authorize(client, store, identity);
    // Force the final event insert to fail after the attempt CAS and intent
    // insert have happened inside the transaction.
    await client.event.create({
      data: {
        eventId: admitted.input.eventId,
        runId: admitted.source.runId,
        sessionId: admitted.source.sessionId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        sequence: 3n,
        type: "fixture.pre-existing",
        schemaVersion: "1",
        occurredAt: new Date(),
        actor: null,
        payloadRef: null,
      },
    });

    await assert.rejects(store.redeemEffectClaim(identity, admitted.input), { status: 409 });

    await assertNothingRedeemed(client, admitted.source, admitted.input);
    const attempt = await client.effectAttempt.findFirst({
      where: { effectId: admitted.source.effectId },
    });
    assert.equal(attempt.dispatchedAt, null);
    assert.equal(
      await client.effectOutboundIntent.count({ where: { effectId: admitted.source.effectId } }),
      0,
    );
    assert.equal(
      await client.event.count({
        where: { runId: admitted.source.runId, type: EFFECT_REDEEMED_EVENT_TYPE },
      }),
      0,
    );
    assert.equal(await client.event.count({ where: { runId: admitted.source.runId } }), 3);
  } finally {
    await closePersistenceClient(client);
  }
});
