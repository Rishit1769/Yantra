// Focused tests for POST /v1/effects/authorize-attempt.
//
// They exercise the exact production handler with a fixture workload identity
// and an in-memory fake of the optional effect-authorization capability. They
// never open PostgreSQL, never listen on a socket, never dispatch an external
// effect and never use a real credential. Live transaction-A semantics
// (row locks, database clock, live policy sampling) stay in
// tests/effect-transaction-a.test.mjs and the opt-in PostgreSQL fixture.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  ConflictError,
  createServiceHandler,
  ForbiddenError,
  NotFoundError,
  PersistenceUnavailableError,
} from "../dist/src/index.js";

const OWNER_A = "11111111-1111-4111-8111-111111111111";
const TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const EFFECT = "aaaaaaa3-aaaa-4aaa-8aaa-aaaaaaaaaaa3";
const RUN = "55555555-5555-4555-8555-555555555555";
const TASK = "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
const EXECUTION = "aaaaaaa2-aaaa-4aaa-8aaa-aaaaaaaaaaa2";
const INVOCATION = "bbbbbbb2-bbbb-4bbb-8bbb-bbbbbbbbbbb2";
const APPROVAL = "ccccccc3-cccc-4ccc-8ccc-ccccccccccc3";
const LEASE = "bbbbbbb1-bbbb-4bbb-8bbb-bbbbbbbbbbb1";
const CLAIM = "ddddddd4-dddd-4ddd-8ddd-ddddddddddd4";
const EVENT = "99999999-9999-4999-8999-999999999994";
const PROPOSAL_DIGEST = "a".repeat(64);
const DISPATCH_CLAIM_HASH = "b".repeat(64);
const ISO = "2026-12-02T00:00:00.000Z";
const CLAIM_EXPIRES = "2026-12-02T00:00:10.000Z";

const ALL_SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
  "leases:write",
  "executions:write",
  "effects:write",
];

function identity(overrides = {}) {
  return {
    subjectId: "fixture-effect-worker",
    ownerId: OWNER_A,
    tenantId: TENANT_A,
    scopes: ALL_SCOPES,
    ...overrides,
  };
}

const fixtures = new Map([
  ["fixture-token-full", identity()],
  ["fixture-token-other", identity({ scopes: ALL_SCOPES.filter((scope) => scope !== "effects:write") })],
  ["fixture-token-b", identity({ subjectId: "fixture-other-worker", ownerId: OWNER_B, tenantId: TENANT_B })],
]);

const verifier = {
  async verify(token) {
    return fixtures.get(token) ?? null;
  },
};

// A minimal adapter: only the methods this suite can reach are implemented.
class FakeEffectStore {
  constructor() {
    this.mode = "ok";
    this.authorizeCalls = 0;
    this.dispatchAttempts = 0;
    this.lastIdentity = null;
    this.lastInput = null;
  }

  async getSession() {
    throw new NotFoundError();
  }

  async authorizeEffectAttempt(identityUnderTest, input) {
    this.authorizeCalls += 1;
    this.lastIdentity = identityUnderTest;
    this.lastInput = input;
    if (this.mode === "stale") {
      throw new ForbiddenError("effect_denied", "the dispatch claim has expired");
    }
    if (this.mode === "foreign") {
      throw new NotFoundError();
    }
    if (this.mode === "conflict") {
      throw new ConflictError("effect version conflict");
    }
    if (this.mode === "unavailable") {
      throw new PersistenceUnavailableError();
    }
    return {
      effectId: input.effectId,
      effectState: "AUTHORIZED",
      attemptNumber: 1,
      invocationId: INVOCATION,
      executionId: input.executionId,
      approvalId: input.approvalId,
      approvalConsumedAt: ISO,
      dispatchClaimHash: input.claim.dispatchClaimHash,
      claimId: input.claim.claimId,
      claimIssuedAt: input.claim.issuedAt,
      claimExpiresAt: input.claim.expiresAt,
      policyVersion: input.policyVersion,
      proposalDigest: input.proposalDigest,
      target: input.target,
      operation: input.operation,
      accountRef: input.accountRef ?? null,
      idempotencyRef: input.idempotencyRef,
      leaseId: input.leaseId,
      fencingVersion: input.fencingVersion,
      workerId: identityUnderTest.subjectId,
      eventId: input.eventId,
      eventSequence: 2,
      committedVersion: 1,
      committedAt: ISO,
    };
  }
}

function admissionBody(overrides = {}) {
  return {
    effectId: EFFECT,
    runId: RUN,
    taskId: TASK,
    executionId: EXECUTION,
    approvalId: APPROVAL,
    proposalDigest: PROPOSAL_DIGEST,
    target: "artifact:provider/account",
    operation: "send",
    policyVersion: "policy.v7",
    idempotencyRef: "idem:attempt:1",
    expectedVersion: 0,
    leaseId: LEASE,
    fencingVersion: 3,
    claim: {
      claimId: CLAIM,
      dispatchClaimHash: DISPATCH_CLAIM_HASH,
      issuedAt: ISO,
      expiresAt: CLAIM_EXPIRES,
    },
    eventId: EVENT,
    ...overrides,
  };
}

const handler = createServiceHandler({
  authenticator: new BearerTokenAuthenticator(verifier),
  store: new FakeEffectStore(),
});

function auth(token = "fixture-token-full") {
  return { authorization: `Bearer ${token}` };
}

async function call(service, { token = "fixture-token-full", body, headers = {} } = {}) {
  const response = await service({
    method: "POST",
    path: "/v1/effects/authorize-attempt",
    headers: { ...(token === null ? {} : auth(token)), ...headers },
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });
  return { ...response, payload: JSON.parse(response.body) };
}

function freshStore() {
  const store = new FakeEffectStore();
  return { store, service: createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store }) };
}

describe("effect attempt authorization route", () => {
  it("requires the dedicated effect-write scope and authenticates first", async () => {
    const { store, service } = freshStore();

    const anonymous = await call(service, { token: null, body: admissionBody() });
    assert.equal(anonymous.status, 401);
    assert.equal(anonymous.payload.error.code, "unauthenticated");
    assert.equal(store.authorizeCalls, 0);

    const denied = await call(service, { token: "fixture-token-other", body: admissionBody() });
    assert.equal(denied.status, 403);
    assert.equal(denied.payload.error.code, "insufficient_scope");
    assert.equal(store.authorizeCalls, 0);

    const wrongMethod = await service({
      method: "GET",
      path: "/v1/effects/authorize-attempt",
      headers: auth(),
    });
    assert.equal(wrongMethod.status, 405);
    assert.equal(JSON.parse(wrongMethod.body).error.code, "method_not_allowed");
  });

  it("rejects a foreign owner assertion and keeps owner/tenant out of the store input", async () => {
    const { store, service } = freshStore();

    const foreign = await call(service, { body: admissionBody({ ownerId: OWNER_B }) });
    assert.equal(foreign.status, 403);
    assert.equal(foreign.payload.error.code, "identity_mismatch");
    assert.equal(store.authorizeCalls, 0);

    const foreignTenant = await call(service, { body: admissionBody({ tenantId: TENANT_B }) });
    assert.equal(foreignTenant.status, 403);
    assert.equal(foreignTenant.payload.error.code, "identity_mismatch");

    const accepted = await call(service, {
      body: admissionBody({ ownerId: OWNER_A, tenantId: TENANT_A }),
    });
    assert.equal(accepted.status, 200);
    assert.equal(store.lastIdentity.ownerId, OWNER_A);
    assert.equal(store.lastIdentity.tenantId, TENANT_A);
    assert.equal("ownerId" in store.lastInput, false);
    assert.equal("tenantId" in store.lastInput, false);
  });

  it("commits the healthy authorized path and returns only a minimal confirmation", async () => {
    const { store, service } = freshStore();

    const response = await call(service, { body: admissionBody() });
    assert.equal(response.status, 200);
    assert.equal(response.headers["cache-control"], "no-store");
    assert.equal(response.payload.schemaVersion, "1");

    const authorization = response.payload.authorization;
    assert.deepEqual(Object.keys(authorization).sort(), [
      "approvalConsumedAt",
      "approvalId",
      "attemptNumber",
      "committedAt",
      "committedVersion",
      "effectId",
      "effectState",
      "eventId",
      "eventSequence",
      "executionId",
      "idempotencyRef",
      "policyVersion",
      "proposalDigest",
    ]);
    assert.equal(authorization.effectId, EFFECT);
    assert.equal(authorization.effectState, "AUTHORIZED");
    assert.equal(authorization.attemptNumber, 1);
    assert.equal(authorization.eventId, EVENT);

    // No usable dispatch permit, claim material or private journal/evidence row
    // may be surfaced by the public confirmation.
    for (const forbidden of [
      "claim",
      "claimId",
      "dispatchClaimHash",
      "claimIssuedAt",
      "claimExpiresAt",
      "invocationId",
      "leaseId",
      "fencingVersion",
      "workerId",
      "ownerId",
      "tenantId",
      "target",
      "accountRef",
    ]) {
      assert.equal(forbidden in authorization, false, `confirmation leaked ${forbidden}`);
    }
    assert.equal(store.lastInput.claim.claimId, CLAIM);
    assert.equal(store.lastInput.claim.dispatchClaimHash, DISPATCH_CLAIM_HASH);

    // The route authorizes only: it never dispatches and never records a receipt.
    assert.equal(store.dispatchAttempts, 0);
  });

  it("rejects stale or foreign authority with the committed error taxonomy", async () => {
    const { store, service } = freshStore();

    store.mode = "stale";
    const stale = await call(service, { body: admissionBody() });
    assert.equal(stale.status, 403);
    assert.equal(stale.payload.error.code, "effect_denied");

    store.mode = "foreign";
    const foreign = await call(service, { body: admissionBody() });
    assert.equal(foreign.status, 404);
    assert.equal(foreign.payload.error.code, "not_found");

    store.mode = "conflict";
    const conflict = await call(service, { body: admissionBody() });
    assert.equal(conflict.status, 409);
    assert.equal(conflict.payload.error.code, "conflict");

    store.mode = "unavailable";
    const unavailable = await call(service, { body: admissionBody() });
    assert.equal(unavailable.status, 503);
    assert.equal(unavailable.payload.error.code, "persistence_unavailable");
  });

  it("fails closed when the injected store has no effect-authorization authority", async () => {
    let touched = 0;
    const limited = {
      async getSession() {
        touched += 1;
        throw new NotFoundError();
      },
    };
    const service = createServiceHandler({
      authenticator: new BearerTokenAuthenticator(verifier),
      store: limited,
    });

    const response = await call(service, { body: admissionBody() });
    assert.equal(response.status, 503);
    assert.equal(response.payload.error.code, "persistence_unavailable");
    assert.equal(touched, 0);
  });

  it("rejects unknown, malformed and unbounded fields before touching the store", async () => {
    const { store, service } = freshStore();

    const cases = [
      { label: "unknown top-level field", body: admissionBody({ dispatch: true }) },
      { label: "unknown nested claim field", body: admissionBody({ claim: { ...admissionBody().claim, raw: "x" } }) },
      { label: "short proposal digest", body: admissionBody({ proposalDigest: "abc" }) },
      { label: "malformed claim timestamp", body: admissionBody({ claim: { ...admissionBody().claim, expiresAt: "soon" } }) },
      { label: "negative expected version", body: admissionBody({ expectedVersion: -1 }) },
      { label: "missing claim", body: (() => { const body = admissionBody(); delete body.claim; return body; })() },
      { label: "malformed effect id", body: admissionBody({ effectId: "not-a-uuid" }) },
      { label: "zero fencing version", body: admissionBody({ fencingVersion: 0 }) },
      { label: "body-supplied worker identity", body: admissionBody({ workerId: "attacker" }) },
    ];

    for (const testCase of cases) {
      const response = await call(service, { body: testCase.body });
      assert.equal(response.status, 400, testCase.label);
      assert.equal(response.payload.error.code, "invalid_request", testCase.label);
    }
    assert.equal(store.authorizeCalls, 0);
  });

  it("maps an unexpected store failure to a generic 500 without detail", async () => {
    const store = new FakeEffectStore();
    store.authorizeEffectAttempt = async () => {
      throw new Error("pq: relation effect does not exist");
    };
    const service = createServiceHandler({
      authenticator: new BearerTokenAuthenticator(verifier),
      store,
    });

    const response = await call(service, { body: admissionBody() });
    assert.equal(response.status, 500);
    assert.equal(response.payload.error.code, "internal_error");
    assert.equal(response.body.includes("relation"), false);
  });

  // The shared handler keeps every other route intact.
  it("leaves the existing capability advertisement unchanged", async () => {
    const response = await handler({
      method: "GET",
      path: "/v1/capabilities",
      headers: auth(),
    });
    const capabilities = JSON.parse(response.body).capabilities;
    assert.equal(capabilities.durableEffectJournal, false);
    assert.equal(capabilities.distributedLeases, false);
  });
});
