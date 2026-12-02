// Focused tests for the authenticated persistence service.
//
// These exercise the exact production handler with fixture workload identities
// and a narrow in-memory fake store. They never open PostgreSQL, never use a
// real credential and never listen on a socket. Live PostgreSQL behaviour is
// deliberately not asserted here; see docs/database/persistence-service.md.

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  ConflictError,
  createServiceHandler,
  executionOutcomeDigest,
  NotFoundError,
  runTransitionDigest,
} from "../dist/src/index.js";

const OWNER_A = "11111111-1111-4111-8111-111111111111";
const TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const SESSION_A = "33333333-3333-4333-8333-333333333333";
const SESSION_B = "44444444-4444-4444-8444-444444444444";
const RUN_A = "55555555-5555-4555-8555-555555555555";
const MESSAGE_ID = "66666666-6666-4666-8666-666666666666";
const EVENT_ID = "77777777-7777-4777-8777-777777777777";
const TRANSITION_EVENT_ID = "99999999-9999-4999-8999-999999999991";
const CHECKPOINT_ID = "99999999-9999-4999-8999-999999999992";
const UNKNOWN_ID = "88888888-8888-4888-8888-888888888888";

const ALL_SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
  "leases:write",
  "executions:write",
];

function identity(overrides = {}) {
  return {
    subjectId: "fixture-workload-a",
    ownerId: OWNER_A,
    tenantId: TENANT_A,
    scopes: ALL_SCOPES,
    ...overrides,
  };
}

class FakeStore {
  constructor() {
    this.sessions = new Map();
    this.messages = [];
    this.runs = new Map();
    this.events = [];
    this.receipts = new Map();
    this.checkpoints = [];
    this.tasks = new Map();
    this.leases = [];
    this.executions = new Map();
    this.executionReceipts = new Map();
    this.calls = 0;
  }

  static key(ownerId, tenantId, id) {
    return `${ownerId}/${tenantId}/${id}`;
  }

  seedRun(runId, sessionId, ownerId = OWNER_A, tenantId = TENANT_A, overrides = {}) {
    const now = new Date().toISOString();
    this.runs.set(FakeStore.key(ownerId, tenantId, runId), {
      runId,
      sessionId,
      ownerId,
      tenantId,
      definitionVersion: "fixture.v1",
      state: "created",
      stateVersion: 0,
      deadline: null,
      budget: null,
      createdAt: now,
      updatedAt: now,
      ...overrides,
    });
  }

  runSnapshot(run) {
    const key = FakeStore.key(run.ownerId, run.tenantId, run.runId);
    const eventCursor = this.events
      .filter((row) => row.scope === key)
      .reduce((max, row) => Math.max(max, row.sequence), 0);
    return { ...run, eventCursor };
  }

  async createSession(identity, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, input.sessionId);
    if (this.sessions.has(key)) {
      throw new ConflictError("session already exists");
    }
    const now = new Date().toISOString();
    const stored = {
      sessionId: input.sessionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      version: 1,
      retentionPolicy: input.retentionPolicy,
      createdAt: now,
      updatedAt: now,
    };
    this.sessions.set(key, stored);
    return stored;
  }

  async getSession(identity, sessionId) {
    this.calls += 1;
    const stored = this.sessions.get(FakeStore.key(identity.ownerId, identity.tenantId, sessionId));
    if (stored === undefined) {
      throw new NotFoundError();
    }
    return stored;
  }

  async createRun(identity, input) {
    this.calls += 1;
    if (!this.sessions.has(FakeStore.key(identity.ownerId, identity.tenantId, input.sessionId))) {
      throw new NotFoundError();
    }
    const key = FakeStore.key(identity.ownerId, identity.tenantId, input.runId);
    if (this.runs.has(key)) {
      throw new ConflictError("run already exists");
    }
    const now = new Date().toISOString();
    const run = {
      runId: input.runId,
      sessionId: input.sessionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      definitionVersion: input.definitionVersion,
      state: "created",
      stateVersion: 0,
      deadline: input.deadline ?? null,
      budget: input.budget ?? null,
      createdAt: now,
      updatedAt: now,
    };
    this.runs.set(key, run);
    this.events.push({
      eventId: input.event.eventId,
      runId: input.runId,
      sessionId: input.sessionId,
      sequence: 1,
      type: "run.created",
      schemaVersion: "1",
      occurredAt: input.event.occurredAt,
      actor: input.event.actor ?? null,
      payloadRef: input.event.payloadRef ?? null,
      scope: key,
    });
    return this.runSnapshot(run);
  }

  async getRun(identity, runId) {
    this.calls += 1;
    const run = this.runs.get(FakeStore.key(identity.ownerId, identity.tenantId, runId));
    if (run === undefined) {
      throw new NotFoundError();
    }
    return this.runSnapshot(run);
  }

  async transitionRun(identity, runId, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, runId);
    const run = this.runs.get(key);
    if (run === undefined) {
      throw new NotFoundError();
    }
    if (input.sessionId !== undefined && input.sessionId !== run.sessionId) {
      throw new ConflictError("a run cannot be associated with multiple sessions");
    }
    const digest = runTransitionDigest(identity, runId, run.sessionId, input);
    const receiptKey = FakeStore.key(identity.ownerId, identity.tenantId, input.idempotencyKey);
    const receipt = this.receipts.get(receiptKey);
    if (receipt !== undefined) {
      if (receipt.requestDigest !== digest) {
        throw new ConflictError("idempotency key was reused with a different request");
      }
      return { ...receipt.result, replayed: true };
    }
    if (run.stateVersion !== input.expectedVersion || run.state !== input.currentState) {
      throw new ConflictError("run state conflict");
    }
    const nextSequence =
      this.events
        .filter((row) => row.scope === key)
        .reduce((max, row) => Math.max(max, row.sequence), 0) + 1;
    if (input.expectedEventSequence !== nextSequence) {
      throw new ConflictError(`expected event sequence ${nextSequence}`);
    }
    if (
      input.checkpoint !== undefined &&
      this.checkpoints.some(
        (row) =>
          row.checkpointId === input.checkpoint.checkpointId ||
          (row.scope === key && row.stateVersion === input.checkpoint.stateVersion),
      )
    ) {
      throw new ConflictError("checkpoint already exists");
    }
    const committedAt = new Date().toISOString();
    const result = {
      runId,
      sessionId: run.sessionId,
      state: input.nextState,
      version: input.expectedVersion + 1,
      eventSequence: input.expectedEventSequence,
      checkpointId: input.checkpoint?.checkpointId ?? null,
      idempotencyKey: input.idempotencyKey,
      requestDigest: digest,
      replayed: false,
      committedAt,
    };
    run.state = input.nextState;
    run.stateVersion = result.version;
    run.updatedAt = committedAt;
    this.events.push({
      eventId: input.event.eventId,
      runId,
      sessionId: run.sessionId,
      sequence: input.expectedEventSequence,
      type: input.event.type,
      schemaVersion: "1",
      occurredAt: input.event.occurredAt,
      actor: input.event.actor ?? null,
      payloadRef: input.event.payloadRef ?? null,
      scope: key,
    });
    if (input.checkpoint !== undefined) {
      this.checkpoints.push({
        ...input.checkpoint,
        runId,
        createdAt: committedAt,
        scope: key,
      });
    }
    this.receipts.set(receiptKey, { requestDigest: digest, result });
    return result;
  }

  async getCheckpoint(identity, runId, checkpointId) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, runId);
    const row = this.checkpoints.find(
      (entry) =>
        entry.scope === key &&
        entry.runId === runId &&
        entry.checkpointId === checkpointId,
    );
    if (row === undefined) {
      throw new NotFoundError();
    }
    // Deliberately the minimized wire shape: no owner/tenant echo.
    return {
      checkpointId: row.checkpointId,
      runId: row.runId,
      stateVersion: row.stateVersion,
      eventCursor: row.eventCursor,
      digest: row.digest,
      stateRef: row.stateRef ?? null,
      createdAt: row.createdAt,
    };
  }

  seedTask(taskId, { ownerId = OWNER_A, tenantId = TENANT_A, status = "PENDING" } = {}) {
    this.tasks.set(FakeStore.key(ownerId, tenantId, taskId), {
      taskId,
      ownerId,
      tenantId,
      status,
    });
  }

  /** Expire a seeded lease without waiting, for renewal-conflict tests. */
  expireLease(leaseId) {
    const lease = this.leases.find((row) => row.leaseId === leaseId);
    if (lease !== undefined) {
      lease.expiresAt = new Date(Date.now() - 1_000).toISOString();
    }
  }

  async acquireWorkerLease(identity, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, input.taskId);
    const task = this.tasks.get(key);
    if (task === undefined) {
      throw new NotFoundError();
    }
    const now = Date.now();
    const rows = this.leases
      .filter((row) => row.scope === key)
      .sort((left, right) => right.fencingVersion - left.fencingVersion);

    if (input.action === "renew") {
      if (["COMPLETED", "FAILED", "CANCELLED"].includes(task.status)) {
        throw new ConflictError("a terminal task is not renewable");
      }
      const lease = rows[0];
      if (
        lease === undefined ||
        lease.workerId !== identity.subjectId ||
        lease.fencingVersion !== input.fencingVersion
      ) {
        throw new ConflictError("the lease is not held by this worker at the latest fence");
      }
      if (Date.parse(lease.expiresAt) <= now) {
        throw new ConflictError("the lease has expired");
      }
      lease.expiresAt = new Date(now + input.durationSeconds * 1_000).toISOString();
      return {
        leaseId: lease.leaseId,
        taskId: input.taskId,
        workerId: lease.workerId,
        fencingVersion: lease.fencingVersion,
        expiresAt: lease.expiresAt,
        action: "renewed",
      };
    }

    const latest = rows[0];
    if (latest !== undefined && Date.parse(latest.expiresAt) > now) {
      throw new ConflictError("the task already has an active lease");
    }
    const lease = {
      scope: key,
      leaseId: randomUUID(),
      workerId: identity.subjectId,
      fencingVersion: latest === undefined ? 1 : latest.fencingVersion + 1,
      expiresAt: new Date(now + input.durationSeconds * 1_000).toISOString(),
    };
    this.leases.push(lease);
    return {
      leaseId: lease.leaseId,
      taskId: input.taskId,
      workerId: lease.workerId,
      fencingVersion: lease.fencingVersion,
      expiresAt: lease.expiresAt,
      action: "claimed",
    };
  }

  seedExecution(
    executionId,
    invocationId,
    { ownerId = OWNER_A, tenantId = TENANT_A, status = "DISPATCHED", kind = "TOOL", invocationOutcome = "PENDING" } = {},
  ) {
    const key = FakeStore.key(ownerId, tenantId, executionId);
    this.executions.set(key, {
      executionId,
      invocationId,
      ownerId,
      tenantId,
      status,
      scope: key,
    });
    this.executions.set(
      FakeStore.key(ownerId, tenantId, invocationId),
      {
        invocationId,
        ownerId,
        tenantId,
        kind,
        outcome: invocationOutcome,
        scope: FakeStore.key(ownerId, tenantId, invocationId),
      },
    );
  }

  async recordExecutionOutcome(identity, executionId, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, executionId);
    const execution = this.executions.get(key);
    if (execution === undefined || execution.executionId === undefined) {
      throw new NotFoundError();
    }
    const receiptKey = `${identity.ownerId}|${identity.tenantId}|${input.idempotencyKey}`;
    const digest = executionOutcomeDigest(
      identity,
      executionId,
      execution.invocationId,
      input,
    );
    const stored = this.executionReceipts.get(receiptKey);
    if (stored !== undefined) {
      if (stored.digest !== digest || stored.executionId !== executionId) {
        throw new ConflictError("idempotency key was reused with a different outcome");
      }
      return { ...stored.result, replayed: true };
    }
    if (input.outcome === "succeeded") {
      throw new ConflictError("success requires a trusted outcome recorder");
    }
    if (execution.status !== "DISPATCHED") {
      throw new ConflictError("the execution is already terminal");
    }
    if (input.expectedVersion !== 0) {
      throw new ConflictError("stale execution version");
    }
    const invocation = this.executions.get(
      FakeStore.key(identity.ownerId, identity.tenantId, execution.invocationId),
    );
    if (
      invocation === undefined ||
      invocation.kind !== "TOOL" ||
      invocation.outcome !== "PENDING"
    ) {
      throw new ConflictError("the linked invocation cannot be settled");
    }
    const status = input.outcome.toUpperCase();
    execution.status = status;
    invocation.outcome = status;
    const result = {
      executionId,
      invocationId: execution.invocationId,
      status: input.outcome,
      version: 1,
      evidenceRef: input.evidenceRef ?? null,
      idempotencyKey: input.idempotencyKey,
      requestDigest: digest,
      replayed: false,
      committedAt: new Date().toISOString(),
    };
    this.executionReceipts.set(receiptKey, { digest, executionId, result });
    return result;
  }

  async appendMessage(identity, sessionId, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, sessionId);
    if (!this.sessions.has(key)) {
      throw new NotFoundError();
    }
    if (this.messages.some((row) => row.messageId === input.messageId)) {
      throw new ConflictError("message already exists");
    }
    const ordinal = this.messages.filter((row) => row.scope === key).length + 1;
    const stored = {
      messageId: input.messageId,
      sessionId,
      runId: input.runId ?? null,
      ordinal,
      role: input.role,
      contentRef: input.contentRef,
      provenance: input.provenance ?? null,
      sensitivity: input.sensitivity,
      createdAt: new Date().toISOString(),
      scope: key,
    };
    this.messages.push(stored);
    return stored;
  }

  async listMessages(identity, sessionId, page) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, sessionId);
    if (!this.sessions.has(key)) {
      throw new NotFoundError();
    }
    return this.messages
      .filter((row) => row.scope === key && row.ordinal > page.afterOrdinal)
      .sort((a, b) => a.ordinal - b.ordinal)
      .slice(0, page.limit);
  }

  async appendEvent(identity, runId, input) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, runId);
    const run = this.runs.get(key);
    if (run === undefined) {
      throw new NotFoundError();
    }
    if (this.events.some((row) => row.eventId === input.eventId)) {
      throw new ConflictError("event already exists");
    }
    const expected = this.events.filter((row) => row.scope === key).length + 1;
    if (input.sequence !== expected) {
      throw new ConflictError(`expected sequence ${expected}, received ${input.sequence}`);
    }
    const stored = {
      eventId: input.eventId,
      runId,
      sessionId: run.sessionId,
      sequence: input.sequence,
      type: input.type,
      schemaVersion: "1",
      occurredAt: input.occurredAt,
      actor: input.actor ?? null,
      payloadRef: input.payloadRef ?? null,
      scope: key,
    };
    this.events.push(stored);
    return stored;
  }

  async listEvents(identity, runId, page) {
    this.calls += 1;
    const key = FakeStore.key(identity.ownerId, identity.tenantId, runId);
    if (!this.runs.has(key)) {
      throw new NotFoundError();
    }
    return this.events
      .filter((row) => row.scope === key && row.sequence > page.afterSequence)
      .sort((a, b) => a.sequence - b.sequence)
      .slice(0, page.limit);
  }
}

const fixtures = new Map([
  ["fixture-token-full-a", identity()],
  ["fixture-token-read-a", identity({ scopes: ["sessions:read", "events:read"] })],
  ["fixture-token-none-a", identity({ scopes: [] })],
  ["fixture-token-alt-worker-a", identity({ subjectId: "fixture-workload-c" })],
  ["fixture-token-b", identity({ subjectId: "fixture-workload-b", ownerId: OWNER_B, tenantId: TENANT_B })],
]);

const verifier = {
  async verify(token) {
    return fixtures.get(token) ?? null;
  },
};

const handler = createServiceHandler({
  authenticator: new BearerTokenAuthenticator(verifier),
  store: new FakeStore(),
});

function auth(token = "fixture-token-full-a") {
  return { authorization: `Bearer ${token}` };
}

async function call(method, path, { headers = {}, body } = {}) {
  const response = await handler({
    method,
    path,
    headers,
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });
  let payload = null;
  try {
    payload = JSON.parse(response.body);
  } catch {
    payload = null;
  }
  return { ...response, payload };
}

function freshHandler(store, options = {}) {
  return createServiceHandler({
    authenticator: new BearerTokenAuthenticator(verifier),
    store,
    ...options,
  });
}

async function invoke(handlerUnderTest, method, path, { headers = {}, body } = {}) {
  const response = await handlerUnderTest({
    method,
    path,
    headers,
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });
  return { ...response, payload: JSON.parse(response.body) };
}

describe("health and transport", () => {
  it("serves unauthenticated readiness without secrets", async () => {
    const response = await call("GET", "/v1/health");
    assert.equal(response.status, 200);
    assert.equal(response.payload.status, "ok");
    assert.equal(response.payload.schemaVersion, 1);
    assert.equal("databaseUrl" in response.payload, false);
    assert.match(response.headers["content-type"], /application\/json/);
  });

  it("returns 404 for an unknown route", async () => {
    const response = await call("GET", "/v1/unknown", { headers: auth() });
    assert.equal(response.status, 404);
    assert.equal(response.payload.error.code, "not_found");
  });

  it("returns 405 for a wrong method on a known route", async () => {
    const response = await call("DELETE", "/v1/sessions", { headers: auth() });
    assert.equal(response.status, 405);
    assert.equal(response.payload.error.code, "method_not_allowed");
    assert.match(response.headers["allow"], /POST/);
  });

  it("rejects an unsupported declared API version", async () => {
    const response = await call("GET", "/v1/health", {
      headers: { "x-yantra-api-version": "2" },
    });
    assert.equal(response.status, 400);
    assert.equal(response.payload.error.code, "unsupported_api_version");
  });

  it("rejects an oversized body before parsing", async () => {
    const store = new FakeStore();
    const small = freshHandler(store, { maxRequestBytes: 32 });
    const response = await invoke(small, "POST", "/v1/sessions", {
      headers: auth(),
      body: { retentionPolicy: "x".repeat(64) },
    });
    assert.equal(response.status, 413);
    assert.equal(response.payload.error.code, "payload_too_large");
    assert.equal(store.calls, 0);
  });
});

describe("authentication", () => {
  it("rejects a missing authenticator without touching the store", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    const response = await invoke(service, "GET", `/v1/sessions/${SESSION_A}`);
    assert.equal(response.status, 401);
    assert.equal(response.payload.error.code, "unauthenticated");
    assert.equal(response.headers["www-authenticate"], "Bearer");
    assert.equal(store.calls, 0);
  });

  it("rejects a malformed authorization scheme", async () => {
    const response = await call("GET", `/v1/sessions/${SESSION_A}`, {
      headers: { authorization: "Basic fixture-token-full-a" },
    });
    assert.equal(response.status, 401);
  });

  it("rejects an unknown token", async () => {
    const response = await call("GET", `/v1/sessions/${SESSION_A}`, {
      headers: auth("fixture-token-unknown"),
    });
    assert.equal(response.status, 401);
  });

  it("treats a malformed verified identity as unauthenticated", async () => {
    const store = new FakeStore();
    const badVerifier = {
      async verify() {
        return { subjectId: "x", ownerId: "not-a-uuid", tenantId: TENANT_A, scopes: [] };
      },
    };
    const service = createServiceHandler({
      authenticator: new BearerTokenAuthenticator(badVerifier),
      store,
    });
    const response = await invoke(service, "GET", `/v1/sessions/${SESSION_A}`, {
      headers: auth(),
    });
    assert.equal(response.status, 401);
    assert.equal(store.calls, 0);
  });

  it("rejects a verified identity with no required scope", async () => {
    const response = await call("GET", `/v1/sessions/${SESSION_A}`, {
      headers: auth("fixture-token-none-a"),
    });
    assert.equal(response.status, 403);
    assert.equal(response.payload.error.code, "insufficient_scope");
  });

  it("maps read-only scope onto read routes only", async () => {
    const readOnly = await call("GET", `/v1/sessions/${SESSION_A}`, {
      headers: auth("fixture-token-read-a"),
    });
    assert.equal(readOnly.status, 404);

    const write = await call("POST", "/v1/sessions", {
      headers: auth("fixture-token-read-a"),
      body: { retentionPolicy: "standard" },
    });
    assert.equal(write.status, 403);
    assert.equal(write.payload.error.code, "insufficient_scope");
  });
});

describe("identity binding", () => {
  it("uses the authenticated owner/tenant, not caller JSON", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    const response = await invoke(service, "POST", "/v1/sessions", {
      headers: auth(),
      body: {
        sessionId: SESSION_A,
        retentionPolicy: "standard",
        ownerId: OWNER_A,
        tenantId: TENANT_A,
      },
    });
    assert.equal(response.status, 201);
    assert.equal(response.payload.session.ownerId, OWNER_A);
    assert.equal(response.payload.session.tenantId, TENANT_A);
  });

  it("forbids a caller that asserts a different owner", async () => {
    const response = await call("POST", "/v1/sessions", {
      headers: auth(),
      body: { retentionPolicy: "standard", ownerId: OWNER_B },
    });
    assert.equal(response.status, 403);
    assert.equal(response.payload.error.code, "identity_mismatch");
  });

  it("forbids a caller that asserts a different tenant", async () => {
    const response = await call("POST", "/v1/sessions", {
      headers: auth(),
      body: { retentionPolicy: "standard", tenantId: TENANT_B },
    });
    assert.equal(response.status, 403);
    assert.equal(response.payload.error.code, "identity_mismatch");
  });

  it("makes a foreign and an absent session indistinguishable", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    // Owned by tenant B.
    const created = await invoke(service, "POST", "/v1/sessions", {
      headers: auth("fixture-token-b"),
      body: { sessionId: SESSION_B, retentionPolicy: "standard" },
    });
    assert.equal(created.status, 201);

    const foreign = await invoke(service, "GET", `/v1/sessions/${SESSION_B}`, {
      headers: auth(),
    });
    const absent = await invoke(service, "GET", `/v1/sessions/${UNKNOWN_ID}`, {
      headers: auth(),
    });
    assert.equal(foreign.status, 404);
    assert.equal(absent.status, 404);
    assert.deepEqual(foreign.payload, absent.payload);
  });
});

describe("bounded request validation", () => {
  it("rejects malformed JSON", async () => {
    const response = await call("POST", "/v1/sessions", {
      headers: auth(),
      body: "{not json",
    });
    assert.equal(response.status, 400);
    assert.equal(response.payload.error.code, "invalid_request");
  });

  it("rejects an unknown field", async () => {
    const response = await call("POST", "/v1/sessions", {
      headers: auth(),
      body: { retentionPolicy: "standard", surprise: true },
    });
    assert.equal(response.status, 400);
    assert.match(response.payload.error.message, /unexpected field/);
  });

  it("rejects a non-UUID path segment", async () => {
    const response = await call("GET", "/v1/sessions/not-a-uuid", { headers: auth() });
    assert.equal(response.status, 400);
  });

  it("rejects an invalid message role", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth(),
      body: { sessionId: SESSION_A, retentionPolicy: "standard" },
    });
    const response = await invoke(service, "POST", `/v1/sessions/${SESSION_A}/messages`, {
      headers: auth(),
      body: {
        messageId: MESSAGE_ID,
        role: "root",
        contentRef: "artifact:sha256:abc",
        sensitivity: "internal",
      },
    });
    assert.equal(response.status, 400);
  });

  it("rejects an invalid event type and sequence", async () => {
    const store = new FakeStore();
    store.seedRun(RUN_A, SESSION_A);
    const service = freshHandler(store);

    const badType = await invoke(service, "POST", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
      body: { eventId: EVENT_ID, sequence: 1, type: "INVALID TYPE" },
    });
    assert.equal(badType.status, 400);

    const badSequence = await invoke(service, "POST", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
      body: { eventId: EVENT_ID, sequence: 0, type: "run.created" },
    });
    assert.equal(badSequence.status, 400);
  });

  it("bounds list limits", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth(),
      body: { sessionId: SESSION_A, retentionPolicy: "standard" },
    });

    const tooLarge = await invoke(service, "GET", `/v1/sessions/${SESSION_A}/messages?limit=201`, {
      headers: auth(),
    });
    assert.equal(tooLarge.status, 400);

    const badCursor = await invoke(
      service,
      "GET",
      `/v1/sessions/${SESSION_A}/messages?afterOrdinal=-1`,
      { headers: auth() },
    );
    assert.equal(badCursor.status, 400);
  });
});

describe("session, message and event semantics", () => {
  it("appends messages with strictly increasing ordinals", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth(),
      body: { sessionId: SESSION_A, retentionPolicy: "standard" },
    });

    const first = await invoke(service, "POST", `/v1/sessions/${SESSION_A}/messages`, {
      headers: auth(),
      body: {
        messageId: MESSAGE_ID,
        role: "user",
        contentRef: "artifact:sha256:one",
        sensitivity: "internal",
        provenance: "user",
      },
    });
    assert.equal(first.status, 201);
    assert.equal(first.payload.message.ordinal, 1);
    assert.equal(first.payload.message.role, "user");

    const secondId = "99999999-9999-4999-8999-999999999999";
    const second = await invoke(service, "POST", `/v1/sessions/${SESSION_A}/messages`, {
      headers: auth(),
      body: {
        messageId: secondId,
        role: "assistant",
        contentRef: "artifact:sha256:two",
        sensitivity: "internal",
      },
    });
    assert.equal(second.status, 201);
    assert.equal(second.payload.message.ordinal, 2);

    const listed = await invoke(service, "GET", `/v1/sessions/${SESSION_A}/messages`, {
      headers: auth(),
    });
    assert.equal(listed.status, 200);
    assert.equal(listed.payload.count, 2);
    assert.deepEqual(
      listed.payload.messages.map((row) => row.ordinal),
      [1, 2],
    );

    const cursor = await invoke(
      service,
      "GET",
      `/v1/sessions/${SESSION_A}/messages?afterOrdinal=1`,
      { headers: auth() },
    );
    assert.equal(cursor.payload.count, 1);
    assert.equal(cursor.payload.messages[0].ordinal, 2);
  });

  it("rejects a duplicate message id as a conflict", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth(),
      body: { sessionId: SESSION_A, retentionPolicy: "standard" },
    });
    const body = {
      messageId: MESSAGE_ID,
      role: "user",
      contentRef: "artifact:sha256:one",
      sensitivity: "internal",
    };
    assert.equal(
      (await invoke(service, "POST", `/v1/sessions/${SESSION_A}/messages`, { headers: auth(), body }))
        .status,
      201,
    );
    const duplicate = await invoke(service, "POST", `/v1/sessions/${SESSION_A}/messages`, {
      headers: auth(),
      body,
    });
    assert.equal(duplicate.status, 409);
    assert.equal(duplicate.payload.error.code, "conflict");
  });

  it("appends the next event and rejects a non-next sequence", async () => {
    const store = new FakeStore();
    store.seedRun(RUN_A, SESSION_A);
    const service = freshHandler(store);

    const first = await invoke(service, "POST", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
      body: {
        eventId: EVENT_ID,
        sequence: 1,
        type: "run.created",
        occurredAt: "2026-12-02T10:00:00Z",
      },
    });
    assert.equal(first.status, 201);
    assert.equal(first.payload.event.sequence, 1);
    assert.equal(first.payload.event.sessionId, SESSION_A);

    const skipped = await invoke(service, "POST", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
      body: {
        eventId: UNKNOWN_ID,
        sequence: 3,
        type: "run.started",
      },
    });
    assert.equal(skipped.status, 409);
    assert.equal(skipped.payload.error.code, "conflict");

    const listed = await invoke(service, "GET", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
    });
    assert.equal(listed.payload.count, 1);
    assert.equal(listed.payload.events[0].sequence, 1);
  });

  it("rejects events for a run outside the authenticated scope", async () => {
    const store = new FakeStore();
    store.seedRun(RUN_A, SESSION_A, OWNER_B, TENANT_B);
    const service = freshHandler(store);
    const response = await invoke(service, "POST", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
      body: { eventId: EVENT_ID, sequence: 1, type: "run.created" },
    });
    assert.equal(response.status, 404);
  });

  it("maps an unexpected store failure to a generic 500", async () => {
    const store = new FakeStore();
    store.getSession = async () => {
      throw new Error("connection string postgres://secret@host leaked");
    };
    const service = freshHandler(store);
    const response = await invoke(service, "GET", `/v1/sessions/${SESSION_A}`, {
      headers: auth(),
    });
    assert.equal(response.status, 500);
    assert.equal(response.payload.error.code, "internal_error");
    assert.equal(response.body.includes("secret"), false);
  });
});

async function createSessionAndRun(
  service,
  { sessionId = SESSION_A, runId = RUN_A, eventId = EVENT_ID } = {},
) {
  const session = await invoke(service, "POST", "/v1/sessions", {
    headers: auth(),
    body: { sessionId, retentionPolicy: "standard" },
  });
  assert.equal(session.status, 201);
  const run = await invoke(service, "POST", "/v1/runs", {
    headers: auth(),
    body: {
      runId,
      sessionId,
      definitionVersion: "fixture.v1",
      eventId,
      occurredAt: "2026-12-02T09:00:00Z",
    },
  });
  assert.equal(run.status, 201);
  return run.payload.run;
}

function transitionBody(overrides = {}) {
  return {
    schemaVersion: "1",
    currentState: "created",
    nextState: "ready",
    expectedVersion: 0,
    expectedEventSequence: 2,
    idempotencyKey: "transition:create:1",
    event: {
      eventId: TRANSITION_EVENT_ID,
      sequence: 2,
      type: "run.started",
      occurredAt: "2026-12-02T10:00:00Z",
    },
    ...overrides,
  };
}

describe("run creation, state read and atomic transitions", () => {
  it("creates a run with its admission event and reads state/version/cursor", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    const run = await createSessionAndRun(service);

    assert.equal(run.runId, RUN_A);
    assert.equal(run.sessionId, SESSION_A);
    assert.equal(run.ownerId, OWNER_A);
    assert.equal(run.tenantId, TENANT_A);
    assert.equal(run.state, "created");
    assert.equal(run.stateVersion, 0);
    assert.equal(run.eventCursor, 1);
    assert.equal(store.events.length, 1);
    assert.equal(store.events[0].type, "run.created");
    assert.equal(store.events[0].sequence, 1);

    const read = await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() });
    assert.equal(read.status, 200);
    assert.equal(read.payload.run.state, "created");
    assert.equal(read.payload.run.stateVersion, 0);
    assert.equal(read.payload.run.eventCursor, 1);

    const nested = await invoke(service, "POST", "/v1/runs", {
      headers: auth(),
      body: {
        runId: UNKNOWN_ID,
        sessionId: SESSION_A,
        definitionVersion: "fixture.v1",
        event: { type: "run.created" },
      },
    });
    assert.equal(nested.status, 201);
    assert.equal(nested.payload.run.eventCursor, 1);

    const ambiguous = await invoke(service, "POST", "/v1/runs", {
      headers: auth(),
      body: {
        sessionId: SESSION_A,
        definitionVersion: "fixture.v1",
        event: { type: "run.created" },
        eventId: TRANSITION_EVENT_ID,
      },
    });
    assert.equal(ambiguous.status, 400);
  });

  it("commits state, ordered event and checkpoint atomically", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);

    const checkpoint = {
      checkpointId: CHECKPOINT_ID,
      digest: "a".repeat(64),
      stateRef: `artifact:sha256:${"b".repeat(64)}`,
    };
    const transition = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ checkpoint }),
    });
    assert.equal(transition.status, 200);
    assert.equal(transition.payload.transition.state, "ready");
    assert.equal(transition.payload.transition.version, 1);
    assert.equal(transition.payload.transition.eventSequence, 2);
    assert.equal(transition.payload.transition.checkpointId, CHECKPOINT_ID);
    assert.equal(transition.payload.transition.replayed, false);
    assert.match(transition.payload.transition.requestDigest, /^[0-9a-f]{64}$/);

    const read = await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() });
    assert.equal(read.payload.run.state, "ready");
    assert.equal(read.payload.run.stateVersion, 1);
    assert.equal(read.payload.run.eventCursor, 2);

    const listed = await invoke(service, "GET", `/v1/runs/${RUN_A}/events`, {
      headers: auth(),
    });
    assert.equal(listed.payload.count, 2);
    assert.deepEqual(
      listed.payload.events.map((row) => row.sequence),
      [1, 2],
    );
    assert.equal(store.checkpoints.length, 1);
  });

  it("replays the original result only for the same key and digest", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);
    const body = transitionBody();

    const committed = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body,
    });
    assert.equal(committed.status, 200);

    const replayed = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body,
    });
    assert.equal(replayed.status, 200);
    assert.equal(replayed.payload.transition.replayed, true);
    assert.equal(replayed.payload.transition.version, committed.payload.transition.version);
    assert.equal(
      replayed.payload.transition.committedAt,
      committed.payload.transition.committedAt,
    );
    assert.equal(replayed.payload.transition.requestDigest, committed.payload.transition.requestDigest);
    assert.equal(
      (await invoke(service, "GET", `/v1/runs/${RUN_A}/events`, { headers: auth() })).payload
        .count,
      2,
    );

    const mismatched = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({
        event: { ...body.event, eventId: UNKNOWN_ID },
      }),
    });
    assert.equal(mismatched.status, 409);
    assert.equal(mismatched.payload.error.code, "conflict");
    assert.equal(
      (await invoke(service, "GET", `/v1/runs/${RUN_A}/events`, { headers: auth() })).payload
        .count,
      2,
    );
  });

  it("rejects a stale expected version without changing state or events", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);
    assert.equal(
      (
        await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
          headers: auth(),
          body: transitionBody(),
        })
      ).status,
      200,
    );

    const stale = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({
        idempotencyKey: "transition:stale:1",
        event: {
          ...transitionBody().event,
          eventId: UNKNOWN_ID,
        },
      }),
    });
    assert.equal(stale.status, 409);
    assert.equal(stale.payload.error.code, "conflict");

    const read = await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() });
    assert.equal(read.payload.run.state, "ready");
    assert.equal(read.payload.run.stateVersion, 1);
    assert.equal(read.payload.run.eventCursor, 2);
  });

  it("rejects an undocumented state edge before committing", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);

    const invalid = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ nextState: "completed" }),
    });
    assert.equal(invalid.status, 409);
    assert.equal(invalid.payload.error.code, "conflict");

    const read = await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() });
    assert.equal(read.payload.run.state, "created");
    assert.equal(read.payload.run.stateVersion, 0);
  });

  it("makes a foreign run indistinguishable from an absent one", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth("fixture-token-b"),
      body: { sessionId: SESSION_B, retentionPolicy: "standard" },
    });
    await invoke(service, "POST", "/v1/runs", {
      headers: auth("fixture-token-b"),
      body: {
        runId: RUN_A,
        sessionId: SESSION_B,
        definitionVersion: "fixture.v1",
        eventId: EVENT_ID,
      },
    });

    const foreign = await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() });
    const absent = await invoke(service, "GET", `/v1/runs/${UNKNOWN_ID}`, { headers: auth() });
    assert.equal(foreign.status, 404);
    assert.equal(absent.status, 404);
    assert.deepEqual(foreign.payload, absent.payload);

    const transition = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody(),
    });
    assert.equal(transition.status, 404);
    assert.equal(transition.payload.error.code, "not_found");
  });

  it("enforces scopes for run creation, read and transition", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);

    const read = await invoke(service, "GET", `/v1/runs/${RUN_A}`, {
      headers: auth("fixture-token-read-a"),
    });
    assert.equal(read.status, 200);

    const transition = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth("fixture-token-read-a"),
      body: transitionBody(),
    });
    assert.equal(transition.status, 403);
    assert.equal(transition.payload.error.code, "insufficient_scope");

    const create = await invoke(service, "POST", "/v1/runs", {
      headers: auth("fixture-token-read-a"),
      body: {
        sessionId: SESSION_A,
        definitionVersion: "fixture.v1",
      },
    });
    assert.equal(create.status, 403);
  });

  it("bounds transition fields and checkpoint coherence", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);

    const missingEvent = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: { ...transitionBody(), event: undefined },
    });
    assert.equal(missingEvent.status, 400);

    const sequenceMismatch = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({
        event: { ...transitionBody().event, sequence: 3 },
      }),
    });
    assert.equal(sequenceMismatch.status, 400);

    const badKey = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ idempotencyKey: "not a key" }),
    });
    assert.equal(badKey.status, 400);

    const badCheckpoint = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({
        checkpoint: { checkpointId: CHECKPOINT_ID, digest: "not-a-digest" },
      }),
    });
    assert.equal(badCheckpoint.status, 400);

    const badVersion = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ nextVersion: 9 }),
    });
    assert.equal(badVersion.status, 400);

    const pathMismatch = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ runId: UNKNOWN_ID }),
    });
    assert.equal(pathMismatch.status, 400);

    const badSchema = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({ schemaVersion: "2" }),
    });
    assert.equal(badSchema.status, 400);
    assert.equal(badSchema.payload.error.code, "unsupported_api_version");

    assert.equal(
      (await invoke(service, "GET", `/v1/runs/${RUN_A}`, { headers: auth() })).payload.run
        .stateVersion,
      0,
    );
  });
});

describe("capability negotiation and checkpoint retrieval", () => {
  it("advertises only the guarantees this service implements", async () => {
    const response = await call("GET", "/v1/capabilities", { headers: auth() });
    assert.equal(response.status, 200);
    assert.equal(response.payload.schemaVersion, "1");
    assert.deepEqual(response.payload.capabilities, {
      durable: true,
      atomicTransitions: true,
      durableEffectJournal: false,
      keywordSearch: false,
      vectorSearch: false,
      distributedLeases: false,
      schemaVersion: 1,
    });
    assert.equal(response.headers["cache-control"], "no-store");

    const wrongMethod = await call("POST", "/v1/capabilities", { headers: auth() });
    assert.equal(wrongMethod.status, 405);
    assert.equal(wrongMethod.payload.error.code, "method_not_allowed");
  });

  it("requires the run-read scope for capabilities and checkpoints", async () => {
    const capabilities = await call("GET", "/v1/capabilities", {
      headers: auth("fixture-token-none-a"),
    });
    assert.equal(capabilities.status, 403);
    assert.equal(capabilities.payload.error.code, "insufficient_scope");

    const checkpoint = await call(
      "GET",
      `/v1/runs/${RUN_A}/checkpoints/${CHECKPOINT_ID}`,
      { headers: auth("fixture-token-none-a") },
    );
    assert.equal(checkpoint.status, 403);
    assert.equal(checkpoint.payload.error.code, "insufficient_scope");
  });

  it("reads the exact committed safe boundary without an identity echo", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await createSessionAndRun(service);
    const transition = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth(),
      body: transitionBody({
        checkpoint: { checkpointId: CHECKPOINT_ID, digest: "a".repeat(64) },
      }),
    });
    assert.equal(transition.status, 200);

    const read = await invoke(
      service,
      "GET",
      `/v1/runs/${RUN_A}/checkpoints/${CHECKPOINT_ID}`,
      { headers: auth() },
    );
    assert.equal(read.status, 200);
    assert.equal(read.payload.schemaVersion, "1");
    assert.equal(read.payload.checkpoint.checkpointId, CHECKPOINT_ID);
    assert.equal(read.payload.checkpoint.runId, RUN_A);
    assert.equal(read.payload.checkpoint.stateVersion, 1);
    assert.equal(read.payload.checkpoint.eventCursor, 2);
    assert.equal(read.payload.checkpoint.digest, "a".repeat(64));
    assert.equal(read.payload.checkpoint.stateRef, null);
    assert.equal(typeof read.payload.checkpoint.createdAt, "string");
    assert.equal("ownerId" in read.payload.checkpoint, false);
    assert.equal("tenantId" in read.payload.checkpoint, false);

    // The same identifier under a different run boundary is not found.
    const wrongRun = await invoke(
      service,
      "GET",
      `/v1/runs/${UNKNOWN_ID}/checkpoints/${CHECKPOINT_ID}`,
      { headers: auth() },
    );
    assert.equal(wrongRun.status, 404);

    // A non-UUID path segment is a structural error, not a lookup.
    const malformed = await invoke(
      service,
      "GET",
      `/v1/runs/${RUN_A}/checkpoints/not-a-uuid`,
      { headers: auth() },
    );
    assert.equal(malformed.status, 400);
    assert.equal(malformed.payload.error.code, "invalid_request");
  });

  it("makes a foreign checkpoint indistinguishable from an absent one", async () => {
    const store = new FakeStore();
    const service = freshHandler(store);
    await invoke(service, "POST", "/v1/sessions", {
      headers: auth("fixture-token-b"),
      body: { sessionId: SESSION_B, retentionPolicy: "standard" },
    });
    await invoke(service, "POST", "/v1/runs", {
      headers: auth("fixture-token-b"),
      body: {
        runId: RUN_A,
        sessionId: SESSION_B,
        definitionVersion: "fixture.v1",
        eventId: EVENT_ID,
      },
    });
    const committed = await invoke(service, "POST", `/v1/runs/${RUN_A}/transitions`, {
      headers: auth("fixture-token-b"),
      body: transitionBody({
        checkpoint: {
          checkpointId: CHECKPOINT_ID,
          digest: "a".repeat(64),
          stateRef: `artifact:sha256:${"b".repeat(64)}`,
        },
      }),
    });
    assert.equal(committed.status, 200);

    const foreign = await invoke(
      service,
      "GET",
      `/v1/runs/${RUN_A}/checkpoints/${CHECKPOINT_ID}`,
      { headers: auth() },
    );
    const absent = await invoke(
      service,
      "GET",
      `/v1/runs/${UNKNOWN_ID}/checkpoints/${CHECKPOINT_ID}`,
      { headers: auth() },
    );
    assert.equal(foreign.status, 404);
    assert.equal(absent.status, 404);
    assert.deepEqual(foreign.payload, absent.payload);
  });
});

describe("fenced worker leases", () => {
  const TASK_A = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
  const ABSENT_TASK = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";

  function leaseBody(overrides = {}) {
    return { action: "claim", taskId: TASK_A, durationSeconds: 300, ...overrides };
  }

  async function claim(service, token = "fixture-token-full-a", overrides = {}) {
    return invoke(service, "POST", "/v1/workers/leases", {
      headers: auth(token),
      body: leaseBody(overrides),
    });
  }

  it("requires the dedicated lease scope and takes no worker identity from the body", async () => {
    const store = new FakeStore();
    store.seedTask(TASK_A);
    const service = freshHandler(store);

    const denied = await claim(service, "fixture-token-read-a");
    assert.equal(denied.status, 403);
    assert.equal(denied.payload.error.code, "insufficient_scope");

    const smuggled = await claim(service, "fixture-token-full-a", { workerId: "somebody-else" });
    assert.equal(smuggled.status, 400);
    assert.equal(smuggled.payload.error.code, "invalid_request");

    const foreignOwner = await claim(service, "fixture-token-full-a", { ownerId: OWNER_B });
    assert.equal(foreignOwner.status, 403);
    assert.equal(foreignOwner.payload.error.code, "identity_mismatch");

    const claimed = await claim(service, "fixture-token-full-a", {
      schemaVersion: "yantra.worker-lease.v1",
    });
    assert.equal(claimed.status, 200);
    assert.equal(claimed.payload.schemaVersion, "1");
    assert.deepEqual(Object.keys(claimed.payload.lease).sort(), [
      "action",
      "expiresAt",
      "fencingVersion",
      "leaseId",
      "taskId",
      "workerId",
    ]);
    assert.equal(claimed.payload.lease.taskId, TASK_A);
    assert.equal(claimed.payload.lease.workerId, "fixture-workload-a");
    assert.equal(claimed.payload.lease.fencingVersion, 1);
    assert.equal(claimed.payload.lease.action, "claimed");
    assert.equal(typeof claimed.payload.lease.expiresAt, "string");
    assert.equal(claimed.payload.lease.ownerId, undefined);
    assert.equal(claimed.payload.lease.tenantId, undefined);
  });

  it("renews only the active exact worker and fence, then advances fencing after expiry", async () => {
    const store = new FakeStore();
    store.seedTask(TASK_A);
    const service = freshHandler(store);

    const claimed = await claim(service);
    assert.equal(claimed.status, 200);
    const { leaseId, fencingVersion } = claimed.payload.lease;

    const renewed = await claim(service, "fixture-token-full-a", {
      action: "renew",
      fencingVersion,
    });
    assert.equal(renewed.status, 200);
    assert.equal(renewed.payload.lease.action, "renewed");
    assert.equal(renewed.payload.lease.leaseId, leaseId);
    assert.equal(renewed.payload.lease.fencingVersion, fencingVersion);

    const futureFence = await claim(service, "fixture-token-full-a", {
      action: "renew",
      fencingVersion: fencingVersion + 1,
    });
    assert.equal(futureFence.status, 409);
    assert.equal(futureFence.payload.error.code, "conflict");

    const wrongWorker = await claim(service, "fixture-token-alt-worker-a", {
      action: "renew",
      fencingVersion,
    });
    assert.equal(wrongWorker.status, 409);

    const foreignScope = await claim(service, "fixture-token-b", {
      action: "renew",
      fencingVersion,
    });
    assert.equal(foreignScope.status, 404);

    const steal = await claim(service, "fixture-token-alt-worker-a");
    assert.equal(steal.status, 409);

    store.expireLease(leaseId);
    const expiredRenew = await claim(service, "fixture-token-full-a", {
      action: "renew",
      fencingVersion,
    });
    assert.equal(expiredRenew.status, 409);

    const takeover = await claim(service, "fixture-token-alt-worker-a");
    assert.equal(takeover.status, 200);
    assert.equal(takeover.payload.lease.action, "claimed");
    assert.equal(takeover.payload.lease.fencingVersion, fencingVersion + 1);
    assert.equal(takeover.payload.lease.workerId, "fixture-workload-c");

    const staleRenew = await claim(service, "fixture-token-full-a", {
      action: "renew",
      fencingVersion,
    });
    assert.equal(staleRenew.status, 409);
  });

  it("bounds the action, duration and fence combination", async () => {
    const store = new FakeStore();
    store.seedTask(TASK_A);
    const service = freshHandler(store);

    const cases = [
      { label: "unknown action", body: leaseBody({ action: "steal" }), code: "invalid_request" },
      { label: "zero duration", body: leaseBody({ durationSeconds: 0 }), code: "invalid_request" },
      { label: "over-long duration", body: leaseBody({ durationSeconds: 3601 }), code: "invalid_request" },
      {
        label: "renew without fence",
        body: leaseBody({ action: "renew" }),
        code: "invalid_request",
      },
      {
        label: "claim with fence",
        body: leaseBody({ fencingVersion: 1 }),
        code: "invalid_request",
      },
      {
        label: "unsupported payload version",
        body: leaseBody({ schemaVersion: "2" }),
        code: "unsupported_api_version",
      },
    ];
    for (const testCase of cases) {
      const response = await invoke(service, "POST", "/v1/workers/leases", {
        headers: auth(),
        body: testCase.body,
      });
      assert.equal(response.status, 400, testCase.label);
      assert.equal(response.payload.error.code, testCase.code, testCase.label);
    }

    // A GET on the known lease route is a method error, not a lookup.
    const wrongMethod = await invoke(service, "GET", "/v1/workers/leases", {
      headers: auth(),
    });
    assert.equal(wrongMethod.status, 405);
    assert.equal(wrongMethod.payload.error.code, "method_not_allowed");
  });

  it("makes a foreign and an absent task indistinguishable", async () => {
    const store = new FakeStore();
    store.seedTask(TASK_A);
    const service = freshHandler(store);

    const foreign = await claim(service, "fixture-token-b");
    const absent = await claim(service, "fixture-token-full-a", { taskId: ABSENT_TASK });
    assert.equal(foreign.status, 404);
    assert.equal(absent.status, 404);
    assert.deepEqual(foreign.payload, absent.payload);
  });
});

describe("tool execution outcome settlement", () => {
  const EXECUTION_A = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1";
  const INVOCATION_A = "ffffffff-ffff-4fff-8fff-fffffffffff1";
  const ABSENT_EXECUTION = "dddddddd-dddd-4ddd-8ddd-ddddddddddd3";

  function outcomeBody(overrides = {}) {
    return {
      schemaVersion: "yantra.execution-outcome.v1",
      outcome: "failed",
      expectedVersion: 0,
      idempotencyKey: "fixture:outcome:failed",
      ...overrides,
    };
  }

  async function settle(service, token = "fixture-token-full-a", overrides = {}, executionId = EXECUTION_A) {
    return invoke(service, "POST", `/v1/executions/${executionId}/outcome`, {
      headers: auth(token),
      body: outcomeBody(overrides),
    });
  }

  it("requires the dedicated settlement scope and refuses unproven success", async () => {
    const store = new FakeStore();
    store.seedExecution(EXECUTION_A, INVOCATION_A);
    const service = freshHandler(store);

    const denied = await settle(service, "fixture-token-read-a");
    assert.equal(denied.status, 403);
    assert.equal(denied.payload.error.code, "insufficient_scope");

    const foreignOwner = await settle(service, "fixture-token-full-a", { ownerId: OWNER_B });
    assert.equal(foreignOwner.status, 403);
    assert.equal(foreignOwner.payload.error.code, "identity_mismatch");

    // A raw success flag or payload path is not a settlement contract.
    const smuggled = await settle(service, "fixture-token-full-a", {
      success: true,
      payload: { raw: "evidence" },
    });
    assert.equal(smuggled.status, 400);
    assert.equal(smuggled.payload.error.code, "invalid_request");

    const noEvidence = await settle(service, "fixture-token-full-a", {
      outcome: "succeeded",
    });
    assert.equal(noEvidence.status, 400);
    assert.equal(noEvidence.payload.error.code, "invalid_request");

    // Even a bounded evidence pointer cannot prove success without a trusted
    // outcome recorder, so the store fails closed and leaves it dispatched.
    const unproven = await settle(service, "fixture-token-full-a", {
      outcome: "succeeded",
      evidenceRef: `artifact:sha256:${"a".repeat(64)}`,
      idempotencyKey: "fixture:outcome:unproven",
    });
    assert.equal(unproven.status, 409);
    assert.equal(unproven.payload.error.code, "conflict");
    assert.equal(store.executions.get(FakeStore.key(OWNER_A, TENANT_A, EXECUTION_A)).status, "DISPATCHED");
  });

  it("settles failed and unknown distinctly, replays exactly and rejects changes", async () => {
    const store = new FakeStore();
    store.seedExecution(EXECUTION_A, INVOCATION_A);
    const service = freshHandler(store);

    const first = await settle(service);
    assert.equal(first.status, 200);
    assert.equal(first.payload.schemaVersion, "1");
    assert.deepEqual(Object.keys(first.payload.outcome).sort(), [
      "committedAt",
      "evidenceRef",
      "executionId",
      "idempotencyKey",
      "invocationId",
      "replayed",
      "requestDigest",
      "status",
      "version",
    ]);
    assert.equal(first.payload.outcome.status, "failed");
    assert.equal(first.payload.outcome.version, 1);
    assert.equal(first.payload.outcome.replayed, false);
    assert.equal(first.payload.outcome.evidenceRef, null);
    assert.equal(store.executions.get(FakeStore.key(OWNER_A, TENANT_A, INVOCATION_A)).outcome, "FAILED");

    const replay = await settle(service);
    assert.equal(replay.status, 200);
    assert.equal(replay.payload.outcome.replayed, true);
    assert.equal(replay.payload.outcome.committedAt, first.payload.outcome.committedAt);
    assert.equal(replay.payload.outcome.requestDigest, first.payload.outcome.requestDigest);

    // Same key, changed outcome/digest: conflict.
    const changed = await settle(service, "fixture-token-full-a", { outcome: "unknown" });
    assert.equal(changed.status, 409);

    // A new key cannot reopen the terminal settlement.
    const reopen = await settle(service, "fixture-token-full-a", {
      idempotencyKey: "fixture:outcome:reopen",
      outcome: "unknown",
    });
    assert.equal(reopen.status, 409);

    // Unknown is its own terminal outcome, distinguishable from failed.
    const otherExecution = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee2";
    const otherInvocation = "ffffffff-ffff-4fff-8fff-fffffffffff2";
    store.seedExecution(otherExecution, otherInvocation);
    const unknown = await settle(
      service,
      "fixture-token-full-a",
      { idempotencyKey: "fixture:outcome:unknown", outcome: "unknown" },
      otherExecution,
    );
    assert.equal(unknown.status, 200);
    assert.equal(unknown.payload.outcome.status, "unknown");
    assert.equal(unknown.payload.outcome.version, 1);
    assert.equal(store.executions.get(FakeStore.key(OWNER_A, TENANT_A, otherInvocation)).outcome, "UNKNOWN");
  });

  it("rejects stale versions, non-tool invocations and terminal executions", async () => {
    const store = new FakeStore();
    store.seedExecution(EXECUTION_A, INVOCATION_A);
    const service = freshHandler(store);

    const stale = await settle(service, "fixture-token-full-a", { expectedVersion: 1 });
    assert.equal(stale.status, 409);

    const notToolExecution = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee3";
    store.seedExecution(notToolExecution, "ffffffff-ffff-4fff-8fff-fffffffffff3", { kind: "MODEL" });
    const notTool = await settle(
      service,
      "fixture-token-full-a",
      { idempotencyKey: "fixture:outcome:not-tool" },
      notToolExecution,
    );
    assert.equal(notTool.status, 409);

    const terminalExecution = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee4";
    store.seedExecution(terminalExecution, "ffffffff-ffff-4fff-8fff-fffffffffff4", { status: "SUCCEEDED" });
    const terminal = await settle(
      service,
      "fixture-token-full-a",
      { idempotencyKey: "fixture:outcome:terminal" },
      terminalExecution,
    );
    assert.equal(terminal.status, 409);
  });

  it("bounds the outcome, version and identity fields", async () => {
    const store = new FakeStore();
    store.seedExecution(EXECUTION_A, INVOCATION_A);
    const service = freshHandler(store);

    const cases = [
      { label: "unknown outcome", body: outcomeBody({ outcome: "maybe" }) },
      { label: "negative version", body: outcomeBody({ expectedVersion: -1 }) },
      { label: "missing key", body: outcomeBody({ idempotencyKey: undefined }) },
      {
        label: "evidence on failure",
        body: outcomeBody({ evidenceRef: `artifact:sha256:${"a".repeat(64)}` }),
      },
      { label: "unsupported version", body: outcomeBody({ schemaVersion: "2" }) },
    ];
    for (const testCase of cases) {
      const response = await invoke(service, "POST", `/v1/executions/${EXECUTION_A}/outcome`, {
        headers: auth(),
        body: testCase.body,
      });
      assert.equal(response.status, 400, testCase.label);
    }

    const wrongMethod = await invoke(service, "GET", `/v1/executions/${EXECUTION_A}/outcome`, {
      headers: auth(),
    });
    assert.equal(wrongMethod.status, 405);
  });

  it("makes a foreign and an absent execution indistinguishable", async () => {
    const store = new FakeStore();
    store.seedExecution(EXECUTION_A, INVOCATION_A);
    const service = freshHandler(store);

    const foreign = await settle(service, "fixture-token-b", { idempotencyKey: "fixture:outcome:foreign" });
    const absent = await settle(
      service,
      "fixture-token-full-a",
      { idempotencyKey: "fixture:outcome:absent" },
      ABSENT_EXECUTION,
    );
    assert.equal(foreign.status, 404);
    assert.equal(absent.status, 404);
    assert.deepEqual(foreign.payload, absent.payload);
  });
});
