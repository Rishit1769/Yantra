// Opt-in live PostgreSQL checks for the coordination store.
//
// Skipped unless YANTRA_FIXTURE_POSTGRES_URL points at a disposable migrated
// database (scripts/verify-postgres-fixture.sh sets it). No credentials are
// printed and no network beyond the fixture database is used.

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import test from "node:test";

import {
  closePersistenceClient,
  createPersistenceClient,
  PrismaPersistenceStore,
} from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];

const definition = (identity) => ({
  ownerId: identity.ownerId,
  runId: randomUUID(),
  taskId: randomUUID(),
  definitionDigest: "fixture.definition.v1",
  allowedTools: [],
  resourceReservation: {
    execution: 0,
    memoryBytes: 0,
    cpuMillicores: 500,
    diskBytes: 0,
    providerRequests: 0,
    workerSlots: 1,
  },
  deadline: 1000,
  policyEpoch: 1,
  artifactRefs: [],
  requiredCapabilities: [],
});

test("PostgreSQL coordination enforces stale fences, duplicate claims and unknown effects", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const identity = {
    subjectId: "coordination-fixture",
    ownerId: randomUUID(),
    tenantId: randomUUID(),
    scopes: ["leases:write"],
  };
  const foreign = {
    ...identity,
    subjectId: "coordination-foreign",
    ownerId: randomUUID(),
    tenantId: randomUUID(),
  };
  const store = new PrismaPersistenceStore(client);

  try {
    await client.owner.create({
      data: { ownerId: identity.ownerId, tenantId: identity.tenantId, display: "coordination-fixture" },
    });
    const taskDefinition = definition(identity);
    const taskId = taskDefinition.taskId;
    const registered = await store.registerTask(identity, { definition: taskDefinition, now: 10 });
    assert.equal(registered.status, "pending");
    assert.equal(registered.fence, 0);
    assert.equal(await store.getTask(foreign, taskId), null);

    const leaseId = randomUUID();
    const claimed = await store.claim(identity, taskId, {
      workerId: randomUUID(),
      leaseId,
      now: 10,
      leaseTtl: 10,
    });
    assert.equal(claimed.code, "ok");
    assert.equal(claimed.lease.fence, 1);

    const duplicate = await store.claim(identity, taskId, {
      workerId: randomUUID(),
      leaseId: randomUUID(),
      now: 12,
      leaseTtl: 10,
    });
    assert.equal(duplicate.code, "duplicate_claim");

    const effectId = randomUUID();
    const authorized = await store.authorizeEffect(identity, taskId, {
      leaseId,
      fence: 1,
      effectId,
      now: 11,
    });
    assert.equal(authorized.code, "ok");

    const expired = await store.expire(identity, { now: 25 });
    assert.equal(expired.expiredLeases.length, 1);
    assert.equal(expired.expiredLeases[0].state, "expired");
    assert.equal(expired.unknownEffects.length, 1);
    assert.equal(expired.unknownEffects[0].effectId, effectId);

    const blocked = await store.claim(identity, taskId, {
      workerId: randomUUID(),
      leaseId: randomUUID(),
      now: 25,
      leaseTtl: 10,
    });
    assert.equal(blocked.code, "blocked_unknown_effect");

    const stale = await store.renew(identity, taskId, {
      leaseId,
      fence: 1,
      now: 25,
      leaseTtl: 10,
    });
    assert.equal(stale.code, "lease_expired");

    const reconciled = await store.reconcileEffect(identity, taskId, {
      effectId,
      resolution: "succeeded",
      now: 26,
    });
    assert.equal(reconciled.code, "ok");
    assert.equal(reconciled.task.status, "pending");

    const reassigned = await store.claim(identity, taskId, {
      workerId: randomUUID(),
      leaseId: randomUUID(),
      now: 26,
      leaseTtl: 10,
    });
    assert.equal(reassigned.code, "ok");
    assert.equal(reassigned.lease.fence, 2);
  } finally {
    await closePersistenceClient(client);
  }
});
