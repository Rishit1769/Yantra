// Focused route tests for the distributed coordination endpoints.
//
// They drive the real handler with a fixture bearer identity and an in-memory
// fake of the optional coordination capability. They never open PostgreSQL,
// never listen on a socket and never use a real credential.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  createServiceHandler,
} from "../dist/src/index.js";

const OWNER_A = "11111111-1111-4111-8111-111111111111";
const TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const TASK = "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
const WORKER = "ccccccc1-cccc-4ccc-8ccc-ccccccccccc1";
const LEASE = "bbbbbbb1-bbbb-4bbb-8bbb-bbbbbbbbbbb1";
const EFFECT = "aaaaaaa3-aaaa-4aaa-8aaa-aaaaaaaaaaa3";

const SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
  "leases:write",
  "executions:write",
  "effects:write",
];

const identity = (overrides = {}) => ({
  subjectId: "fixture-worker",
  ownerId: OWNER_A,
  tenantId: TENANT_A,
  scopes: SCOPES,
  ...overrides,
});

const fixtures = new Map([
  ["fixture-token-full", identity()],
  ["fixture-token-other", identity({ scopes: SCOPES.filter((scope) => scope !== "leases:write") })],
  ["fixture-token-foreign", identity({ ownerId: OWNER_B, tenantId: TENANT_B })],
]);

const verifier = {
  async verify(token) {
    return fixtures.get(token) ?? null;
  },
};

const definition = {
  ownerId: OWNER_A,
  runId: "55555555-5555-4555-8555-555555555555",
  taskId: TASK,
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
};

const taskRecord = (overrides = {}) => ({
  taskId: TASK,
  definition,
  fence: 1,
  status: "leased",
  lease: {
    leaseId: LEASE,
    taskId: TASK,
    workerId: WORKER,
    fence: 1,
    state: "active",
    claimedAt: 50,
    expiresAt: 60,
  },
  resultDigest: null,
  createdAt: 50,
  updatedAt: 50,
  ...overrides,
});

class FakeCoordinationStore {
  constructor() {
    this.calls = [];
    this.renewCode = "stale_fence";
  }

  async registerTask(identityUnderTest, input) {
    this.calls.push({ method: "registerTask", identity: identityUnderTest, input });
    return taskRecord({ definition: input.definition, status: "pending", fence: 0, lease: null });
  }

  async getTask(identityUnderTest, taskId) {
    this.calls.push({ method: "getTask", identity: identityUnderTest, taskId });
    return taskId === TASK ? taskRecord() : null;
  }

  async listEffects(identityUnderTest, taskId) {
    this.calls.push({ method: "listEffects", identity: identityUnderTest, taskId });
    return [];
  }

  async claim(identityUnderTest, taskId, input) {
    this.calls.push({ method: "claim", identity: identityUnderTest, taskId, input });
    const lease = taskRecord().lease;
    return { code: "ok", task: taskRecord(), lease };
  }

  async renew(identityUnderTest, taskId, input) {
    this.calls.push({ method: "renew", identity: identityUnderTest, taskId, input });
    if (this.renewCode !== "ok") {
      return { code: this.renewCode, task: taskRecord(), lease: null };
    }
    return { code: "ok", task: taskRecord(), lease: taskRecord().lease };
  }

  async authorizeEffect(identityUnderTest, taskId, input) {
    this.calls.push({ method: "authorizeEffect", identity: identityUnderTest, taskId, input });
    return {
      code: "ok",
      task: taskRecord(),
      effect: {
        effectId: input.effectId,
        taskId,
        leaseId: input.leaseId,
        fence: input.fence,
        state: "in_flight",
        authorizedAt: input.now,
        resolvedAt: null,
      },
    };
  }

  async recordEffectOutcome(identityUnderTest, taskId, input) {
    this.calls.push({ method: "recordEffectOutcome", identity: identityUnderTest, taskId, input });
    return {
      code: "ok",
      task: taskRecord(),
      effect: {
        effectId: input.effectId,
        taskId,
        leaseId: input.leaseId,
        fence: input.fence,
        state: input.outcome,
        authorizedAt: 50,
        resolvedAt: input.now,
      },
    };
  }

  async settle(identityUnderTest, taskId, input) {
    this.calls.push({ method: "settle", identity: identityUnderTest, taskId, input });
    return { code: "ok", task: taskRecord({ status: "completed", resultDigest: input.resultDigest }), unknownEffects: [] };
  }

  async cancel(identityUnderTest, taskId, input) {
    this.calls.push({ method: "cancel", identity: identityUnderTest, taskId, input });
    return { code: "ok", task: taskRecord({ status: "cancelled" }), cancelledLease: null };
  }

  async expire(identityUnderTest, input) {
    this.calls.push({ method: "expire", identity: identityUnderTest, input });
    return { expiredLeases: [], unknownEffects: [], tasks: [] };
  }

  async reconcileEffect(identityUnderTest, taskId, input) {
    this.calls.push({ method: "reconcileEffect", identity: identityUnderTest, taskId, input });
    return {
      code: "ok",
      task: taskRecord({ status: "pending", lease: null }),
      effect: {
        effectId: input.effectId,
        taskId,
        leaseId: LEASE,
        fence: 1,
        state: "not_executed",
        authorizedAt: 50,
        resolvedAt: input.now,
      },
    };
  }
}

function makeService(store = new FakeCoordinationStore()) {
  return {
    store,
    service: createServiceHandler({
      authenticator: new BearerTokenAuthenticator(verifier),
      store,
    }),
  };
}

async function call(service, { method = "POST", path, token = "fixture-token-full", body } = {}) {
  const response = await service({
    method,
    path,
    headers: token === null ? {} : { authorization: `Bearer ${token}` },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  return { ...response, payload: JSON.parse(response.body) };
}

describe("distributed coordination routes", () => {
  it("authenticate and require the leases:write scope before touching the store", async () => {
    const { store, service } = makeService();
    const body = { workerId: WORKER, leaseId: LEASE, now: 50, leaseTtl: 10 };

    const anonymous = await call(service, { path: `/v1/coordination/${TASK}/claim`, token: null, body });
    assert.equal(anonymous.status, 401);
    assert.equal(anonymous.payload.error.code, "unauthenticated");

    const denied = await call(service, { path: `/v1/coordination/${TASK}/claim`, token: "fixture-token-other", body });
    assert.equal(denied.status, 403);
    assert.equal(denied.payload.error.code, "insufficient_scope");
    assert.equal(store.calls.length, 0);

    const wrongMethod = await call(service, { method: "GET", path: `/v1/coordination/${TASK}/claim` });
    assert.equal(wrongMethod.status, 405);
    assert.equal(wrongMethod.payload.error.code, "method_not_allowed");
  });

  it("rejects unknown fields, bad identifiers and a foreign identity assertion", async () => {
    const { store, service } = makeService();
    const valid = { definition, now: 50 };

    const unknown = await call(service, {
      path: "/v1/coordination/tasks",
      body: { ...valid, unexpected: true },
    });
    assert.equal(unknown.status, 400);
    assert.equal(unknown.payload.error.code, "invalid_request");

    const foreign = await call(service, {
      path: "/v1/coordination/tasks",
      body: { ...valid, ownerId: OWNER_B },
    });
    assert.equal(foreign.status, 403);
    assert.equal(foreign.payload.error.code, "identity_mismatch");

    const badId = await call(service, {
      path: "/v1/coordination/not-a-uuid/claim",
      body: { workerId: WORKER, leaseId: LEASE, now: 50, leaseTtl: 10 },
    });
    assert.equal(badId.status, 400);
    assert.equal(store.calls.length, 0);

    const badFence = await call(service, {
      path: `/v1/coordination/${TASK}/renew`,
      body: { leaseId: LEASE, fence: 0, now: 50, leaseTtl: 10 },
    });
    assert.equal(badFence.status, 400);
    assert.equal(store.calls.length, 0);
  });

  it("counts typed stale results as 200 results rather than HTTP conflicts", async () => {
    const { store, service } = makeService();
    const response = await call(service, {
      path: `/v1/coordination/${TASK}/renew`,
      body: { leaseId: LEASE, fence: 1, now: 50, leaseTtl: 10 },
    });
    assert.equal(response.status, 200);
    assert.equal(response.payload.schemaVersion, "1");
    assert.equal(response.payload.result.code, "stale_fence");
    assert.equal(store.calls.length, 1);
    assert.equal(store.calls[0].input.fence, 1);
  });

  it("returns null for an absent task and an empty effect list", async () => {
    const { service } = makeService();
    const absentTask = await call(service, {
      method: "GET",
      path: `/v1/coordination/99999999-9999-4999-8999-999999999999`,
    });
    assert.equal(absentTask.status, 200);
    assert.equal(absentTask.payload.task, null);

    const effects = await call(service, {
      method: "GET",
      path: `/v1/coordination/${TASK}/effects`,
    });
    assert.equal(effects.status, 200);
    assert.deepEqual(effects.payload.effects, []);
  });

  it("fails closed with 503 when the store cannot coordinate tasks", async () => {
    const service = createServiceHandler({
      authenticator: new BearerTokenAuthenticator(verifier),
      store: { async getSession() { return null; } },
    });
    const response = await call(service, {
      method: "GET",
      path: `/v1/coordination/${TASK}`,
    });
    assert.equal(response.status, 503);
    assert.equal(response.payload.error.code, "persistence_unavailable");
  });
});
