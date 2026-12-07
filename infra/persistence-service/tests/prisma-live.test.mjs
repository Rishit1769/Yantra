import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  closePersistenceClient,
  createPersistenceClient,
  executionEvidenceDigest,
  PrismaPersistenceStore,
  TrustedOutcomeRecorder,
} from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];

test("PostgreSQL enforces owner scope and concurrent append ordering", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const sessionId = randomUUID();
  const runId = randomUUID();
  const store = new PrismaPersistenceStore(client);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    await store.createSession(identity, { sessionId, retentionPolicy: "fixture" });
    await assert.rejects(store.getSession(foreign, sessionId), { status: 404 });
    const message = {
      role: "user",
      contentRef: "fixture.message",
      sensitivity: "private",
    };
    await assert.rejects(
      store.appendMessage(foreign, sessionId, { ...message, messageId: randomUUID() }),
      { status: 404 },
    );
    const messages = await Promise.all([randomUUID(), randomUUID()].map((messageId) =>
      store.appendMessage(identity, sessionId, { ...message, messageId }),
    ));
    assert.deepEqual(messages.map(({ ordinal }) => ordinal).sort(), [1, 2]);

    await client.run.create({
      data: {
        runId, sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId,
        definitionVersion: "fixture.v1",
      },
    });
    const event = { sequence: 1, type: "run.created", occurredAt: new Date().toISOString() };
    const outcomes = await Promise.allSettled([randomUUID(), randomUUID()].map((eventId) =>
      store.appendEvent(identity, runId, { ...event, eventId }),
    ));
    assert.equal(outcomes.filter(({ status }) => status === "fulfilled").length, 1);
    assert.equal(outcomes.find(({ status }) => status === "rejected")?.reason.status, 409);
    const events = await store.listEvents(identity, runId, { afterSequence: 0, limit: 10 });
    assert.deepEqual(events.map(({ sequence }) => sequence), [1]);
  } finally {
    await closePersistenceClient(client);
  }
});

function transitionInput({
  runId,
  idempotencyKey,
  eventId = randomUUID(),
  checkpointId = randomUUID(),
  includeCheckpoint = true,
  expectedVersion = 0,
  currentState = "created",
  nextState = "ready",
  sequence = 2,
}) {
  return {
    currentState,
    nextState,
    expectedVersion,
    expectedEventSequence: sequence,
    idempotencyKey,
    event: {
      eventId,
      sequence,
      type: "run.started",
      occurredAt: new Date().toISOString(),
    },
    ...(includeCheckpoint
      ? {
          checkpoint: {
            checkpointId,
            stateVersion: expectedVersion + 1,
            eventCursor: sequence,
            digest: "a".repeat(64),
            stateRef: `artifact:sha256:${"b".repeat(64)}`,
          },
        }
      : {}),
  };
}

test("PostgreSQL returns only the exact owner-scoped checkpoint boundary", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const sessionId = randomUUID();
  const runId = randomUUID();
  const otherRunId = randomUUID();
  const checkpointId = randomUUID();
  const store = new PrismaPersistenceStore(client);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    await store.createSession(identity, { sessionId, retentionPolicy: "fixture" });
    for (const id of [runId, otherRunId]) {
      await store.createRun(identity, {
        runId: id,
        sessionId,
        definitionVersion: "fixture.v1",
        event: {
          eventId: randomUUID(),
          sequence: 1,
          type: "run.created",
          occurredAt: new Date().toISOString(),
        },
      });
    }

    const committed = await store.transitionRun(
      identity,
      runId,
      transitionInput({ runId, idempotencyKey: "fixture:checkpoint:1", checkpointId }),
    );
    assert.equal(committed.checkpointId, checkpointId);

    const boundary = await store.getCheckpoint(identity, runId, checkpointId);
    assert.equal(boundary.checkpointId, checkpointId);
    assert.equal(boundary.runId, runId);
    assert.equal(boundary.stateVersion, 1);
    assert.equal(boundary.eventCursor, 2);
    assert.equal(boundary.digest, "a".repeat(64));
    assert.equal(boundary.stateRef, `artifact:sha256:${"b".repeat(64)}`);
    assert.equal(typeof boundary.createdAt, "string");

    // A foreign principal, a different run boundary and an absent identifier
    // must be indistinguishable.
    await assert.rejects(store.getCheckpoint(foreign, runId, checkpointId), { status: 404 });
    await assert.rejects(store.getCheckpoint(identity, otherRunId, checkpointId), { status: 404 });
    await assert.rejects(store.getCheckpoint(identity, runId, randomUUID()), { status: 404 });
  } finally {
    await closePersistenceClient(client);
  }
});

test("PostgreSQL fences concurrent claims, renewal and cross-scope denial", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const secondClient = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture-worker-a", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const otherWorker = { ...identity, subjectId: "fixture-worker-b" };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const store = new PrismaPersistenceStore(client);
  const secondStore = new PrismaPersistenceStore(secondClient);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const taskId = await provisionTask(client, store, identity);

    const claimed = await store.acquireWorkerLease(identity, {
      action: "claim",
      taskId,
      durationSeconds: 300,
    });
    assert.equal(claimed.action, "claimed");
    assert.equal(claimed.taskId, taskId);
    assert.equal(claimed.workerId, "fixture-worker-a");
    assert.equal(claimed.fencingVersion, 1);
    assert.equal(typeof claimed.expiresAt, "string");

    // Expiry is measured by the database: both `expires_at` and the row's
    // `created_at` default come from the same transaction timestamp.
    const stored = await client.workerLease.findUnique({ where: { leaseId: claimed.leaseId } });
    assert.ok(stored !== null, "the claimed lease must be committed");
    const delta = stored.expiresAt.getTime() - stored.createdAt.getTime();
    assert.ok(
      Math.abs(delta - 300_000) <= 1,
      `lease expiry was not measured from database time (delta ${delta})`,
    );

    const renewed = await store.acquireWorkerLease(identity, {
      action: "renew",
      taskId,
      durationSeconds: 600,
      fencingVersion: 1,
    });
    assert.equal(renewed.action, "renewed");
    assert.equal(renewed.leaseId, claimed.leaseId);
    assert.equal(renewed.fencingVersion, 1);
    assert.ok(new Date(renewed.expiresAt) > new Date(claimed.expiresAt));

    await assert.rejects(
      store.acquireWorkerLease(otherWorker, {
        action: "renew",
        taskId,
        durationSeconds: 60,
        fencingVersion: 1,
      }),
      { status: 409 },
    );
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "renew",
        taskId,
        durationSeconds: 60,
        fencingVersion: 2,
      }),
      { status: 409 },
    );
    await assert.rejects(
      store.acquireWorkerLease(otherWorker, { action: "claim", taskId, durationSeconds: 60 }),
      { status: 409 },
    );
    await assert.rejects(
      store.acquireWorkerLease(foreign, { action: "claim", taskId, durationSeconds: 60 }),
      { status: 404 },
    );
    await assert.rejects(
      store.acquireWorkerLease(foreign, {
        action: "renew",
        taskId,
        durationSeconds: 60,
        fencingVersion: 1,
      }),
      { status: 404 },
    );

    // Two independent connections race for one fresh task. Exactly one claim
    // commits; the loser sees the winner's lease and conflicts.
    const concurrentTask = await provisionTask(client, store, identity);
    const race = await Promise.allSettled([
      store.acquireWorkerLease(identity, {
        action: "claim",
        taskId: concurrentTask,
        durationSeconds: 60,
      }),
      secondStore.acquireWorkerLease(otherWorker, {
        action: "claim",
        taskId: concurrentTask,
        durationSeconds: 60,
      }),
    ]);
    assert.equal(race.filter(({ status }) => status === "fulfilled").length, 1);
    assert.equal(race.find(({ status }) => status === "rejected")?.reason.status, 409);
    assert.equal(
      await client.workerLease.count({ where: { taskId: concurrentTask } }),
      1,
    );
  } finally {
    await closePersistenceClient(client);
    await closePersistenceClient(secondClient);
  }
});

test("PostgreSQL rejects expired and stale renewals and advances fencing on takeover", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture-worker-a", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const otherWorker = { ...identity, subjectId: "fixture-worker-b" };
  const thirdWorker = { ...identity, subjectId: "fixture-worker-c" };
  const store = new PrismaPersistenceStore(client);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });

    const taskId = await provisionTask(client, store, identity, { status: "RUNNING" });
    const claimed = await store.acquireWorkerLease(identity, {
      action: "claim",
      taskId,
      durationSeconds: 300,
    });

    // Simulate an expired lease without waiting.
    await client.workerLease.update({
      where: { leaseId: claimed.leaseId },
      data: { expiresAt: new Date(Date.now() - 60_000) },
    });
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "renew",
        taskId,
        durationSeconds: 300,
        fencingVersion: claimed.fencingVersion,
      }),
      { status: 409 },
    );

    const takeover = await store.acquireWorkerLease(otherWorker, {
      action: "claim",
      taskId,
      durationSeconds: 300,
    });
    assert.equal(takeover.action, "claimed");
    assert.equal(takeover.fencingVersion, claimed.fencingVersion + 1);
    assert.notEqual(takeover.leaseId, claimed.leaseId);

    // The displaced worker's exact fence is stale even though the lease row
    // exists; a third worker cannot steal the now-active lease. Push the old
    // generation's expiry into the future to prove that being unexpired is not
    // enough — only the newest generation may renew.
    await client.workerLease.update({
      where: { leaseId: claimed.leaseId },
      data: { expiresAt: new Date(Date.now() + 300_000) },
    });
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "renew",
        taskId,
        durationSeconds: 300,
        fencingVersion: claimed.fencingVersion,
      }),
      { status: 409 },
    );
    await assert.rejects(
      store.acquireWorkerLease(thirdWorker, {
        action: "claim",
        taskId,
        durationSeconds: 300,
      }),
      { status: 409 },
    );

    // A terminal task is not claimable.
    const completedTask = await provisionTask(client, store, identity, { status: "COMPLETED" });
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "claim",
        taskId: completedTask,
        durationSeconds: 60,
      }),
      { status: 409 },
    );

    // A leased task that becomes terminal cannot be renewed.
    const terminalTask = await provisionTask(client, store, identity, { status: "RUNNING" });
    const terminalLease = await store.acquireWorkerLease(identity, {
      action: "claim",
      taskId: terminalTask,
      durationSeconds: 300,
    });
    await client.task.update({
      where: {
        taskId_ownerId_tenantId: {
          taskId: terminalTask,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
      data: { status: "COMPLETED" },
    });
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "renew",
        taskId: terminalTask,
        durationSeconds: 60,
        fencingVersion: terminalLease.fencingVersion,
      }),
      { status: 409 },
    );

    // A delayed renewal after the storage-authority deadline conflicts.
    const delayedTask = await provisionTask(client, store, identity, { status: "RUNNING" });
    const shortLease = await store.acquireWorkerLease(identity, {
      action: "claim",
      taskId: delayedTask,
      durationSeconds: 1,
    });
    await new Promise((resolve) => setTimeout(resolve, 1_200));
    await assert.rejects(
      store.acquireWorkerLease(identity, {
        action: "renew",
        taskId: delayedTask,
        durationSeconds: 60,
        fencingVersion: shortLease.fencingVersion,
      }),
      { status: 409 },
    );
    const reclaimed = await store.acquireWorkerLease(otherWorker, {
      action: "claim",
      taskId: delayedTask,
      durationSeconds: 60,
    });
    assert.equal(reclaimed.fencingVersion, shortLease.fencingVersion + 1);
  } finally {
    await closePersistenceClient(client);
  }
});

for (const action of ["claim", "renew"]) {
  test(`PostgreSQL checks lease expiry after the task lock for ${action}`, {
    skip: !fixtureUrl,
  }, async () => {
    const client = createPersistenceClient({ connectionString: fixtureUrl });
    const holder = createPersistenceClient({ connectionString: fixtureUrl });
    const identity = { subjectId: "fixture-worker-a", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
    const store = new PrismaPersistenceStore(client);

    try {
      await client.owner.create({
        data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
      });
      const taskId = await provisionTask(client, store, identity);
      const original = action === "renew"
        ? await store.acquireWorkerLease(identity, { action: "claim", taskId, durationSeconds: 1 })
        : undefined;

      // The request waits behind another connection beyond the one-second
      // window. Claim gets a fresh expiry; renewal must respect the old expiry.
      let signalLocked;
      const locked = new Promise((resolve) => {
        signalLocked = resolve;
      });
      let releaseLock;
      const release = new Promise((resolve) => {
        releaseLock = resolve;
      });
      const heldRow = holder.$transaction(async (tx) => {
        await tx.$queryRaw`
          SELECT "task_id"
          FROM "task"
          WHERE "task_id" = ${taskId}::uuid
            AND "owner_id" = ${identity.ownerId}::uuid
            AND "tenant_id" = ${identity.tenantId}::uuid
          FOR UPDATE
        `;
        signalLocked();
        await release;
      });
      await locked;

      const pendingLease = store.acquireWorkerLease(identity, {
        action,
        taskId,
        durationSeconds: 1,
        ...(original === undefined ? {} : { fencingVersion: original.fencingVersion }),
      });
      const rejectedRenewal = original === undefined ? undefined : assert.rejects(pendingLease, {
        status: 409,
        message: "the lease has expired",
      });
      await new Promise((resolve) => setTimeout(resolve, 1_500));
      releaseLock();
      await heldRow;
      if (rejectedRenewal !== undefined) {
        await rejectedRenewal;
        return;
      }
      const lease = await pendingLease;

      const remaining = Date.parse(lease.expiresAt) - Date.now();
      assert.ok(
        remaining > 500,
        `lease expiry must be measured after the row lock (remaining ${remaining}ms)`,
      );
      const stored = await client.workerLease.findUnique({ where: { leaseId: lease.leaseId } });
      assert.ok(stored !== null, "the delayed claim must be committed");
      assert.equal(
        stored.createdAt.getTime(),
        Date.parse(lease.expiresAt) - 1_000,
        "created_at and expires_at must come from the same post-lock clock read",
      );
    } finally {
      await closePersistenceClient(client);
      await closePersistenceClient(holder);
    }
  });
}

test("PostgreSQL settles a dispatched tool execution with exact replay and preserved unknown", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const secondClient = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture-worker-a", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const store = new PrismaPersistenceStore(client);
  const secondStore = new PrismaPersistenceStore(secondClient);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const execution = await provisionExecution(client, store, identity);

    const settled = await store.recordExecutionOutcome(identity, execution.executionId, {
      outcome: "unknown",
      expectedVersion: 0,
      idempotencyKey: "fixture:outcome:1",
    });
    assert.equal(settled.status, "unknown");
    assert.equal(settled.version, 1);
    assert.equal(settled.replayed, false);
    assert.equal(settled.evidenceRef, null);
    assert.equal(settled.invocationId, execution.invocationId);

    const executionRow = await client.toolExecution.findUnique({
      where: {
        executionId_ownerId_tenantId: {
          executionId: execution.executionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
    });
    assert.equal(executionRow.status, "UNKNOWN");
    assert.ok(executionRow.endedAt instanceof Date);
    const invocationRow = await client.invocation.findUnique({
      where: {
        invocationId_ownerId_tenantId: {
          invocationId: execution.invocationId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
    });
    assert.equal(invocationRow.outcome, "UNKNOWN");
    assert.ok(invocationRow.endedAt instanceof Date);

    // Exact replay returns the original result and does not insert a second row.
    const replay = await store.recordExecutionOutcome(identity, execution.executionId, {
      outcome: "unknown",
      expectedVersion: 0,
      idempotencyKey: "fixture:outcome:1",
    });
    assert.equal(replay.replayed, true);
    assert.equal(replay.committedAt, settled.committedAt);
    assert.equal(replay.requestDigest, settled.requestDigest);
    assert.equal(
      await client.executionReceipt.count({
        where: { executionId: execution.executionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      }),
      1,
    );

    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, {
        outcome: "failed",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:1",
      }),
      { status: 409 },
    );
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, {
        outcome: "failed",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:2",
      }),
      { status: 409 },
    );

    // Success is refused even with a bounded evidence pointer; nothing changes.
    const fresh = await provisionExecution(client, store, identity);
    await assert.rejects(
      store.recordExecutionOutcome(identity, fresh.executionId, {
        outcome: "succeeded",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:success",
        evidenceRef: `artifact:sha256:${"a".repeat(64)}`,
      }),
      { status: 409 },
    );
    assert.equal(
      await client.executionReceipt.count({ where: { executionId: fresh.executionId } }),
      0,
    );
    const freshRow = await client.toolExecution.findUnique({
      where: {
        executionId_ownerId_tenantId: {
          executionId: fresh.executionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
    });
    assert.equal(freshRow.status, "DISPATCHED");

    await assert.rejects(
      store.recordExecutionOutcome(identity, fresh.executionId, {
        outcome: "failed",
        expectedVersion: 1,
        idempotencyKey: "fixture:outcome:stale",
      }),
      { status: 409 },
    );
    await assert.rejects(
      store.recordExecutionOutcome(foreign, fresh.executionId, {
        outcome: "failed",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:foreign",
      }),
      { status: 404 },
    );

    // Two independent connections with different keys race for one execution:
    // exactly one settlement commits.
    const raced = await provisionExecution(client, store, identity);
    const outcomes = await Promise.allSettled([
      store.recordExecutionOutcome(identity, raced.executionId, {
        outcome: "failed",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:race-a",
      }),
      secondStore.recordExecutionOutcome(identity, raced.executionId, {
        outcome: "unknown",
        expectedVersion: 0,
        idempotencyKey: "fixture:outcome:race-b",
      }),
    ]);
    assert.equal(outcomes.filter(({ status }) => status === "fulfilled").length, 1);
    assert.equal(outcomes.find(({ status }) => status === "rejected")?.reason.status, 409);
    assert.equal(
      await client.executionReceipt.count({ where: { executionId: raced.executionId } }),
      1,
    );
  } finally {
    await closePersistenceClient(client);
    await closePersistenceClient(secondClient);
  }
});

test("PostgreSQL settles success only against matching host-recorded evidence", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture-worker-a", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const store = new PrismaPersistenceStore(client);
  const recorder = new TrustedOutcomeRecorder(client);
  const evidenceRef = `artifact:sha256:${"b".repeat(64)}`;
  const otherRef = `artifact:sha256:${"c".repeat(64)}`;
  const success = (idempotencyKey, ref = evidenceRef) => ({
    outcome: "succeeded",
    expectedVersion: 0,
    idempotencyKey,
    evidenceRef: ref,
  });
  const record = (execution, overrides = {}, as = identity) =>
    recorder.recordConfirmedEvidence(as, {
      executionId: execution.executionId,
      invocationId: execution.invocationId,
      evidenceRef,
      recorderRef: "fixture.recorder",
      ...overrides,
    });
  const executionKey = (execution) => ({
    executionId_ownerId_tenantId: {
      executionId: execution.executionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
    },
  });
  const assertUnsettled = async (execution) => {
    const row = await client.toolExecution.findUnique({ where: executionKey(execution) });
    assert.equal(row.status, "DISPATCHED");
    assert.equal(
      await client.executionReceipt.count({ where: { executionId: execution.executionId } }),
      0,
    );
  };

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    const execution = await provisionExecution(client, store, identity);
    const sibling = await provisionExecution(client, store, identity);

    // Evidence for a sibling execution authorizes nothing here.
    await record(sibling);
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:none")),
      { status: 409 },
    );
    await assert.rejects(record(execution, {}, foreign), { status: 404 });
    await assert.rejects(record(execution, { invocationId: sibling.invocationId }), { status: 409 });
    const model = await provisionExecution(client, store, identity, { kind: "MODEL" });
    await assert.rejects(record(model), { status: 409 });
    await assertUnsettled(execution);

    const evidence = await record(execution);
    assert.equal(evidence.state, "confirmed");
    assert.equal(
      evidence.evidenceDigest,
      executionEvidenceDigest(identity, {
        executionId: execution.executionId,
        invocationId: execution.invocationId,
        evidenceRef,
        state: "confirmed",
      }),
    );
    // Evidence is write-once.
    await assert.rejects(record(execution, { evidenceRef: otherRef }), { status: 409 });
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:ref", otherRef)),
      { status: 409 },
    );
    await assert.rejects(
      store.recordExecutionOutcome(foreign, execution.executionId, success("fixture:trusted:foreign")),
      { status: 404 },
    );

    // A stored row that is not confirmed, or no longer matches its digest, is refused.
    const where = { evidenceId: evidence.evidenceId };
    for (const state of ["ACCEPTED", "PARTIAL", "FAILED", "UNKNOWN"]) {
      await client.executionEvidence.update({ where, data: { state } });
      await assert.rejects(
        store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:state")),
        { status: 409 },
      );
    }
    await client.executionEvidence.update({
      where,
      data: { state: "CONFIRMED", evidenceDigest: "0".repeat(64) },
    });
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:digest")),
      { status: 409 },
    );
    await assertUnsettled(execution);
    await client.executionEvidence.update({
      where,
      data: { evidenceDigest: evidence.evidenceDigest },
    });

    const settled = await store.recordExecutionOutcome(
      identity, execution.executionId, success("fixture:trusted:ok"),
    );
    assert.equal(settled.status, "succeeded");
    assert.equal(settled.evidenceRef, evidenceRef);
    assert.equal(settled.replayed, false);
    const row = await client.toolExecution.findUnique({ where: executionKey(execution) });
    assert.equal(row.status, "SUCCEEDED");
    const invocation = await client.invocation.findUnique({
      where: {
        invocationId_ownerId_tenantId: {
          invocationId: execution.invocationId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      },
    });
    assert.equal(invocation.outcome, "SUCCEEDED");

    const replay = await store.recordExecutionOutcome(
      identity, execution.executionId, success("fixture:trusted:ok"),
    );
    assert.equal(replay.replayed, true);
    assert.equal(replay.committedAt, settled.committedAt);
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:ok", otherRef)),
      { status: 409 },
    );
    await assert.rejects(
      store.recordExecutionOutcome(identity, execution.executionId, success("fixture:trusted:again")),
      { status: 409 },
    );

    // A settled execution cannot receive new evidence.
    const failed = await provisionExecution(client, store, identity);
    await store.recordExecutionOutcome(identity, failed.executionId, {
      outcome: "failed",
      expectedVersion: 0,
      idempotencyKey: "fixture:trusted:failed",
    });
    await assert.rejects(record(failed), { status: 409 });
  } finally {
    await closePersistenceClient(client);
  }
});

/**
 * Provision a dispatched tool execution and its linked tool invocation.
 */
async function provisionExecution(client, store, identity, { kind = "TOOL" } = {}) {
  const sessionId = randomUUID();
  const runId = randomUUID();
  const invocationId = randomUUID();
  const executionId = randomUUID();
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
  await client.invocation.create({
    data: {
      invocationId,
      runId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      kind,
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
      status: "DISPATCHED",
      startedAt: new Date(),
    },
  });
  return { executionId, invocationId, runId };
}

/**
 * Provision an owner-scoped task under a fresh session and run. The task row is
 * created directly because the service exposes no task-creation route yet.
 */
async function provisionTask(client, store, identity, { status = "PENDING" } = {}) {
  const sessionId = randomUUID();
  const runId = randomUUID();
  const taskId = randomUUID();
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
    data: {
      taskId,
      runId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      status,
    },
  });
  return taskId;
}

test("PostgreSQL commits run transitions with exact replay, CAS and rollback", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = { subjectId: "fixture", ownerId: randomUUID(), tenantId: randomUUID(), scopes: [] };
  const foreign = { ...identity, ownerId: randomUUID(), tenantId: randomUUID() };
  const sessionId = randomUUID();
  const store = new PrismaPersistenceStore(client);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "fixture" },
    });
    await store.createSession(identity, { sessionId, retentionPolicy: "fixture" });

    const runId = randomUUID();
    const created = await store.createRun(identity, {
      runId,
      sessionId,
      definitionVersion: "fixture.v1",
      deadline: new Date(Date.now() + 60_000).toISOString(),
      budget: { steps: 8 },
      event: {
        eventId: randomUUID(),
        sequence: 1,
        type: "run.created",
        occurredAt: new Date().toISOString(),
      },
    });
    assert.equal(created.state, "created");
    assert.equal(created.stateVersion, 0);
    assert.equal(created.eventCursor, 1);
    assert.deepEqual(created.budget, { steps: 8 });
    await assert.rejects(store.getRun(foreign, runId), { status: 404 });

    const committedInput = transitionInput({ runId, idempotencyKey: "fixture:transition:1" });
    const committed = await store.transitionRun(identity, runId, committedInput);
    assert.equal(committed.state, "ready");
    assert.equal(committed.version, 1);
    assert.equal(committed.eventSequence, 2);
    assert.equal(committed.replayed, false);

    const replayed = await store.transitionRun(identity, runId, committedInput);
    assert.equal(replayed.replayed, true);
    assert.equal(replayed.version, committed.version);
    assert.equal(replayed.committedAt, committed.committedAt);
    assert.equal(replayed.requestDigest, committed.requestDigest);

    await assert.rejects(
      store.transitionRun(identity, runId, {
        ...committedInput,
        event: { ...committedInput.event, eventId: randomUUID() },
      }),
      { status: 409 },
    );

    await assert.rejects(
      store.transitionRun(identity, runId, {
        ...committedInput,
        idempotencyKey: "fixture:transition:stale",
        event: { ...committedInput.event, eventId: randomUUID() },
      }),
      { status: 409 },
    );

    const afterStale = await store.getRun(identity, runId);
    assert.equal(afterStale.state, "ready");
    assert.equal(afterStale.stateVersion, 1);
    assert.equal(afterStale.eventCursor, 2);

    await assert.rejects(
      store.transitionRun(foreign, runId, {
        ...transitionInput({ runId, idempotencyKey: "fixture:foreign" }),
      }),
      { status: 404 },
    );

    const competingRun = randomUUID();
    await store.createRun(identity, {
      runId: competingRun,
      sessionId,
      definitionVersion: "fixture.v1",
      event: {
        eventId: randomUUID(),
        sequence: 1,
        type: "run.created",
        occurredAt: new Date().toISOString(),
      },
    });
    const competing = await Promise.allSettled([
      store.transitionRun(
        identity,
        competingRun,
        transitionInput({ runId: competingRun, idempotencyKey: "fixture:compete:left" }),
      ),
      store.transitionRun(
        identity,
        competingRun,
        transitionInput({ runId: competingRun, idempotencyKey: "fixture:compete:right" }),
      ),
    ]);
    assert.equal(competing.filter(({ status }) => status === "fulfilled").length, 1);
    assert.equal(
      competing.find(({ status }) => status === "rejected")?.reason.status,
      409,
    );
    const competingEvents = await store.listEvents(identity, competingRun, {
      afterSequence: 0,
      limit: 10,
    });
    assert.deepEqual(competingEvents.map(({ sequence }) => sequence), [1, 2]);

    const rollbackRun = randomUUID();
    await store.createRun(identity, {
      runId: rollbackRun,
      sessionId,
      definitionVersion: "fixture.v1",
      event: {
        eventId: randomUUID(),
        sequence: 1,
        type: "run.created",
        occurredAt: new Date().toISOString(),
      },
    });
    const rollbackCheckpoint = randomUUID();
    const failingInput = transitionInput({
      runId: rollbackRun,
      idempotencyKey: "fixture:rollback",
      eventId: committedInput.event.eventId,
      checkpointId: rollbackCheckpoint,
    });
    await assert.rejects(store.transitionRun(identity, rollbackRun, failingInput), {
      status: 409,
    });

    const afterFailure = await store.getRun(identity, rollbackRun);
    assert.equal(afterFailure.state, "created");
    assert.equal(afterFailure.stateVersion, 0);
    assert.equal(afterFailure.eventCursor, 1);
    const rollbackEvents = await store.listEvents(identity, rollbackRun, {
      afterSequence: 0,
      limit: 10,
    });
    assert.deepEqual(rollbackEvents.map(({ sequence }) => sequence), [1]);
    assert.equal(
      await client.checkpoint.count({ where: { checkpointId: rollbackCheckpoint } }),
      0,
    );
    assert.equal(
      await client.transitionReceipt.count({
        where: {
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          idempotencyKey: "fixture:rollback",
        },
      }),
      0,
    );

    const recovered = await store.transitionRun(identity, rollbackRun, {
      ...failingInput,
      event: { ...failingInput.event, eventId: randomUUID() },
    });
    assert.equal(recovered.version, 1);
    assert.equal(recovered.replayed, false);
  } finally {
    await closePersistenceClient(client);
  }
});
