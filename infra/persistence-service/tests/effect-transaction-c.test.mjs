/**
 * Durable effect-journal transaction C over the optional PostgreSQL backend.
 *
 * Transactions A and B are committed first, then one host-owned evidence row is
 * recorded, then transaction C settles the receipt, attempt/effect state,
 * normalized observation, one ordered event and the batch cursor in one atomic
 * commit. Row assertions are
 * skipped unless YANTRA_FIXTURE_POSTGRES_URL points at a disposable, migrated
 * database (the same opt-in fixture as prisma-live.test.mjs).
 *
 * These tests never call the store through HTTP, never mint a claim from an
 * executor and never perform an external call: transaction C starts from the
 * persisted B outbound intent and trusted evidence.
 */

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  EFFECT_AUTHORIZED_EVENT_TYPE,
  EFFECT_REDEEMED_EVENT_TYPE,
  EFFECT_SETTLED_EVENT_TYPE,
  PERSISTENCE_CAPABILITIES,
  PrismaPersistenceStore,
  createPersistenceClient,
  effectClaimDigest,
  effectSettlementReceiptDigest,
  effectSettlementRequestDigest,
  parseRecordEffectEvidence,
  parseSettleEffectAttempt,
} from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const POLICY = "policy.v1";

function identityFor(subject = "fixture-worker-c") {
  return { subjectId: subject, ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
}

function authority(policyVersion = POLICY) {
  return { sample: () => ({ policyVersion }) };
}

async function readDbNow(client) {
  const rows = await client.$queryRaw`SELECT clock_timestamp() AS "now"`;
  return rows[0].now;
}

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

function redemptionInput(source, identity, authorized, overrides = {}) {
  return {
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
}

async function provisionWork(client, store, identity) {
  const dbNow = await readDbNow(client);
  const sessionId = randomUUID();
  const runId = randomUUID();
  const taskId = randomUUID();
  const invocationId = randomUUID();
  const executionId = randomUUID();
  const approvalId = randomUUID();
  const leaseId = randomUUID();
  const proposalDigest = randomUUID().replaceAll("-", "").repeat(2);

  await store.createSession(identity, { sessionId, retentionPolicy: "fixture" });
  await store.createRun(identity, {
    runId,
    sessionId,
    definitionVersion: "fixture.v1",
    event: {
      eventId: randomUUID(),
      sequence: 1,
      type: "run.created",
      occurredAt: new Date().toISOString(),
    },
  });
  await client.task.create({
    data: { taskId, runId, ownerId: identity.ownerId, tenantId: identity.tenantId, status: "PENDING" },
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
      accountRef: null,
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
      expiresAt: new Date(dbNow.getTime() + 3_600_000),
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
      expiresAt: new Date(dbNow.getTime() + 3_600_000),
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
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    accountRef: null,
    dbNow: dbNow.getTime(),
  };
}

async function provisionEffect(client, identity, source) {
  const effectId = randomUUID();
  source.effectId = effectId;
  source.idempotencyRef = `fixture:effect:${effectId}`;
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
      idempotencyRef: source.idempotencyRef,
    },
  });
}

/** Provision, admit through A and redeem through B. */
async function redeem(client, store, identity) {
  const source = await provisionWork(client, store, identity);
  await provisionEffect(client, identity, source);
  const authorized = await store.authorizeEffectAttempt(
    identity,
    admissionInput(source, identity),
  );
  const input = redemptionInput(source, identity, authorized);
  const redeemed = await store.redeemEffectClaim(identity, input);
  source.redeemed = redeemed;
  return { source, authorized, redeemed };
}

/** Record host-owned evidence for the redeemed attempt and build C's input. */
async function evidenceAndSettlement(client, store, identity, source, options = {}) {
  const {
    kind = "provider_confirmed",
    providerReference,
    evidenceRef = "evidence:fixture/receipt-1",
    outcome = "confirmed",
    uncertaintyReason,
    continuation,
    settledAtOffsetMs = 0,
    claimDigest,
  } = options;
  const observedAt = await readDbNow(client);
  const evidence = await store.recordEffectEvidence(identity, {
    effectId: source.effectId,
    attemptNumber: 1,
    invocationId: source.invocationId,
    kind,
    evidenceRef,
    ...(providerReference === undefined ? {} : { providerReference }),
    observedAt: observedAt.toISOString(),
    recorderRef: "recorder:fixture-trusted-executor",
  });
  const settledAt = new Date(observedAt.getTime() + settledAtOffsetMs);
  const input = {
    effectId: source.effectId,
    runId: source.runId,
    taskId: source.taskId,
    attemptNumber: 1,
    invocationId: source.invocationId,
    claimDigest: claimDigest ?? source.redeemed.dispatchClaimHash,
    outcome,
    settledAt: settledAt.toISOString(),
    ...(uncertaintyReason === undefined ? {} : { uncertaintyReason }),
    ...(continuation === undefined ? {} : { continuation }),
    eventId: randomUUID(),
  };
  return { evidence, input };
}

function continuationFor(source, overrides = {}) {
  return {
    runId: source.runId,
    responseDigest: "c".repeat(64),
    proposalDigests: [source.proposalDigest, "d".repeat(64)],
    nextPosition: 1,
    ...overrides,
  };
}

async function settlementCounts(client, source) {
  return {
    settlements: await client.effectSettlement.count({ where: { effectId: source.effectId } }),
    evidence: await client.effectEvidence.count({ where: { effectId: source.effectId } }),
    observations: await client.effectObservation.count({ where: { effectId: source.effectId } }),
    settledEvents: await client.event.count({
      where: { runId: source.runId, type: EFFECT_SETTLED_EVENT_TYPE },
    }),
  };
}

// --------------------------------------------------------------------------
// Always-run contract checks (no database access)
// --------------------------------------------------------------------------

test("transaction C validates its trusted payload before any database access", () => {
  const source = {
    effectId: randomUUID(),
    runId: randomUUID(),
    taskId: randomUUID(),
    invocationId: randomUUID(),
  };
  const valid = {
    effectId: source.effectId,
    runId: source.runId,
    taskId: source.taskId,
    attemptNumber: 1,
    invocationId: source.invocationId,
    claimDigest: "a".repeat(64),
    outcome: "unknown",
    settledAt: new Date().toISOString(),
    uncertaintyReason: "receipt_not_recorded",
    eventId: randomUUID(),
  };
  assert.deepEqual(parseSettleEffectAttempt(valid), { ...valid, continuation: undefined });
  assert.throws(() => parseSettleEffectAttempt({ ...valid, uncertaintyReason: undefined }), {
    status: 400,
  });
  assert.throws(
    () => parseSettleEffectAttempt({ ...valid, outcome: "confirmed", uncertaintyReason: "receipt_not_recorded" }),
    { status: 400 },
  );
  assert.throws(() => parseSettleEffectAttempt({ ...valid, outcome: "maybe" }), { status: 400 });
  assert.throws(() => parseSettleEffectAttempt({ ...valid, attemptNumber: 0 }), { status: 400 });
  assert.throws(() => parseSettleEffectAttempt({ ...valid, claimDigest: "A".repeat(64) }), {
    status: 400,
  });
  assert.throws(() => parseSettleEffectAttempt({ ...valid, hidden: true }), { status: 400 });
  assert.throws(
    () =>
      parseSettleEffectAttempt({
        ...valid,
        continuation: {
          runId: source.runId,
          responseDigest: "b".repeat(64),
          proposalDigests: [],
          nextPosition: 1,
        },
      }),
    { status: 400 },
  );
  assert.throws(
    () =>
      parseSettleEffectAttempt({
        ...valid,
        continuation: {
          runId: source.runId,
          responseDigest: "b".repeat(64),
          proposalDigests: ["c".repeat(64)],
          nextPosition: 2,
        },
      }),
    { status: 400 },
  );
});

test("evidence parsing rejects unknown kinds and provider references on pre-dispatch proof", () => {
  const valid = {
    effectId: randomUUID(),
    attemptNumber: 1,
    invocationId: randomUUID(),
    kind: "provider_confirmed",
    evidenceRef: "evidence:fixture/1",
    observedAt: new Date().toISOString(),
    recorderRef: "recorder:fixture-trusted-executor",
  };
  assert.deepEqual(parseRecordEffectEvidence(valid), { ...valid, providerReference: undefined });
  assert.throws(() => parseRecordEffectEvidence({ ...valid, kind: "made_up" }), { status: 400 });
  assert.throws(() => parseRecordEffectEvidence({ ...valid, evidenceRef: "" }), { status: 400 });
  assert.throws(
    () =>
      parseRecordEffectEvidence({
        ...valid,
        kind: "pre_dispatch_failed",
        providerReference: "provider/message-1",
      }),
    { status: 400 },
  );
  assert.throws(
    () => parseRecordEffectEvidence({ ...valid, observedAt: "not-a-time" }),
    { status: 400 },
  );
});

test("settlement digests bind the receipt, claim and continuation", () => {
  const identity = identityFor();
  const base = {
    effectId: randomUUID(),
    invocationId: randomUUID(),
    attemptNumber: 1,
    claimDigest: "a".repeat(64),
    outcome: "confirmed",
    evidence: {
      kind: "provider_confirmed",
      evidenceDigest: "b".repeat(64),
      observedAt: new Date().toISOString(),
      providerReference: "provider/msg-1",
    },
    uncertaintyReason: null,
    settledAt: new Date().toISOString(),
  };
  const digest = effectSettlementReceiptDigest(base);
  assert.match(digest, /^[0-9a-f]{64}$/);
  for (const mutation of [
    { effectId: randomUUID() },
    { invocationId: randomUUID() },
    { attemptNumber: 2 },
    { claimDigest: "c".repeat(64) },
    { outcome: "partial" },
    { evidence: { ...base.evidence, kind: "provider_acknowledged" } },
    { evidence: { ...base.evidence, evidenceDigest: "d".repeat(64) } },
    { evidence: { ...base.evidence, observedAt: new Date(Date.now() + 1_000).toISOString() } },
    { settledAt: new Date(Date.now() + 1_000).toISOString() },
  ]) {
    assert.notEqual(effectSettlementReceiptDigest({ ...base, ...mutation }), digest, JSON.stringify(mutation));
  }

  const requestInput = {
    effectId: base.effectId,
    runId: randomUUID(),
    taskId: randomUUID(),
    attemptNumber: 1,
    invocationId: base.invocationId,
    claimDigest: base.claimDigest,
    outcome: "confirmed",
    settledAt: base.settledAt,
    eventId: randomUUID(),
  };
  const binding = {
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    accountRef: null,
    policyVersion: POLICY,
    idempotencyRef: "fixture:effect:1",
  };
  const requestDigest = effectSettlementRequestDigest(identity, requestInput, binding, digest);
  assert.notEqual(
    effectSettlementRequestDigest(identity, { ...requestInput, eventId: randomUUID() }, binding, digest),
    requestDigest,
  );
  assert.notEqual(
    effectSettlementRequestDigest(
      identity,
      {
        ...requestInput,
        continuation: {
          runId: requestInput.runId,
          responseDigest: "c".repeat(64),
          proposalDigests: ["d".repeat(64)],
          nextPosition: 1,
        },
      },
      binding,
      digest,
    ),
    requestDigest,
  );
});

test("transaction C is unavailable without trusted authority", async () => {
  const identity = identityFor();
  const input = {
    effectId: randomUUID(),
    runId: randomUUID(),
    taskId: randomUUID(),
    attemptNumber: 1,
    invocationId: randomUUID(),
    claimDigest: "a".repeat(64),
    outcome: "confirmed",
    settledAt: new Date().toISOString(),
    eventId: randomUUID(),
  };
  const unavailable = new PrismaPersistenceStore({});
  await assert.rejects(unavailable.settleEffectAttempt(identity, input), {
    status: 503,
    code: "persistence_unavailable",
  });
  await assert.rejects(unavailable.recordEffectEvidence(identity, {
    effectId: input.effectId,
    attemptNumber: 1,
    invocationId: input.invocationId,
    kind: "provider_confirmed",
    evidenceRef: "evidence:fixture/1",
    observedAt: new Date().toISOString(),
    recorderRef: "recorder:fixture-trusted-executor",
  }), {
    status: 503,
  });
});

test("effect-journal capabilities stay false until the full journal exists", () => {
  assert.equal(PERSISTENCE_CAPABILITIES.durableEffectJournal, false);
  assert.equal(PERSISTENCE_CAPABILITIES.distributedLeases, false);
});

// --------------------------------------------------------------------------
// Live PostgreSQL checks (opt-in disposable fixture)
// --------------------------------------------------------------------------

async function withFixture(operation) {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    return await operation(client);
  } finally {
    await client.$disconnect();
  }
}

test("transaction C settles exactly once and replays the committed receipt", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      continuation: continuationFor(source),
    });

    const settled = await store.settleEffectAttempt(identity, input);
    assert.equal(settled.effectState, "CONFIRMED");
    assert.equal(settled.outcome, "confirmed");
    assert.equal(settled.replayed, false);
    assert.equal(settled.eventSequence, 4);
    assert.equal(settled.cursor, 1);
    assert.equal(settled.evidence.kind, "provider_confirmed");
    assert.equal(settled.receiptDigest, effectSettlementReceiptDigest({
      effectId: settled.effectId,
      invocationId: settled.invocationId,
      attemptNumber: 1,
      claimDigest: input.claimDigest,
      outcome: "confirmed",
      evidence: settled.evidence,
      uncertaintyReason: null,
      settledAt: settled.settledAt,
    }));

    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "CONFIRMED");
    const attempt = await client.effectAttempt.findFirst({ where: { effectId: source.effectId } });
    assert.equal(attempt.outcome, "CONFIRMED");
    assert.equal(attempt.receiptRef, settled.evidence.evidenceDigest);
    const events = await client.event.findMany({
      where: { runId: source.runId },
      orderBy: { sequence: "asc" },
    });
    assert.deepEqual(events.map(({ sequence }) => Number(sequence)), [1, 2, 3, 4]);
    assert.equal(events[1].type, EFFECT_AUTHORIZED_EVENT_TYPE);
    assert.equal(events[2].type, EFFECT_REDEEMED_EVENT_TYPE);
    assert.equal(events[3].type, EFFECT_SETTLED_EVENT_TYPE);
    assert.equal(events[3].eventId, input.eventId);
    assert.equal(events[3].payloadRef, settled.receiptDigest);

    const continuation = await client.batchContinuation.findMany({ where: { runId: source.runId } });
    assert.equal(continuation.length, 1);
    assert.equal(continuation[0].nextPosition, 1);
    assert.deepEqual(continuation[0].proposalList, continuationFor(source).proposalDigests);

    const observations = await client.effectObservation.findMany({
      where: { effectId: source.effectId },
    });
    assert.equal(observations.length, 1);
    assert.equal(observations[0].attemptNumber, 1);
    assert.equal(observations[0].kind, "PROVIDER_CONFIRMED");
    assert.equal(observations[0].evidenceDigest, settled.evidence.evidenceDigest);
    assert.equal(observations[0].observedAt.toISOString(), settled.evidence.observedAt);
    assert.equal(observations[0].providerReference, settled.evidence.providerReference);
    assert.equal(observations[0].trustedExecutor, true);
    assert.equal(observations[0].uncertaintyReason, null);

    // A byte-identical retry returns the original result and commits nothing.
    const replay = await store.settleEffectAttempt(identity, input);
    assert.equal(replay.replayed, true);
    assert.equal(replay.receiptDigest, settled.receiptDigest);
    assert.equal(replay.eventSequence, settled.eventSequence);
    assert.equal(replay.cursor, settled.cursor);
    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 1, evidence: 1, observations: 1, settledEvents: 1 });

    // A different disposition for the same attempt is a conflict, not an update.
    await assert.rejects(
      store.settleEffectAttempt(identity, {
        ...input,
        outcome: "partial",
        eventId: randomUUID(),
      }),
      { status: 409 },
    );
    assert.deepEqual(await settlementCounts(client, source), {
      settlements: 1,
      evidence: 1,
      observations: 1,
      settledEvents: 1,
    });
  });
});

test("transaction C rejects forged authority, a missing intent and foreign scope", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);

    // No evidence row: the settlement cannot invent trust from the request.
    const noEvidence = {
      effectId: source.effectId,
      runId: source.runId,
      taskId: source.taskId,
      attemptNumber: 1,
      invocationId: source.invocationId,
      claimDigest: source.redeemed.dispatchClaimHash,
      outcome: "confirmed",
      settledAt: new Date().toISOString(),
      eventId: randomUUID(),
    };
    await assert.rejects(store.settleEffectAttempt(identity, noEvidence), { status: 409 });

    // Evidence that proves acknowledgment cannot authorize a confirmed receipt.
    const observedAt = await readDbNow(client);
    await store.recordEffectEvidence(identity, {
      effectId: source.effectId,
      attemptNumber: 1,
      invocationId: source.invocationId,
      kind: "provider_acknowledged",
      evidenceRef: "evidence:fixture/ack-1",
      observedAt: observedAt.toISOString(),
      recorderRef: "recorder:fixture-trusted-executor",
    });
    await assert.rejects(
      store.settleEffectAttempt(identity, {
        ...noEvidence,
        settledAt: new Date(observedAt.getTime() + 1).toISOString(),
      }),
      { status: 409 },
    );

    // A foreign owner/tenant sees the run as absent, never as denied detail.
    const foreign = identityFor("fixture-worker-c-other");
    await assert.rejects(store.settleEffectAttempt(foreign, noEvidence), { status: 404 });

    // A changed claim digest cannot settle the persisted attempt.
    await assert.rejects(
      store.settleEffectAttempt(identity, {
        ...noEvidence,
        claimDigest: "e".repeat(64),
        settledAt: new Date(observedAt.getTime() + 1).toISOString(),
      }),
      { status: 409 },
    );

    // Delete the persisted B outbound intent: C refuses and writes nothing.
    await client.effectOutboundIntent.deleteMany({ where: { effectId: source.effectId } });
    await assert.rejects(
      store.settleEffectAttempt(identity, {
        ...noEvidence,
        settledAt: new Date(observedAt.getTime() + 1).toISOString(),
      }),
      { status: 409 },
    );
    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 0, evidence: 1, observations: 0, settledEvents: 0 });
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
  });
});

test("unknown and stale-cursor settlements never advance the batch", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      kind: "dispatch_uncertain",
      outcome: "unknown",
      uncertaintyReason: "receipt_not_recorded",
      continuation: continuationFor(source),
    });

    const settled = await store.settleEffectAttempt(identity, input);
    assert.equal(settled.effectState, "UNKNOWN");
    assert.equal(settled.cursor, 0);
    assert.equal(settled.uncertaintyReason, "receipt_not_recorded");
    const observation = await client.effectObservation.findFirst({
      where: { effectId: source.effectId },
    });
    assert.equal(observation.kind, "DISPATCH_UNCERTAIN");
    assert.equal(observation.uncertaintyReason, "receipt_not_recorded");
    assert.equal(observation.trustedExecutor, true);
    assert.equal(
      await client.batchContinuation.count({ where: { runId: source.runId } }),
      0,
      "unknown outcomes never advance the batch cursor",
    );
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "UNKNOWN");
  });

  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      continuation: continuationFor(source, { nextPosition: 2 }),
    });
    // A cursor jump is a conflict and the whole commit rolls back.
    await assert.rejects(store.settleEffectAttempt(identity, input), { status: 409 });
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 0, evidence: 1, observations: 0, settledEvents: 0 });
    assert.equal(await client.batchContinuation.count({ where: { runId: source.runId } }), 0);
  });
});

test("stale policy commits the receipt but freezes the cursor", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      continuation: continuationFor(source),
    });

    const staleStore = new PrismaPersistenceStore(client, authority("policy.v2"));
    const settled = await staleStore.settleEffectAttempt(identity, input);
    assert.equal(settled.effectState, "CONFIRMED");
    assert.equal(settled.cursor, 0);
    assert.equal(await client.batchContinuation.count({ where: { runId: source.runId } }), 0);
    assert.equal(await client.effectObservation.count({ where: { effectId: source.effectId } }), 1);
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "CONFIRMED", "evidence commits even under a stale policy");
  });
});

test("late settlement errors roll the whole transaction back", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      settledAtOffsetMs: 120_000,
    });
    await assert.rejects(store.settleEffectAttempt(identity, input), { status: 403 });
    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 0, evidence: 1, observations: 0, settledEvents: 0 });
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
    const attempt = await client.effectAttempt.findFirst({ where: { effectId: source.effectId } });
    assert.equal(attempt.outcome, null);
  });
});

test("a forced event conflict after the observation write leaves no observation", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source, {
      continuation: continuationFor(source),
    });
    // The settlement transaction writes the observation before appending its
    // event. Reusing the requested event id forces that append to fail, so the
    // observation and the batch cursor must roll back with it.
    await client.event.create({
      data: {
        eventId: input.eventId,
        runId: source.runId,
        sessionId: source.sessionId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        sequence: 5n,
        type: "fixture.pre-existing",
        schemaVersion: "1",
        occurredAt: new Date(),
        actor: null,
        payloadRef: null,
      },
    });

    await assert.rejects(store.settleEffectAttempt(identity, input), { status: 409 });

    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 0, evidence: 1, observations: 0, settledEvents: 0 });
    assert.equal(await client.batchContinuation.count({ where: { runId: source.runId } }), 0);
    const effect = await client.effect.findUnique({ where: { effectId: source.effectId } });
    assert.equal(effect.state, "IN_PROGRESS");
    const attempt = await client.effectAttempt.findFirst({ where: { effectId: source.effectId } });
    assert.equal(attempt.outcome, null);
  });
});

test("competing settlements commit one result and one event", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    const { input } = await evidenceAndSettlement(client, store, identity, source);

    const results = await Promise.allSettled([
      store.settleEffectAttempt(identity, input),
      store.settleEffectAttempt(identity, input),
    ]);
    const fulfilled = results.filter((result) => result.status === "fulfilled");
    assert.equal(fulfilled.length, 2, JSON.stringify(results));
    assert.equal(fulfilled.filter((result) => result.value.replayed).length, 1);
    const counts = await settlementCounts(client, source);
    assert.deepEqual(counts, { settlements: 1, evidence: 1, observations: 1, settledEvents: 1 });
    const events = await client.event.findMany({ where: { runId: source.runId } });
    assert.equal(events.filter(({ type }) => type === EFFECT_SETTLED_EVENT_TYPE).length, 1);
  });
});

test("a second evidence row for one attempt is refused", { skip: !fixtureUrl }, async () => {
  await withFixture(async (client) => {
    const identity = identityFor();
    const store = new PrismaPersistenceStore(client, authority());
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const { source } = await redeem(client, store, identity);
    await evidenceAndSettlement(client, store, identity, source);
    const observedAt = await readDbNow(client);
    await assert.rejects(
      store.recordEffectEvidence(identity, {
        effectId: source.effectId,
        attemptNumber: 1,
        invocationId: source.invocationId,
        kind: "provider_confirmed",
        evidenceRef: "evidence:fixture/receipt-2",
        observedAt: observedAt.toISOString(),
        recorderRef: "recorder:fixture-trusted-executor",
      }),
      { status: 409 },
    );
  });
});
