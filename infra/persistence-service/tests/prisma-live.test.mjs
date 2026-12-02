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
