import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";
import {
  closePersistenceClient,
  createPersistenceClient,
  PrismaPersistenceStore,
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
