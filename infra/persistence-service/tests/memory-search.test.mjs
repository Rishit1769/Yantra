// Focused tests for POST /v1/memory/search.
//
// They exercise the exact production handler with fixture workload identities
// and an in-memory fake of the optional host-owned protected-retrieval port.
// They never open PostgreSQL, never read protected content, never call an
// embedding model and never use a real credential. The point of the suite is the
// fail-closed contract: missing authority, foreign scope, expired or
// retention-disabled candidates and unverifiable scores must not produce a hit
// and must not leak the query or content. The opt-in composition tests drive the
// real PostgresProtectedMemorySearchStore with a fixture Prisma client so the
// exact adapter code path is exercised without a database; the SQL itself is
// covered by the opt-in live PostgreSQL fixture.

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  BearerTokenAuthenticator,
  createServiceHandler,
  PERSISTENCE_CAPABILITIES,
  PostgresProtectedMemorySearchStore,
} from "../dist/src/index.js";

const OWNER_A = "11111111-1111-4111-8111-111111111111";
const TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const RECORD = "aaaaaaa5-aaaa-4aaa-8aaa-aaaaaaaaaaa5";
const RECORD_2 = "bbbbbbb5-bbbb-4bbb-8bbb-bbbbbbbbbbb5";
const BACKEND_A = "fixture.backend-incarnation-a";
const BACKEND_B = "fixture.backend-incarnation-b";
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

function directQuery() {
  return { ...baseBody(), searchStrategy: "keyword" };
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

async function capabilities(service, token = "token-full") {
  const response = await service({
    method: "GET",
    path: "/v1/capabilities",
    headers: auth(token),
  });
  return { response, payload: JSON.parse(response.body) };
}

/** Fixture Prisma client: returns candidate/recheck rows by query order. */
function fixtureClient(events = []) {
  const candidate = {
    memory_id: RECORD,
    kind: "semantic",
    confidence: 0.7,
    source_epoch: 1,
    source_digest: "a".repeat(64),
    evidence_digest: "b".repeat(64),
    retention_expires_at: new Date(FUTURE),
    created_at: new Date("2026-01-01T00:00:00.000Z"),
    score: 0.5,
  };
  const recheck = {
    memory_id: RECORD,
    source_epoch: 1,
    source_digest: "a".repeat(64),
    evidence_digest: "b".repeat(64),
    retention_expires_at: new Date(FUTURE),
    confidence: 0.7,
    source_refs: ["session:33333333-3333-4333-8333-333333333333"],
  };
  let calls = 0;
  const client = {
    async $queryRaw() {
      calls += 1;
      events.push(`query:${calls}`);
      return calls === 1 ? [candidate] : [recheck];
    },
  };
  return { client, get calls() { return calls; } };
}

function hydrationAuthorityFixture(events = []) {
  return {
    calls: [],
    async authorizeHydration(identityArg, candidates) {
      this.calls.push({ identity: identityArg, candidates });
      events.push("hydrate:authorize");
      return {
        purpose: "context:retrieval",
        destination: "session:fixture",
        memoryIds: candidates.map((candidate) => candidate.memoryId),
      };
    },
  };
}

function resolverFixture(contents, events = []) {
  return {
    calls: [],
    async resolveProtectedContent(request) {
      this.calls.push(request);
      events.push("resolve");
      const content = contents.get(request.memoryId);
      return content === undefined ? null : { ...request, content };
    },
  };
}

/** Host serving authority with a scriptable verdict per call. */
function servingAuthorityFixture(events = [], verdict = () => "grant") {
  return {
    calls: [],
    async admitMemoryServing(identityArg, backend) {
      this.calls.push({ identity: identityArg, backend });
      const index = this.calls.length;
      events.push(`admit:${index}`);
      const result = verdict(index, identityArg, backend);
      if (result === "grant") {
        return { backend, ownerId: identityArg.ownerId, tenantId: identityArg.tenantId };
      }
      if (result instanceof Error) {
        throw result;
      }
      return result;
    },
  };
}

function compositionFixture({
  servingAuthority,
  events = [],
  contents = new Map([[RECORD, "bounded protected content"]]),
  backendIdentity = BACKEND_A,
} = {}) {
  const adapter = fixtureClient(events);
  const authority = hydrationAuthorityFixture(events);
  const resolver = resolverFixture(contents, events);
  const store = new PostgresProtectedMemorySearchStore({
    client: adapter.client,
    authority,
    resolver,
    backendIdentity,
    servingAuthority,
  });
  return { store, adapter, authority, resolver };
}

function optInHandler(store, baseStore = {}) {
  return createServiceHandler({
    authenticator: new BearerTokenAuthenticator(verifier),
    store: baseStore,
    memorySearch: store,
  });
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

describe("opt-in protected PostgreSQL keyword composition", () => {
  it("requires a configured host serving authority and backend identity and fails closed before any query", async () => {
    assert.throws(
      () =>
        new PostgresProtectedMemorySearchStore({
          client: fixtureClient().client,
          authority: hydrationAuthorityFixture(),
          resolver: resolverFixture(new Map()),
          servingAuthority: servingAuthorityFixture(),
        }),
      /serving admission is not configured/,
    );
    for (const backendIdentity of ["", "invalid backend", "x".repeat(129), null, undefined]) {
      assert.throws(
        () =>
          new PostgresProtectedMemorySearchStore({
            client: fixtureClient().client,
            authority: hydrationAuthorityFixture(),
            resolver: resolverFixture(new Map()),
            backendIdentity,
            servingAuthority: servingAuthorityFixture(),
          }),
        /serving admission is not configured/,
      );
    }

    // Explicit denial: 403, no candidate query, no hydration authority call and
    // no content access.
    const deniedEvents = [];
    const deniedAuthority = servingAuthorityFixture(deniedEvents, () => null);
    const denied = compositionFixture({
      servingAuthority: deniedAuthority,
      events: deniedEvents,
    });
    const deniedService = optInHandler(denied.store);
    const deniedResponse = await call(
      deniedService,
      baseBody({ query: "zebra-secret-query" }),
    );
    assert.equal(deniedResponse.response.status, 403);
    assert.equal(deniedResponse.payload.error.code, "forbidden");
    assert.equal(denied.adapter.calls, 0);
    assert.equal(denied.authority.calls.length, 0);
    assert.equal(denied.resolver.calls.length, 0);
    assert.deepEqual(deniedEvents, ["admit:1"]);
    assert.ok(!deniedResponse.response.body.includes("zebra-secret-query"));
    assert.ok(!deniedResponse.response.body.includes("bounded protected content"));

    // Errored admission, missing echo fields, wrong backend and foreign scope
    // are all unavailable rather than implied truth.
    const variants = [
      ["errored", () => new Error("admission store down")],
      ["undefined", () => undefined],
      ["wrong backend", (i, _identity, backend) => ({ backend: `${backend}.other`, ownerId: i.ownerId, tenantId: i.tenantId })],
      ["wrong owner", (i) => ({ backend: BACKEND_A, ownerId: OWNER_B, tenantId: i.tenantId })],
      ["wrong tenant", (i) => ({ backend: BACKEND_A, ownerId: i.ownerId, tenantId: TENANT_B })],
      ["missing owner", (i) => ({ backend: BACKEND_A, tenantId: i.tenantId })],
    ];
    for (const [label, verdict] of variants) {
      const events = [];
      const composition = compositionFixture({
        servingAuthority: servingAuthorityFixture(events, verdict),
        events,
      });
      const service = optInHandler(composition.store);
      const result = await call(service, baseBody({ query: "zebra-secret-query" }));
      assert.equal(result.response.status, 503, label);
      assert.equal(result.payload.error.code, "persistence_unavailable", label);
      assert.equal(composition.adapter.calls, 0, `${label}: no candidate query`);
      assert.equal(composition.resolver.calls.length, 0, `${label}: no content access`);
      assert.ok(!result.response.body.includes("zebra-secret-query"), label);
      assert.ok(!result.response.body.includes("bounded protected content"), label);
    }

    // A missing memory:read scope is denied by the handler before admission.
    const scopeEvents = [];
    const scopeComposition = compositionFixture({
      servingAuthority: servingAuthorityFixture(scopeEvents),
      events: scopeEvents,
    });
    const scopeService = optInHandler(scopeComposition.store);
    const scopeResponse = await call(scopeService, baseBody(), "token-no-memory");
    assert.equal(scopeResponse.response.status, 403);
    assert.equal(scopeResponse.payload.error.code, "insufficient_scope");
    assert.equal(scopeComposition.adapter.calls, 0);
    assert.deepEqual(scopeEvents, []);

    // A caller-supplied admission/proof field is rejected before the port.
    const proofResponse = await call(
      optInHandler(denied.store),
      baseBody({
        admission: { backend: BACKEND_A, ownerId: OWNER_A, tenantId: TENANT_A },
        proof: "self-granted",
      }),
    );
    assert.equal(proofResponse.response.status, 400);
    assert.equal(proofResponse.payload.error.code, "invalid_request");
  });

  it("binds admission to the configured backend identity across stores sharing one scope", async () => {
    let crossEcho = false;
    const authorityOnlyForA = {
      calls: [],
      async admitMemoryServing(identityArg, backend) {
        this.calls.push({ identity: identityArg, backend });
        if (crossEcho) {
          return { backend: BACKEND_A, ownerId: identityArg.ownerId, tenantId: identityArg.tenantId };
        }
        if (backend !== BACKEND_A) {
          return null;
        }
        return { backend, ownerId: identityArg.ownerId, tenantId: identityArg.tenantId };
      },
    };
    const eventsA = [];
    const storeA = compositionFixture({
      servingAuthority: authorityOnlyForA,
      events: eventsA,
      backendIdentity: BACKEND_A,
    });
    const eventsB = [];
    const storeB = compositionFixture({
      servingAuthority: authorityOnlyForA,
      events: eventsB,
      backendIdentity: BACKEND_B,
    });
    assert.equal(storeA.store.memorySearchBackend, BACKEND_A);
    assert.equal(storeB.store.memorySearchBackend, BACKEND_B);
    assert.equal(Reflect.set(storeB.store, "memorySearchBackend", BACKEND_A), false);

    // Same owner/tenant, different configured backend incarnation: admission
    // for A is refused by B before any candidate query or content access.
    await assert.rejects(
      storeB.store.searchMemory(identity(), directQuery()),
      /serving is not admitted/,
    );
    assert.equal(storeB.adapter.calls, 0, "no query for the refused backend");
    assert.equal(storeB.authority.calls.length, 0);
    assert.equal(storeB.resolver.calls.length, 0);
    assert.equal(storeA.adapter.calls, 0, "the other store was not invoked");
    assert.deepEqual(
      authorityOnlyForA.calls.map((callRecord) => callRecord.backend),
      [BACKEND_B],
    );

    // A faulty authority that echoes A's admission for B is still refused.
    crossEcho = true;
    const crossEchoB = compositionFixture({
      servingAuthority: authorityOnlyForA,
      events: [],
      backendIdentity: BACKEND_B,
    });
    await assert.rejects(
      crossEchoB.store.searchMemory(identity(), directQuery()),
      /unverifiable result/,
    );
    assert.equal(crossEchoB.adapter.calls, 0);
    assert.equal(crossEchoB.resolver.calls.length, 0);
    crossEcho = false;

    const admittedA = await storeA.store.searchMemory(identity(), directQuery());
    assert.equal(admittedA.hits.length, 1);
    assert.ok(storeA.adapter.calls >= 3);
  });

  it("confirms admission after hydration before returning to a direct caller", async () => {
    const events = [];
    const revocationAuthority = servingAuthorityFixture(
      events,
      (index) => (index === 1 ? "grant" : null),
    );
    const composition = compositionFixture({
      servingAuthority: revocationAuthority,
      events,
    });
    await assert.rejects(
      composition.store.searchMemory(identity(), directQuery()),
      /serving is not admitted/,
    );
    assert.equal(composition.resolver.calls.length, 1, "content was fetched before recheck");
    assert.equal(composition.adapter.calls, 3, "candidate query plus two rechecks ran");
    assert.equal(events[0], "admit:1");
    assert.equal(events.at(-1), "admit:2");

    const successEvents = [];
    const successArtifacts = compositionFixture({
      servingAuthority: servingAuthorityFixture(successEvents),
      events: successEvents,
    });
    const result = await successArtifacts.store.searchMemory(identity(), directQuery());
    assert.equal(result.hits.length, 1);
    assert.equal(successArtifacts.resolver.calls.length, 1);
    assert.deepEqual(
      successEvents.filter((event) => event.startsWith("admit:")),
      ["admit:1", "admit:2"],
    );
  });

  it("confirms admission after the adapter call and denies revoked or errored results at the release boundary", async () => {
    for (const denyAt of [2, 3]) {
      for (const [label, secondVerdict, expectedStatus, expectedCode] of [
        ["revoked", () => null, 403, "forbidden"],
        ["errored", () => new Error("admission unavailable"), 503, "persistence_unavailable"],
      ]) {
        const events = [];
        const verdict = (index, identityArg, backend) =>
          index === denyAt
            ? secondVerdict()
            : { backend, ownerId: identityArg.ownerId, tenantId: identityArg.tenantId };
        const composition = compositionFixture({
          servingAuthority: servingAuthorityFixture(events, verdict),
          events,
        });
        const service = optInHandler(composition.store);
        const result = await call(service, baseBody({ query: "zebra-secret-query" }));

        const caseLabel = `${label} at admission ${denyAt}`;
        assert.equal(result.response.status, expectedStatus, caseLabel);
        assert.equal(result.payload.error.code, expectedCode, caseLabel);
        assert.equal(composition.resolver.calls.length, 1, `${caseLabel}: content was fetched`);
        assert.ok(composition.adapter.calls >= 3, `${caseLabel}: adapter query ran`);
        assert.equal(events[0], "admit:1", `${caseLabel}: pre-admission first`);
        assert.equal(events.at(-1), `admit:${denyAt}`, `${caseLabel}: denying admission last`);
        const resolveIndex = events.indexOf("resolve");
        assert.ok(resolveIndex > 0 && resolveIndex < events.length - 1, `${caseLabel}: recheck after fetch`);
        assert.ok(!result.response.body.includes("bounded protected content"), `${caseLabel}: no snippet`);
        assert.ok(!result.response.body.includes("zebra-secret-query"), `${caseLabel}: no query`);
      }
    }
  });

  it("verifies and minimizes the result after the final HTTP admission confirmation", async () => {
    let confirmCalls = 0;
    const expiring = {
      memorySearchBackend: BACKEND_A,
      async searchMemory() {
        return {
          purpose: "fixture.retrieval",
          hits: [hit({ expiresAt: new Date(Date.now() + 40).toISOString() })],
        };
      },
      async confirmMemoryServing() {
        confirmCalls += 1;
        await new Promise((resolve) => setTimeout(resolve, 80));
      },
    };
    const expiringService = optInHandler(expiring);
    const expired = await call(expiringService, baseBody({ query: "zebra-secret-query" }));
    assert.equal(confirmCalls, 1);
    assert.equal(expired.response.status, 503);
    assert.equal(expired.payload.error.code, "persistence_unavailable");
    assert.ok(!expired.response.body.includes("bounded snippet"));
    assert.ok(!expired.response.body.includes("zebra-secret-query"));

    const extra = {
      memorySearchBackend: BACKEND_A,
      async searchMemory() {
        return {
          purpose: "fixture.retrieval",
          hits: [{ ...hit(), contentRef: "protected://secret", extra: "not minimized" }],
        };
      },
      async confirmMemoryServing() {},
    };
    const minimized = await call(optInHandler(extra), baseBody());
    assert.equal(minimized.response.status, 200);
    assert.ok(!minimized.response.body.includes("contentRef"));
    assert.ok(!minimized.response.body.includes("protected://secret"));
    assert.ok(!minimized.response.body.includes("not minimized"));
    assert.deepEqual(Object.keys(minimized.payload.search.hits[0]).sort(), [
      "confidence",
      "recordId",
      "score",
      "scoreType",
      "snippet",
      "sourceRefs",
    ]);
  });

  it("serves an authenticated scoped bounded search only for the opted-in composition", async () => {
    const events = [];
    const servingAuthority = servingAuthorityFixture(events);
    const composition = compositionFixture({ servingAuthority, events });
    const service = optInHandler(composition.store, {});

    const result = await call(service, baseBody());
    assert.equal(result.response.status, 200);
    assert.equal(result.payload.search.strategy, "keyword");
    assert.equal(result.payload.search.purpose, "context:retrieval");
    assert.equal(result.payload.search.count, 1);
    assert.deepEqual(Object.keys(result.payload.search.hits[0]).sort(), [
      "confidence",
      "recordId",
      "score",
      "scoreType",
      "snippet",
      "sourceRefs",
    ]);
    assert.equal(result.payload.search.hits[0].recordId, RECORD);
    assert.equal(result.payload.search.hits[0].snippet, "bounded protected content");
    assert.equal(servingAuthority.calls.length, 3, "pre-query, post-hydration and HTTP release admission");
    for (const callRecord of servingAuthority.calls) {
      assert.equal(callRecord.backend, BACKEND_A);
      assert.equal(callRecord.identity.ownerId, OWNER_A);
      assert.equal(callRecord.identity.tenantId, TENANT_A);
    }
    assert.equal(events[0], "admit:1", "admission precedes the adapter");
    assert.equal(events.at(-1), "admit:3", "final HTTP release admission is last");
    assert.equal(composition.resolver.calls[0].ownerId, OWNER_A);
    assert.equal(composition.resolver.calls[0].tenantId, TENANT_A);
    assert.equal(composition.adapter.calls, 3, "candidate query plus two rechecks");

    // Capability is advertised only for the verified opt-in composition and a
    // caller holding the memory scope.
    const optInCaps = await capabilities(service);
    assert.equal(optInCaps.response.status, 200);
    assert.equal(optInCaps.payload.capabilities.keywordSearch, true);
    const noMemoryCaps = await capabilities(service, "token-no-memory");
    assert.equal(noMemoryCaps.response.status, 200);
    assert.equal(noMemoryCaps.payload.capabilities.keywordSearch, false);
    assert.equal(noMemoryCaps.payload.capabilities.vectorSearch, false);

    // Default and legacy installations remain fail-closed/unadvertised.
    const defaultService = handlerFor({});
    const defaultCaps = await capabilities(defaultService);
    assert.equal(defaultCaps.payload.capabilities.keywordSearch, false);
    assert.equal((await call(defaultService, baseBody())).response.status, 503);

    const legacyService = handlerFor(new FakeStore());
    const legacyCaps = await capabilities(legacyService);
    assert.equal(legacyCaps.response.status, 200);
    assert.equal(legacyCaps.payload.capabilities.keywordSearch, false);
    assert.equal((await call(legacyService, baseBody())).response.status, 200);

    // A partially configured opt-in on the store fails closed instead of
    // silently degrading to the legacy port.
    const partialService = handlerFor({
      async searchMemory() {
        return { purpose: "fixture.retrieval", hits: [hit()] };
      },
      memorySearchBackend: BACKEND_A,
    });
    assert.equal((await call(partialService, baseBody())).response.status, 503);
  });

  it("accepts the admitted composition directly on the store for combined deployments", async () => {
    const events = [];
    const composition = compositionFixture({
      servingAuthority: servingAuthorityFixture(events),
      events,
    });
    // A deployment whose store facade implements PersistenceStore and the
    // admitted memory-search port can be used without the explicit option.
    const service = createServiceHandler({
      authenticator: new BearerTokenAuthenticator(verifier),
      store: composition.store,
    });
    const result = await call(service, baseBody());
    assert.equal(result.response.status, 200);
    assert.equal(result.payload.search.count, 1);
    assert.equal(events[0], "admit:1");
    assert.equal(events.at(-1), "admit:3");
    assert.equal((await capabilities(service)).payload.capabilities.keywordSearch, true);
  });
});
