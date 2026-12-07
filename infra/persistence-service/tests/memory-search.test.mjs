// Focused tests for POST /v1/memory/search.
//
// They exercise the exact production handler with fixture workload identities
// and an in-memory fake of the optional host-owned protected-retrieval port.
// They never open PostgreSQL, never read protected content, never call an
// embedding model and never use a real credential. The point of the suite is the
// fail-closed contract: missing authority, foreign scope, expired or
// retention-disabled candidates and unverifiable scores must not produce a hit
// and must not leak the query or content.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  createServiceHandler,
  PERSISTENCE_CAPABILITIES,
} from "../dist/src/index.js";

const OWNER_A = "11111111-1111-4111-8111-111111111111";
const TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const RECORD = "aaaaaaa5-aaaa-4aaa-8aaa-aaaaaaaaaaa5";
const RECORD_2 = "bbbbbbb5-bbbb-4bbb-8bbb-bbbbbbbbbbb5";
const FUTURE = "2027-01-01T00:00:00.000Z";
const PAST = "2020-01-01T00:00:00.000Z";

const ALL_SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
  "leases:write",
  "executions:write",
  "effects:write",
  "memory:read",
];

function identity(overrides = {}) {
  return {
    subjectId: "fixture-memory-reader",
    ownerId: OWNER_A,
    tenantId: TENANT_A,
    scopes: ALL_SCOPES,
    ...overrides,
  };
}

const fixtures = new Map([
  ["token-full", identity()],
  ["token-no-memory", identity({ scopes: ALL_SCOPES.filter((scope) => scope !== "memory:read") })],
  ["token-foreign", identity({ ownerId: OWNER_B, tenantId: TENANT_B })],
]);

const verifier = {
  async verify(token) {
    return fixtures.get(token) ?? null;
  },
};

const auth = (token = "token-full") => ({ authorization: `Bearer ${token}` });

function baseBody(overrides = {}) {
  return { query: "fixture query", maxResults: 5, tokenBudget: 1024, ...overrides };
}

function hit(overrides = {}) {
  return {
    recordId: RECORD,
    ownerId: OWNER_A,
    tenantId: TENANT_A,
    score: 0.5,
    scoreType: "keyword",
    sourceRefs: ["session:33333333-3333-4333-8333-333333333333"],
    snippet: "bounded snippet",
    confidence: 0.7,
    retentionActive: true,
    expiresAt: FUTURE,
    ...overrides,
  };
}

class FakeStore {
  constructor(hits = [hit()], purpose = "fixture.retrieval") {
    this.hits = hits;
    this.purpose = purpose;
    this.calls = 0;
    this.lastIdentity = null;
    this.lastInput = null;
  }

  async searchMemory(identityArg, input) {
    this.calls += 1;
    this.lastIdentity = identityArg;
    this.lastInput = input;
    return { purpose: this.purpose, hits: this.hits };
  }
}

function handlerFor(store) {
  return createServiceHandler({
    authenticator: new BearerTokenAuthenticator(verifier),
    store,
  });
}

async function call(service, body, token = "token-full", method = "POST") {
  const response = await service({
    method,
    path: "/v1/memory/search",
    headers: auth(token),
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });
  return { response, payload: JSON.parse(response.body) };
}

describe("POST /v1/memory/search", () => {
  it("requires the dedicated memory:read scope", async () => {
    const store = new FakeStore();
    const service = handlerFor(store);

    const missingBearer = await service({
      method: "POST",
      path: "/v1/memory/search",
      headers: {},
    });
    assert.equal(missingBearer.status, 401);

    const { response, payload } = await call(service, baseBody(), "token-no-memory");
    assert.equal(response.status, 403);
    assert.equal(payload.error.code, "insufficient_scope");
    assert.equal(store.calls, 0);
  });

  it("fails closed when the deployment has no protected retrieval port", async () => {
    const service = handlerFor({});
    const { response, payload } = await call(service, baseBody({ query: "zebra-secret-query" }));
    assert.equal(response.status, 503);
    assert.equal(payload.error.code, "persistence_unavailable");
    assert.ok(!response.body.includes("zebra-secret-query"));
  });

  it("derives owner and tenant from the verified identity and ignores a matching assertion", async () => {
    const store = new FakeStore();
    const service = handlerFor(store);

    const { response, payload } = await call(
      service,
      baseBody({ ownerId: OWNER_A, tenantId: TENANT_A }),
    );
    assert.equal(response.status, 200);
    assert.equal(payload.schemaVersion, "1");
    assert.equal(payload.search.strategy, "keyword");
    assert.equal(payload.search.purpose, "fixture.retrieval");
    assert.equal(payload.search.count, 1);
    assert.deepEqual(Object.keys(payload.search.hits[0]).sort(), [
      "confidence",
      "recordId",
      "score",
      "scoreType",
      "snippet",
      "sourceRefs",
    ]);
    assert.equal(store.lastIdentity.ownerId, OWNER_A);
    assert.equal(store.lastIdentity.tenantId, TENANT_A);
  });

  it("rejects a body assertion for another scope", async () => {
    const store = new FakeStore();
    const service = handlerFor(store);

    const { response, payload } = await call(service, baseBody({ ownerId: OWNER_B }));
    assert.equal(response.status, 403);
    assert.equal(payload.error.code, "identity_mismatch");
    assert.equal(store.calls, 0);
  });

  it("fails closed on a foreign-scope candidate without leaking content", async () => {
    const store = new FakeStore([
      hit({ ownerId: OWNER_B, tenantId: TENANT_B, snippet: "leaky-content" }),
    ]);
    const service = handlerFor(store);
    const { response, payload } = await call(service, baseBody({ query: "zebra-secret-query" }));
    assert.equal(response.status, 503);
    assert.equal(payload.error.code, "persistence_unavailable");
    assert.ok(!response.body.includes("leaky-content"));
    assert.ok(!response.body.includes("zebra-secret-query"));
  });

  it("fails closed on an expired candidate", async () => {
    const service = handlerFor(new FakeStore([hit({ expiresAt: PAST })]));
    const { response } = await call(service, baseBody());
    assert.equal(response.status, 503);
  });

  it("fails closed when retention is disabled", async () => {
    const service = handlerFor(new FakeStore([hit({ retentionActive: false })]));
    const { response } = await call(service, baseBody());
    assert.equal(response.status, 503);
  });

  it("fails closed on an unverified score type or out-of-range score", async () => {
    const badType = handlerFor(new FakeStore([hit({ scoreType: "vector" })]));
    assert.equal((await call(badType, baseBody())).response.status, 503);

    const badScore = handlerFor(new FakeStore([hit({ score: 2 })]));
    assert.equal((await call(badScore, baseBody())).response.status, 503);

    const badConfidence = handlerFor(new FakeStore([hit({ confidence: -1 })]));
    assert.equal((await call(badConfidence, baseBody())).response.status, 503);
  });

  it("never returns more hits than maxResults", async () => {
    const service = handlerFor(new FakeStore([hit(), hit({ recordId: RECORD_2 })]));
    const { response } = await call(service, baseBody({ maxResults: 1 }));
    assert.equal(response.status, 503);
  });

  it("rejects duplicate record ids", async () => {
    const service = handlerFor(new FakeStore([hit(), hit()]));
    const { response } = await call(service, baseBody());
    assert.equal(response.status, 503);
  });

  it("enforces the returned snippet budget", async () => {
    const service = handlerFor(new FakeStore([hit({ snippet: "x".repeat(200) })]));
    const { response } = await call(service, baseBody({ tokenBudget: 8 }));
    assert.equal(response.status, 503);
  });

  it("rejects invalid, overlong or unauthorised request fields", async () => {
    const service = handlerFor(new FakeStore());

    assert.equal((await call(service, baseBody({ query: "" }))).response.status, 400);
    assert.equal(
      (await call(service, baseBody({ query: "x".repeat(600) }))).response.status,
      400,
    );
    assert.equal((await call(service, baseBody({ query: "\u0000bad" }))).response.status, 400);
    assert.equal((await call(service, baseBody({ maxResults: 0 }))).response.status, 400);
    assert.equal((await call(service, baseBody({ maxResults: 51 }))).response.status, 400);
    assert.equal((await call(service, baseBody({ tokenBudget: 7 }))).response.status, 400);
    assert.equal(
      (await call(service, baseBody({ allowedKinds: [] }))).response.status,
      400,
    );
    assert.equal(
      (await call(service, baseBody({ scopeRefs: ["not-a-ref"] }))).response.status,
      400,
    );
    assert.equal(
      (await call(service, baseBody({ timeFilter: { before: "not-a-time" } }))).response.status,
      400,
    );
    assert.equal(
      (
        await call(
          service,
          baseBody({ timeFilter: { after: "2026-06-01T00:00:00.000Z", before: "2026-01-01T00:00:00.000Z" } }),
        )
      ).response.status,
      400,
    );
    assert.equal(
      (await call(service, baseBody({ searchStrategy: "vector" }))).response.status,
      400,
    );
    assert.equal(
      (await call(service, baseBody({ contentRef: "memory:secret" }))).response.status,
      400,
    );
  });

  it("keeps keywordSearch advertised as false", () => {
    assert.equal(PERSISTENCE_CAPABILITIES.keywordSearch, false);
  });
});
