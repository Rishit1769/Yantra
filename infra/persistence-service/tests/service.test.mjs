// Focused tests for the authenticated persistence service.
//
// These exercise the exact production handler with fixture workload identities
// and a narrow in-memory fake store. They never open PostgreSQL, never use a
// real credential and never listen on a socket. Live PostgreSQL behaviour is
// deliberately not asserted here; see docs/database/persistence-service.md.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  ConflictError,
  createServiceHandler,
  NotFoundError,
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
const UNKNOWN_ID = "88888888-8888-4888-8888-888888888888";

const ALL_SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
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
    this.calls = 0;
  }

  static key(ownerId, tenantId, id) {
    return `${ownerId}/${tenantId}/${id}`;
  }

  seedRun(runId, sessionId, ownerId = OWNER_A, tenantId = TENANT_A) {
    this.runs.set(FakeStore.key(ownerId, tenantId, runId), { runId, sessionId });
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
