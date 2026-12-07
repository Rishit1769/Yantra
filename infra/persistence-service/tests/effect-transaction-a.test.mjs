/**
 * Durable effect-journal transaction A over the optional PostgreSQL backend.
 *
 * Every assertion against committed rows is skipped unless
 * YANTRA_FIXTURE_POSTGRES_URL points at a disposable, migrated database (the
 * same opt-in fixture as prisma-live.test.mjs). The payload, capability and
 * "no trusted authority" checks always run.
 *
 * The store's effect-authority seam is host-owned: these tests construct it
 * explicitly, exactly as a trusted runtime would, and never through HTTP.
 */

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  EFFECT_AUTHORIZED_EVENT_TYPE,
  MAX_EFFECT_CLAIM_SECONDS,
  PERSISTENCE_CAPABILITIES,
  PrismaPersistenceStore,
  closePersistenceClient,
  createPersistenceClient,
  effectClaimDigest,
  parseAuthorizeEffectAttempt,
} from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const POLICY = "policy.v1";

function identityFor(subject = "fixture-worker-a") {
  return { subjectId: subject, ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
}

/** Host-owned live policy source used by every live test. Timing is the DB clock. */
function authority(policyVersion = POLICY) {
  return { sample: () => ({ policyVersion }) };
}

/** Read the disposable fixture's authoritative clock. */
async function readDbNow(client) {
  const rows = await client.$queryRaw`SELECT clock_timestamp() AS "now"`;
  return rows[0].now;
}

function admissionInput(source, identity, overrides = {}, reference = Date.now()) {
  const { claim: claimOverride, claimHash, ...rest } = overrides;
  const base = source.dbNow ?? reference;
  const issuedAt = new Date(base - 2_000).toISOString();
  const expiresAt = new Date(base + 20_000).toISOString();
  const input = {
    effectId: source.effectId ?? randomUUID(),
    runId: source.runId,
    taskId: source.taskId,
    executionId: source.executionId,
    approvalId: source.approvalId,
    proposalDigest: source.proposalDigest,
    target: source.target,
    operation: source.operation,
    policyVersion: POLICY,
    idempotencyRef: source.idempotencyRef ?? `fixture:effect:${randomUUID()}`,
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

/** Provision one owner-scoped run/task/TOOL invocation/execution/lease/approval. */
async function provisionWork(client, store, identity, options = {}) {
  const {
    executionStatus = "PROPOSED",
    invocationKind = "TOOL",
    taskStatus = "PENDING",
    runState,
    leaseExpiresInSeconds = 3_600,
    approvalExpiresInSeconds = 3_600,
    runDeadlineInSeconds,
    approvalConsumed = false,
    extraLease = false,
    accountRef = null,
    toolExecutionAccountRef = accountRef,
  } = options;
  const dbNow = await readDbNow(client);
  const approvalConsumedAt = approvalConsumed ? dbNow : null;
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
      kind: invocationKind,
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
      accountRef: toolExecutionAccountRef,
      status: executionStatus,
      ...(executionStatus === "DISPATCHED" ? { startedAt: new Date() } : {}),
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
  if (extraLease) {
    await client.workerLease.create({
      data: {
        leaseId: randomUUID(),
        taskId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        workerId: identity.subjectId,
        fencingVersion: 2,
        expiresAt: new Date(dbNow.getTime() + leaseExpiresInSeconds * 1_000),
      },
    });
  }
  await client.approval.create({
    data: {
      approvalId,
      executionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      proposalHash: proposalDigest,
      principalRef: identity.ownerId,
      expiresAt: new Date(dbNow.getTime() + approvalExpiresInSeconds * 1_000),
      consumedAt: approvalConsumedAt,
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
    approvalConsumedAt,
  };
}

async function provisionEffect(client, identity, source, overrides = {}) {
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
      ...overrides,
    },
  });
  return effectId;
}

async function countRows(client, identity) {
  return {
    effects: await client.effect.count({ where: { ownerId: identity.ownerId, tenantId: identity.tenantId } }),
    attempts: await client.effectAttempt.count({
      where: { ownerId: identity.ownerId, tenantId: identity.tenantId },
    }),
  };
}

async function assertNothingCommitted(client, identity, source, input) {
  const approval = await client.approval.findUnique({ where: { approvalId: source.approvalId } });
  assert.deepEqual(
    approval.consumedAt,
    source.approvalConsumedAt,
    "a failed admission must preserve the approval's consumption state",
  );
  // A new effect must not exist; a pre-provisioned effect must not advance.
  const effect = await client.effect.findUnique({ where: { effectId: input.effectId } });
  if (effect !== null) {
    assert.equal(effect.state, "PROPOSED", "a failed admission must not advance the effect");
  }
  assert.equal(
    await client.effectAttempt.count({ where: { effectId: input.effectId } }),
    0,
    "a failed admission must not record an attempt or claim",
  );
  assert.equal(
    await client.event.count({ where: { runId: source.runId, type: EFFECT_AUTHORIZED_EVENT_TYPE } }),
    0,
    "a failed admission must not append the authorization event",
  );
}

// --------------------------------------------------------------------------
// Always-run contract checks (no database access)
// --------------------------------------------------------------------------

test("transaction A validates the trusted payload before any database access", () => {
  const identity = identityFor();
  const source = {
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    approvalId: randomUUID(),
    proposalDigest: "b".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    invocationId: randomUUID(),
    leaseId: randomUUID(),
  };
  const valid = admissionInput(source, identity);
  assert.deepEqual(parseAuthorizeEffectAttempt(valid), { ...valid, accountRef: undefined });
  assert.throws(() => parseAuthorizeEffectAttempt({ ...valid, runId: "not-a-uuid" }), { status: 400 });
  assert.throws(
    () => parseAuthorizeEffectAttempt({ ...valid, proposalDigest: "B".repeat(64) }),
    { status: 400 },
  );
  assert.throws(() => parseAuthorizeEffectAttempt({ ...valid, expectedVersion: -1 }), { status: 400 });
  assert.throws(() => parseAuthorizeEffectAttempt({ ...valid, fencingVersion: 0 }), { status: 400 });
  assert.throws(() => parseAuthorizeEffectAttempt({ ...valid, hidden: true }), { status: 400 });
  assert.throws(
    () => parseAuthorizeEffectAttempt({ ...valid, claim: { ...valid.claim, extra: "x" } }),
    { status: 400 },
  );
  assert.throws(
    () => parseAuthorizeEffectAttempt({ ...valid, claim: { ...valid.claim, expiresAt: "soon" } }),
    { status: 400 },
  );
});

test("transaction A is explicitly unavailable without trusted host authority", async () => {
  const identity = identityFor();
  const source = {
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    approvalId: randomUUID(),
    proposalDigest: "c".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    invocationId: randomUUID(),
    leaseId: randomUUID(),
  };
  // The client is never touched: authority is checked before any query.
  const store = new PrismaPersistenceStore({});
  const input = admissionInput(source, identity);
  await assert.rejects(store.authorizeEffectAttempt(identity, input), {
    status: 503,
    code: "persistence_unavailable",
  });
});

test("transaction A refuses a non-first attempt before touching the database", async () => {
  const identity = identityFor();
  const source = {
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    approvalId: randomUUID(),
    proposalDigest: "d".repeat(64),
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    invocationId: randomUUID(),
    leaseId: randomUUID(),
  };
  const store = new PrismaPersistenceStore({}, authority());
  await assert.rejects(
    store.authorizeEffectAttempt(identity, admissionInput(source, identity, { expectedVersion: 1 })),
    { status: 409 },
  );
});

test("the claim digest binds the exact scope, fence, policy, attempt and lifetime", () => {
  const identity = identityFor();
  const binding = {
    claimId: randomUUID(),
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    effectId: randomUUID(),
    runId: randomUUID(),
    taskId: randomUUID(),
    executionId: randomUUID(),
    invocationId: randomUUID(),
    approvalId: randomUUID(),
    attemptNumber: 1,
    proposalDigest: "e".repeat(64),
    policyVersion: POLICY,
    target: "resource:calendar/primary",
    operation: "calendar.create_event",
    accountRef: null,
    idempotencyRef: `fixture:effect:${randomUUID()}`,
    leaseId: randomUUID(),
    fencingVersion: 1,
    workerId: identity.subjectId,
    issuedAt: new Date(Date.now() - 1_000).toISOString(),
    expiresAt: new Date(Date.now() + 20_000).toISOString(),
  };
  const digest = effectClaimDigest(binding);
  assert.match(digest, /^[0-9a-f]{64}$/);
  for (const mutation of [
    { claimId: randomUUID() },
    { tenantId: randomUUID() },
    { executionId: randomUUID() },
    { invocationId: randomUUID() },
    { approvalId: randomUUID() },
    { attemptNumber: 2 },
    { proposalDigest: "f".repeat(64) },
    { policyVersion: "policy.v2" },
    { target: "resource:calendar/other" },
    { accountRef: "account:other" },
    { idempotencyRef: `fixture:effect:${randomUUID()}` },
    { fencingVersion: 2 },
    { workerId: "fixture-worker-b" },
    { expiresAt: new Date(Date.now() + 21_000).toISOString() },
  ]) {
    assert.notEqual(effectClaimDigest({ ...binding, ...mutation }), digest, JSON.stringify(mutation));
  }
});

test("effect-journal capabilities stay false until the full journal exists", () => {
  assert.equal(PERSISTENCE_CAPABILITIES.durableEffectJournal, false);
  assert.equal(PERSISTENCE_CAPABILITIES.distributedLeases, false);
});

// --------------------------------------------------------------------------
// Live PostgreSQL checks (opt-in disposable fixture)
// --------------------------------------------------------------------------

test("transaction A authorizes one first attempt for a pre-provisioned effect", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const source = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, source);
    source.effectId = effectId;
    source.idempotencyRef = `fixture:effect:${effectId}`;
    const input = admissionInput(source, identity);

    const result = await store.authorizeEffectAttempt(identity, input);
    assert.equal(result.effectState, "AUTHORIZED");
    assert.equal(result.attemptNumber, 1);
    assert.equal(result.invocationId, source.invocationId);
    assert.equal(result.dispatchClaimHash, input.claim.dispatchClaimHash);
    assert.equal(result.claimId, input.claim.claimId);
    assert.equal(result.eventSequence, 2);
    assert.equal(result.eventId, input.eventId);
    assert.equal(result.committedVersion, 1);
    assert.equal(result.workerId, identity.subjectId);

    const approval = await client.approval.findUnique({ where: { approvalId: source.approvalId } });
    assert.ok(approval.consumedAt instanceof Date);
    const effect = await client.effect.findUnique({ where: { effectId: input.effectId } });
    assert.equal(effect.state, "AUTHORIZED");
    assert.equal(effect.currentAttempt, 1);
    assert.equal(effect.proposalDigest, source.proposalDigest);
    const attempts = await client.effectAttempt.findMany({ where: { effectId: input.effectId } });
    assert.equal(attempts.length, 1);
    assert.equal(attempts[0].invocationId, source.invocationId);
    assert.equal(attempts[0].dispatchClaimHash, input.claim.dispatchClaimHash);
    assert.equal(attempts[0].dispatchedAt, null, "transaction A must not mark dispatch");
    const events = await client.event.findMany({
      where: { runId: source.runId },
      orderBy: { sequence: "asc" },
    });
    assert.deepEqual(events.map(({ sequence }) => Number(sequence)), [1, 2]);
    assert.equal(events[1].type, EFFECT_AUTHORIZED_EVENT_TYPE);
    assert.equal(events[1].eventId, input.eventId);
    assert.equal(events[1].actor, identity.subjectId);

    // A second attempt for the same effect can never replay the approval.
    await assert.rejects(
      store.authorizeEffectAttempt(identity, admissionInput(source, identity, { effectId: input.effectId })),
      { status: 409 },
    );
    assert.equal(await client.effectAttempt.count({ where: { effectId: input.effectId } }), 1);
    const approvals = await client.approval.findMany({
      where: { executionId: source.executionId },
    });
    assert.equal(approvals.length, 1);
    assert.ok(approvals[0].consumedAt instanceof Date);
    assert.equal(
      await client.event.count({ where: { runId: source.runId, type: EFFECT_AUTHORIZED_EVENT_TYPE } }),
      1,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction A advances a pre-provisioned effect with exact CAS", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const source = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, source);
    source.effectId = effectId;
    source.idempotencyRef = `fixture:effect:${effectId}`;

    const result = await store.authorizeEffectAttempt(identity, admissionInput(source, identity));
    assert.equal(result.effectId, effectId);
    const effect = await client.effect.findUnique({ where: { effectId } });
    assert.equal(effect.state, "AUTHORIZED");
    assert.equal(effect.currentAttempt, 1);

    // A pre-provisioned effect whose immutable binding differs is refused.
    const other = await provisionWork(client, store, identity);
    const otherEffectId = await provisionEffect(client, identity, other, { target: "resource:calendar/other" });
    other.effectId = otherEffectId;
    other.idempotencyRef = `fixture:effect:${otherEffectId}`;
    const tampered = admissionInput(other, identity);
    await assert.rejects(store.authorizeEffectAttempt(identity, tampered), { status: 403 });
    const untouched = await client.effect.findUnique({ where: { effectId: otherEffectId } });
    assert.equal(untouched.state, "PROPOSED");
    await assertNothingCommitted(client, identity, other, tampered);
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction A fails closed on invalid authority and stale state", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const attempt = async (source, overrides, expectedStatus, as = identity) => {
    const input = admissionInput(source, identity, overrides);
    await assert.rejects(store.authorizeEffectAttempt(as, input), { status: expectedStatus });
    await assertNothingCommitted(client, identity, source, input);
    return input;
  };
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });

    // Foreign scope is indistinguishable from absence.
    let source = await provisionWork(client, store, identity);
    await attempt(source, {}, 404, foreign);

    // Every non-foreign rejection below requires the exact pre-provisioned
    // effect; without it transaction A refuses rather than inventing one.
    const withEffect = async (work) => {
      const effectId = await provisionEffect(client, identity, work);
      work.effectId = effectId;
      work.idempotencyRef = `fixture:effect:${effectId}`;
      return work;
    };

    // An absent effect is refused, leaving the approval and attempt untouched.
    source = await provisionWork(client, store, identity);
    await attempt(source, {}, 404);

    // Approval must bind the exact proposal and principal.
    source = await withEffect(await provisionWork(client, store, identity));
    await attempt(source, { proposalDigest: "1".repeat(64) }, 403);
    await client.approval.update({
      where: { approvalId: source.approvalId },
      data: { principalRef: randomUUID() },
    });
    await attempt(source, {}, 403);

    // The trusted live policy always wins over the asserted version.
    source = await withEffect(await provisionWork(client, store, identity));
    await attempt(source, { policyVersion: "policy.stale" }, 403);
    const staleStore = new PrismaPersistenceStore(client, authority("policy.v2"));
    const staleInput = admissionInput(source, identity);
    await assert.rejects(staleStore.authorizeEffectAttempt(identity, staleInput), { status: 403 });
    await assertNothingCommitted(client, identity, source, staleInput);

    // Execution account and status are exact.
    source = await withEffect(await provisionWork(client, store, identity));
    await attempt(source, { accountRef: "account:other" }, 403);
    source = await provisionWork(client, store, identity, { executionStatus: "DISPATCHED" });
    await attempt(source, {}, 409);

    // Only a TOOL invocation may be authorized.
    source = await provisionWork(client, store, identity, { invocationKind: "MODEL" });
    await attempt(source, {}, 409);

    // Terminal task and run states refuse admission.
    source = await provisionWork(client, store, identity, { taskStatus: "COMPLETED" });
    await attempt(source, {}, 403);
    source = await provisionWork(client, store, identity, { runState: "FAILED" });
    await attempt(source, {}, 403);

    // Exact effect version is required for a pre-provisioned effect.
    source = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, source);
    source.effectId = effectId;
    source.idempotencyRef = `fixture:effect:${effectId}`;
    await client.effect.update({ where: { effectId }, data: { currentAttempt: 1 } });
    await attempt(source, {}, 409);
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction A refuses expired, superseded and consumed authority", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const attempt = async (source, overrides, expectedStatus) => {
    const input = admissionInput(source, identity, overrides);
    await assert.rejects(store.authorizeEffectAttempt(identity, input), { status: expectedStatus });
    await assertNothingCommitted(client, identity, source, input);
    return input;
  };
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const withEffect = async (work) => {
      const effectId = await provisionEffect(client, identity, work);
      work.effectId = effectId;
      work.idempotencyRef = `fixture:effect:${effectId}`;
      return work;
    };

    let source = await withEffect(
      await provisionWork(client, store, identity, { leaseExpiresInSeconds: -1 }),
    );
    await attempt(source, {}, 403);

    source = await withEffect(await provisionWork(client, store, identity, { extraLease: true }));
    await attempt(source, {}, 403); // fence 1 is superseded by 2

    source = await withEffect(
      await provisionWork(client, store, identity, { approvalExpiresInSeconds: -1 }),
    );
    await attempt(source, {}, 403);

    source = await withEffect(
      await provisionWork(client, store, identity, { approvalConsumed: true }),
    );
    await attempt(source, {}, 409);

    // A hostile fence value (not the persisted lease) is denied.
    source = await withEffect(await provisionWork(client, store, identity));
    await attempt(source, { leaseId: randomUUID() }, 403);
    await attempt(source, { fencingVersion: 2 }, 403);

    // An expired run deadline is refused even with a live lease and approval.
    source = await withEffect(
      await provisionWork(client, store, identity, { runDeadlineInSeconds: -1 }),
    );
    await attempt(source, {}, 403);

    // A claim that outlives the run deadline is refused, not truncated.
    source = await withEffect(
      await provisionWork(client, store, identity, { runDeadlineInSeconds: 10 }),
    );
    await attempt(
      source,
      {
        claim: {
          issuedAt: new Date(source.dbNow - 1_000).toISOString(),
          expiresAt: new Date(source.dbNow + 20_000).toISOString(),
        },
      },
      403,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction A bounds and verifies the single-use dispatch claim", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const attempt = async (source, overrides, expectedStatus) => {
    const input = admissionInput(source, identity, overrides);
    await assert.rejects(store.authorizeEffectAttempt(identity, input), { status: expectedStatus });
    await assertNothingCommitted(client, identity, source, input);
    return input;
  };
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const raw = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, raw);
    raw.effectId = effectId;
    raw.idempotencyRef = `fixture:effect:${effectId}`;
    const source = raw;

    await attempt(source, { claimHash: "0".repeat(64) }, 403);
    await attempt(
      source,
      { claim: { issuedAt: new Date(source.dbNow + 60_000).toISOString() } },
      403,
    );
    await attempt(
      source,
      { claim: { expiresAt: new Date(source.dbNow - 1_000).toISOString() } },
      403,
    );
    await attempt(
      source,
      {
        claim: {
          issuedAt: new Date(source.dbNow - 1_000).toISOString(),
          expiresAt: new Date(source.dbNow + (MAX_EFFECT_CLAIM_SECONDS + 60) * 1_000).toISOString(),
        },
      },
      403,
    );

    // A changed claim UUID against the old hash must not admit: the UUID is
    // part of the hashed binding.
    const replayed = admissionInput(source, identity);
    replayed.claim.claimId = randomUUID();
    await assert.rejects(store.authorizeEffectAttempt(identity, replayed), { status: 403 });
    await assertNothingCommitted(client, identity, source, replayed);

    // A changed immutable idempotency reference against the old hash is refused.
    const swapped = admissionInput(source, identity);
    swapped.idempotencyRef = `fixture:effect:${randomUUID()}`;
    await assert.rejects(store.authorizeEffectAttempt(identity, swapped), { status: 403 });
    await assertNothingCommitted(client, identity, source, swapped);

    // The claim may not outlive the exact approval it is bound to.
    const shortRaw = await provisionWork(client, store, identity, { approvalExpiresInSeconds: 10 });
    const shortEffectId = await provisionEffect(client, identity, shortRaw);
    shortRaw.effectId = shortEffectId;
    shortRaw.idempotencyRef = `fixture:effect:${shortEffectId}`;
    const short = shortRaw;
    await attempt(
      short,
      {
        claim: {
          issuedAt: new Date(short.dbNow - 1_000).toISOString(),
          expiresAt: new Date(short.dbNow + 20_000).toISOString(),
        },
      },
      403,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("transaction A admits exactly one of two concurrent claims", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const secondClient = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  const secondStore = new PrismaPersistenceStore(secondClient, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const source = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, source);
    source.effectId = effectId;
    source.idempotencyRef = `fixture:effect:${effectId}`;
    const first = admissionInput(source, identity);
    const second = admissionInput(source, identity, { effectId: first.effectId });

    const outcomes = await Promise.allSettled([
      store.authorizeEffectAttempt(identity, first),
      secondStore.authorizeEffectAttempt(identity, second),
    ]);
    assert.equal(outcomes.filter(({ status }) => status === "fulfilled").length, 1);
    const rejected = outcomes.find(({ status }) => status === "rejected");
    assert.equal(rejected.reason.status, 409);

    const approvals = await client.approval.findMany({ where: { executionId: source.executionId } });
    assert.equal(approvals.length, 1);
    assert.ok(approvals[0].consumedAt instanceof Date);
    assert.equal(await client.effect.count({ where: { effectId: first.effectId } }), 1);
    assert.equal(await client.effectAttempt.count({ where: { effectId: first.effectId } }), 1);
    assert.equal(
      await client.event.count({ where: { runId: source.runId, type: EFFECT_AUTHORIZED_EVENT_TYPE } }),
      1,
    );
  } finally {
    await closePersistenceClient(client);
    await closePersistenceClient(secondClient);
  }
});

test("transaction A rolls back completely on a forced failure", { skip: !fixtureUrl }, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = identityFor();
  const store = new PrismaPersistenceStore(client, authority());
  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const source = await provisionWork(client, store, identity);
    const effectId = await provisionEffect(client, identity, source);
    source.effectId = effectId;
    source.idempotencyRef = `fixture:effect:${effectId}`;
    const input = admissionInput(source, identity);
    // Force the final insert to fail after approval consumption and attempt
    // creation have happened inside the transaction.
    await client.event.create({
      data: {
        eventId: input.eventId,
        runId: source.runId,
        sessionId: source.sessionId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        sequence: 2n,
        type: "fixture.pre-existing",
        schemaVersion: "1",
        occurredAt: new Date(),
        actor: null,
        payloadRef: null,
      },
    });

    await assert.rejects(store.authorizeEffectAttempt(identity, input), { status: 409 });

    const counts = await countRows(client, identity);
    assert.equal(counts.effects, 1, "the pre-provisioned effect is not duplicated");
    assert.equal(counts.attempts, 0);
    await assertNothingCommitted(client, identity, source, input);
    assert.equal(
      await client.event.count({ where: { runId: source.runId } }),
      2,
      "only run.created and the pre-existing event remain",
    );
  } finally {
    await closePersistenceClient(client);
  }
});
