// Focused tests for the *private* protected-memory hydration adapter
// (dream_build.md 12.6-12.7, 14.2-14.5).
//
// The adapter is not a route and not a public capability. These checks drive it
// directly against a migrated PostgreSQL exactly the way a future deployment
// composition would: a host authority decides purpose/destination and the exact
// authorized candidate set, a host resolver supplies protected content, and the
// adapter re-checks live epoch/retention/revocation evidence before and after
// the bounded fetch.
//
// Static assertions always run. Live assertions need a migrated PostgreSQL and
// are skipped unless YANTRA_FIXTURE_POSTGRES_URL is set (the repository's
// scripts/verify-postgres-fixture.sh supplies one).

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import {
  closePersistenceClient,
  createPersistenceClient,
  parseMemorySearch,
  PostgresProtectedMemorySearchStore,
} from "../dist/src/index.js";
import {
  MAX_HYDRATION_CONTENT_BYTES,
  MAX_HYDRATION_CONTENT_CHARS,
  PostgresMemorySearchStore,
} from "../dist/src/memory-hydration.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const SECRET = "hydrationsecretterm";

test("hydration adapter stays private and derives authority from the host", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /PostgresMemorySearchStore\b/, "the raw adapter is not a public export");
  assert.doesNotMatch(
    index,
    /POSTGRES_PROTECTED_MEMORY_SEARCH_BACKEND/,
    "no misleading fixed implementation label is exported",
  );
  assert.match(
    index,
    /PostgresProtectedMemorySearchStore/,
    "only the admitted opt-in composition is exported",
  );

  // Check the code, not the prose that documents the guarantee.
  const source = readFileSync(resolve("src/memory-hydration.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /content_ref/, "the adapter never reads the protected locator");
  assert.doesNotMatch(source, /console\./, "the adapter never logs content");
  assert.doesNotMatch(source, /\bfetch\(/, "the adapter makes no external request");
  assert.match(source, /purpose:\s*grant\.purpose/, "purpose comes from the host grant");
  assert.match(source, /destination:\s*grant\.destination/, "destination comes from the host grant");
  assert.match(source, /clock_timestamp\(\)/, "rechecks use database time");

  // The caller cannot name its own purpose or destination.
  assert.throws(
    () => parseMemorySearch({ query: "alpha", maxResults: 1, tokenBudget: 8, purpose: "self-granted" }),
    /unexpected field/i,
  );
});

/** Build one isolated owner/tenant scope with fresh rows. */
async function setupScope(client, { epoch = 1, display = "fixture-hydration" } = {}) {
  const ownerId = randomUUID();
  const tenantId = randomUUID();
  await client.owner.create({ data: { ownerId, tenantId, display } });
  await client.$executeRaw`
    INSERT INTO "memory_index_epoch" ("epoch_id", "owner_id", "tenant_id", "epoch", "reason", "updated_at")
    VALUES (${randomUUID()}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${epoch}, 'fixture', clock_timestamp())
  `;
  return { ownerId, tenantId };
}

async function insertRecord(
  client,
  { ownerId, tenantId },
  { memoryId = randomUUID(), type = "semantic", sourceRefs = ["session:fixture"], confidence = null } = {},
) {
  await client.$executeRaw`
    INSERT INTO "memory_record" ("memory_id", "owner_id", "tenant_id", "type", "source_refs",
      "sensitivity", "content_ref", "retention", "confidence", "created_at", "updated_at")
    VALUES (${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${type}, ${sourceRefs}::text[],
      'private', ${`protected://${memoryId}`}, 'fixture', ${confidence},
      clock_timestamp(), clock_timestamp())
  `;
  return memoryId;
}

async function insertEvidence(
  client,
  { ownerId, tenantId },
  { memoryId, sourceEpoch = 1, expiresAt = null, digest = "a".repeat(64) },
) {
  await client.$executeRaw`
    INSERT INTO "memory_retention_evidence" ("evidence_id", "memory_id", "owner_id", "tenant_id",
      "retention", "expires_at", "source_epoch", "evidence_digest")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
      'fixture', ${expiresAt}::timestamptz, ${sourceEpoch}, ${digest})
  `;
}

async function insertEntry(
  client,
  { ownerId, tenantId },
  { memoryId, sourceEpoch = 1, lexemes = ["alpha"] },
) {
  await client.$executeRaw`
    INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
      "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
      ${sourceEpoch}, ${lexemes}::text[], ${lexemes.length}, ${"b".repeat(64)},
      clock_timestamp() + interval '1 hour')
  `;
}

async function seed(client, scope, options = {}) {
  const memoryId = await insertRecord(client, scope, options);
  await insertEvidence(client, scope, { memoryId, sourceEpoch: options.sourceEpoch ?? 1 });
  await insertEntry(client, scope, { memoryId, sourceEpoch: options.sourceEpoch ?? 1, lexemes: options.lexemes });
  return memoryId;
}

const identityFor = ({ ownerId, tenantId }) => ({
  subjectId: "fixture-memory-reader",
  ownerId,
  tenantId,
  scopes: ["memory:read"],
});

const query = (overrides = {}) => ({
  query: "alpha",
  maxResults: 10,
  tokenBudget: 1024,
  searchStrategy: "keyword",
  ...overrides,
});

/** Host authority that authorizes every live candidate. */
const authorityFor = (scope, overrides = {}) => ({
  calls: [],
  async authorizeHydration(identity, candidates) {
    this.calls.push({ identity, candidates });
    if (overrides.deny) {
      return null;
    }
    return {
      purpose: overrides.purpose ?? "context:retrieval",
      destination: overrides.destination ?? "session:fixture",
      memoryIds: overrides.memoryIds ? overrides.memoryIds(candidates) : candidates.map((hit) => hit.memoryId),
    };
  },
});

/** Host resolver backed by an in-memory protected content map. */
const resolverFor = (scope, contents, overrides = {}) => ({
  calls: [],
  async resolveProtectedContent(request) {
    this.calls.push(request);
    if (overrides.hook) {
      await overrides.hook(request);
    }
    if (overrides.throw) {
      throw new Error("protected storage exploded");
    }
    if (overrides.result) {
      return overrides.result(request, contents.get(request.memoryId));
    }
    const content = contents.get(request.memoryId);
    return content === undefined
      ? null
      : {
          memoryId: request.memoryId,
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          sourceEpoch: request.sourceEpoch,
          sourceDigest: request.sourceDigest,
          evidenceDigest: request.evidenceDigest,
          purpose: request.purpose,
          destination: request.destination,
          content,
        };
  },
});

function storeFor(client, scope, contents, authorityOverrides = {}, resolverOverrides = {}) {
  const authority = authorityFor(scope, authorityOverrides);
  const resolver = resolverFor(scope, contents, resolverOverrides);
  return {
    store: new PostgresMemorySearchStore({ client, authority, resolver }),
    authority,
    resolver,
  };
}

test("hydration returns DB-authoritative provenance with bounded, normalized snippets", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-happy" });
    const first = await seed(client, scope, { sourceRefs: ["session:one"], confidence: 0.75 });
    const second = await seed(client, scope, { sourceRefs: ["session:two"] });
    const longContent = `line one\n\tline two ${"x".repeat(493)}😀${"x".repeat(5_000)}`;
    const { store, authority, resolver } = storeFor(
      client,
      scope,
      new Map([
        [first, `  ${SECRET}   payload  `],
        [second, longContent],
      ]),
    );

    const result = await store.searchMemory(identityFor(scope), query({ tokenBudget: 512 }));

    assert.equal(result.purpose, "context:retrieval");
    assert.equal(result.hits.length, 2);
    assert.equal(resolver.calls.length, 2);
    for (const request of resolver.calls) {
      assert.equal(request.ownerId, scope.ownerId);
      assert.equal(request.tenantId, scope.tenantId);
      assert.equal(request.purpose, "context:retrieval");
      assert.equal(request.destination, "session:fixture");
      assert.match(request.sourceDigest, /^[0-9a-f]{64}$/);
    }

    const byId = new Map(result.hits.map((hit) => [hit.recordId, hit]));
    const own = byId.get(first);
    const other = byId.get(second);
    assert.ok(own && other, "both authorized candidates are hydrated");
    assert.equal(own.snippet, `${SECRET} payload`);
    assert.deepEqual(own.sourceRefs, ["session:one"]);
    assert.equal(own.confidence, 0.75);
    assert.equal(own.ownerId, scope.ownerId);
    assert.equal(own.tenantId, scope.tenantId);
    assert.equal(own.retentionActive, true);
    assert.equal(own.expiresAt, null);
    assert.equal(own.scoreType, "keyword");
    assert.deepEqual(other.sourceRefs, ["session:two"]);
    assert.equal(other.confidence, null);
    assert.equal(other.snippet, `line one line two ${"x".repeat(493)}`);
    for (let i = 1; i < result.hits.length; i += 1) {
      assert.ok(result.hits[i - 1].score >= result.hits[i].score, "scores are non-increasing");
    }

    const budget = 512 * 4;
    let total = 0;
    for (const hit of result.hits) {
      assert.ok(hit.snippet.length <= 512, "per-hit snippet cap");
      assert.ok(!/[\u0000-\u001f\u007f]/.test(hit.snippet), "snippets are normalized");
      total += hit.snippet.length;
    }
    assert.ok(total <= budget, "total snippet budget is enforced");
    assert.ok(other.snippet.length <= budget);
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration denies a resolver response that misstates evidence or scope", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-forged" });
    const foreign = await setupScope(client, { display: "fixture-hydration-foreign" });
    const memoryId = await seed(client, scope);
    const foreignId = await seed(client, foreign);
    const contents = new Map([[memoryId, "bounded content"]]);

    const cases = [
      ["foreign owner", (request, content) => ({ ...request, ownerId: foreign.ownerId, content })],
      ["foreign tenant", (request, content) => ({ ...request, tenantId: foreign.tenantId, content })],
      ["foreign record", (request, content) => ({ ...request, memoryId: foreignId, content })],
      ["changed digest", (request, content) => ({ ...request, sourceDigest: "c".repeat(64), content })],
      ["changed epoch", (request, content) => ({ ...request, sourceEpoch: request.sourceEpoch + 1, content })],
      ["changed evidence digest", (request, content) => ({ ...request, evidenceDigest: "e".repeat(64), content })],
      ["changed purpose", (request, content) => ({ ...request, purpose: "context:self-granted", content })],
      ["changed destination", (request, content) => ({ ...request, destination: "session:elsewhere", content })],
      ["locator-shaped content", (request) => ({ ...request, content: `protected://${request.memoryId}` })],
    ];

    for (const [label, result] of cases) {
      const { store } = storeFor(client, scope, contents, {}, { result });
      await assert.rejects(
        store.searchMemory(identityFor(scope), query()),
        /hydration returned an unverifiable result/,
        label,
      );
    }

    // A host authority is not allowed to authorize ids outside the exact live
    // candidate set, including another scope's record.
    const forgedGrant = storeFor(client, scope, contents, {
      memoryIds: () => [foreignId],
    });
    await assert.rejects(
      forgedGrant.store.searchMemory(identityFor(scope), query()),
      /hydration returned an unverifiable result/,
    );

    // Duplicate and malformed grants are integrity failures, not denials.
    for (const memoryIds of [() => [memoryId, memoryId], () => ["not-a-uuid"]]) {
      const { store } = storeFor(client, scope, contents, { memoryIds });
      await assert.rejects(
        store.searchMemory(identityFor(scope), query()),
        /hydration returned an unverifiable result/,
      );
    }

    // Oversized resolver payloads (characters and actual UTF-8 bytes) and
    // out-of-bounds purpose/destination fail closed.
    const oversized = storeFor(client, scope, contents, {}, {
      result: (request) => ({ ...request, content: "y".repeat(MAX_HYDRATION_CONTENT_CHARS + 1) }),
    });
    await assert.rejects(
      oversized.store.searchMemory(identityFor(scope), query()),
      /hydration returned an unverifiable result/,
    );
    const multibyte = "🙂".repeat(MAX_HYDRATION_CONTENT_BYTES / 4 + 1);
    assert.ok(multibyte.length < MAX_HYDRATION_CONTENT_CHARS, "the multibyte fixture is under the char ceiling");
    const oversizedBytes = storeFor(client, scope, contents, {}, {
      result: (request) => ({ ...request, content: multibyte }),
    });
    await assert.rejects(
      oversizedBytes.store.searchMemory(identityFor(scope), query()),
      /hydration returned an unverifiable result/,
      "a multibyte payload over the UTF-8 byte ceiling is rejected",
    );
    for (const overrides of [{ purpose: "p".repeat(129) }, { destination: "no-scheme" }]) {
      const { store } = storeFor(client, scope, contents, overrides);
      await assert.rejects(
        store.searchMemory(identityFor(scope), query()),
        /hydration returned an unverifiable result/,
      );
    }
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration requires host purpose/destination authority and a bounded grant", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-authority" });
    const first = await seed(client, scope);
    const second = await seed(client, scope);
    const contents = new Map([
      [first, "first content"],
      [second, "second content"],
    ]);

    const denied = storeFor(client, scope, contents, { deny: true });
    await assert.rejects(
      denied.store.searchMemory(identityFor(scope), query()),
      (error) => {
        assert.match(error.message, /not authorized for the requested purpose and destination/);
        assert.ok(!error.message.includes(first), "denial never echoes a record id");
        return true;
      },
    );
    assert.equal(denied.resolver.calls.length, 0, "no content is fetched on denial");

    // The host grant, not the candidate set, bounds what is hydrated.
    const partial = storeFor(client, scope, contents, {
      memoryIds: (candidates) => [candidates[0].memoryId],
    });
    const result = await partial.store.searchMemory(identityFor(scope), query());
    const granted = partial.authority.calls[0].candidates.map((candidate) => candidate.memoryId);
    assert.equal(result.hits.length, 1);
    assert.ok(granted.includes(result.hits[0].recordId), "only the granted candidate is hydrated");
    assert.equal(partial.resolver.calls.length, 1);

    // An empty candidate set still consults the host for purpose/destination.
    const empty = storeFor(client, scope, contents, { memoryIds: () => [] });
    const none = await empty.store.searchMemory(identityFor(scope), query({ query: "absentterm" }));
    assert.deepEqual(none, { hits: [], purpose: "context:retrieval" });
    assert.equal(empty.resolver.calls.length, 0);
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration re-authorizes the exact purpose/destination set after the fetch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-renewal" });
    const first = await seed(client, scope);
    const second = await seed(client, scope);
    const contents = new Map([
      [first, "first protected content"],
      [second, "second protected content"],
    ]);

    const renewalAuthority = (renew) => {
      let calls = 0;
      return {
        seen: [],
        async authorizeHydration(identity, candidates) {
          this.seen.push(candidates.map((candidate) => candidate.memoryId));
          calls += 1;
          const grant = {
            purpose: "context:retrieval",
            destination: "session:fixture",
            memoryIds: candidates.map((candidate) => candidate.memoryId),
          };
          return calls === 1 ? grant : renew(candidates, grant);
        },
      };
    };

    const variations = [
      ["revoked", () => null],
      ["purpose changed", (candidates) => ({
        purpose: "context:other",
        destination: "session:fixture",
        memoryIds: candidates.map((candidate) => candidate.memoryId),
      })],
      ["destination changed", (candidates) => ({
        purpose: "context:retrieval",
        destination: "session:elsewhere",
        memoryIds: candidates.map((candidate) => candidate.memoryId),
      })],
      ["record dropped", (candidates) => ({
        purpose: "context:retrieval",
        destination: "session:fixture",
        memoryIds: candidates.slice(0, 1).map((candidate) => candidate.memoryId),
      })],
      ["malformed renewal", () => undefined],
    ];

    for (const [label, renew] of variations) {
      const authority = renewalAuthority(renew);
      const resolver = resolverFor(scope, contents);
      const store = new PostgresMemorySearchStore({ client, authority, resolver });
      await assert.rejects(
        store.searchMemory(identityFor(scope), query()),
        (error) => {
          assert.match(
            error.message,
            /no longer authorized|unverifiable result/,
            `${label}: renewal must fail closed`,
          );
          assert.ok(!error.message.includes(first), `${label}: no record id leaks`);
          assert.ok(!error.message.includes("protected content"), `${label}: no content leaks`);
          return true;
        },
      );
      assert.equal(resolver.calls.length, 2, `${label}: content was fetched before renewal`);
      assert.equal(authority.seen.length, 2, `${label}: renewal was consulted`);
      assert.deepEqual(authority.seen[1].sort(), [first, second].sort(), `${label}: exact hydrated set`);
    }

    // A renewal that still covers the same exact policy releases the hits.
    const authority = renewalAuthority((candidates, grant) => grant);
    const resolver = resolverFor(scope, contents);
    const released = await new PostgresMemorySearchStore({ client, authority, resolver })
      .searchMemory(identityFor(scope), query());
    assert.equal(released.hits.length, 2);
    assert.deepEqual(released.hits.map((hit) => hit.recordId).sort(), [first, second].sort());
    assert.equal(authority.seen.length, 2);
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration fails closed when the resolver is unavailable", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-unavailable" });
    const memoryId = await seed(client, scope);
    const contents = new Map([[memoryId, "content"]]);

    const broken = storeFor(client, scope, contents, {}, { throw: true });
    await assert.rejects(
      broken.store.searchMemory(identityFor(scope), query()),
      (error) => {
        assert.match(error.message, /hydration is unavailable/);
        assert.ok(!error.message.includes(SECRET));
        return true;
      },
    );

    // A resolver `null` is a per-record denial, not a backend failure.
    const missing = storeFor(client, scope, contents, {}, { result: () => null });
    assert.deepEqual(await missing.store.searchMemory(identityFor(scope), query()), {
      hits: [],
      purpose: "context:retrieval",
    });
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration denies changed evidence or a tombstone before and after fetch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-race" });
    const memoryId = await seed(client, scope);
    const contents = new Map([[memoryId, "content"]]);

    const mutations = [
      [
        "evidence digest changed before fetch",
        null,
        async () => {
          await client.$executeRaw`
            UPDATE "memory_retention_evidence" SET "evidence_digest" = ${"c".repeat(64)}
             WHERE "memory_id" = ${memoryId}::uuid
          `;
        },
      ],
      [
        "evidence digest changed during fetch",
        async () => {
          await client.$executeRaw`
            UPDATE "memory_retention_evidence" SET "evidence_digest" = ${"d".repeat(64)}
             WHERE "memory_id" = ${memoryId}::uuid
          `;
        },
        null,
      ],
      [
        "epoch bumped during fetch",
        async () => {
          await client.$executeRaw`
            UPDATE "memory_index_epoch" SET "epoch" = "epoch" + 1, "reason" = 'corrected'
             WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          `;
        },
        null,
      ],
      [
        "tombstone added during fetch",
        async () => {
          await client.$executeRaw`
            INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
              "source_epoch", "reason", "revoked_at")
            VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
              ${memoryId}::uuid, 1, 'user_deleted', clock_timestamp())
          `;
        },
        null,
      ],
    ];

    for (const [label, authorityHook, resolverHook] of mutations) {
      const authority = authorityFor(scope);
      if (authorityHook) {
        const original = authority.authorizeHydration.bind(authority);
        authority.authorizeHydration = async (identity, candidates) => {
          const answer = await original(identity, candidates);
          await authorityHook();
          return answer;
        };
      }
      const resolver = resolverFor(scope, contents, resolverHook ? { hook: resolverHook } : {});
      const store = new PostgresMemorySearchStore({ client, authority, resolver });
      const result = await store.searchMemory(identityFor(scope), query());
      assert.deepEqual(result.hits, [], label);

      // Restore a clean state for the next mutation (fresh epoch row if bumped).
      await client.$executeRaw`
        DELETE FROM "memory_revocation" WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
      `;
      await client.$executeRaw`
        UPDATE "memory_retention_evidence" SET "evidence_digest" = ${"a".repeat(64)}
         WHERE "memory_id" = ${memoryId}::uuid
      `;
      await client.$executeRaw`
        UPDATE "memory_index_epoch" SET "epoch" = 1
         WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
      `;
    }

    // A record that disappears between selection and fetch is denied, not stale-served.
    const authority = authorityFor(scope);
    const original = authority.authorizeHydration.bind(authority);
    authority.authorizeHydration = async (identity, candidates) => {
      const answer = await original(identity, candidates);
      await client.$executeRaw`DELETE FROM "memory_index_entry" WHERE "memory_id" = ${memoryId}::uuid`;
      return answer;
    };
    const store = new PostgresMemorySearchStore({ client, authority, resolver: resolverFor(scope, contents) });
    assert.deepEqual((await store.searchMemory(identityFor(scope), query())).hits, []);
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration never leaks locators, foreign ids or terms outside a snippet", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-hydration-noleak" });
    const foreign = await setupScope(client, { display: "fixture-hydration-noleak-foreign" });
    const memoryId = await seed(client, scope, { sourceRefs: ["session:no-leak"] });
    const foreignId = await seed(client, foreign);
    const contents = new Map([[memoryId, SECRET]]);

    const { store } = storeFor(client, scope, contents);
    const result = await store.searchMemory(identityFor(scope), query());

    assert.deepEqual(result.hits.map((hit) => hit.recordId), [memoryId]);
    const serialized = JSON.stringify(result);
    assert.ok(!serialized.includes(`protected://${memoryId}`), "no content_ref");
    assert.ok(!serialized.includes("protected://"), "no locator");
    assert.ok(!serialized.includes(foreignId), "no foreign id");
    const withoutSnippets = JSON.stringify(
      result.hits.map(({ snippet, ...metadata }) => metadata),
    );
    assert.ok(!withoutSnippets.includes(SECRET), "the query term is not echoed as metadata");
    assert.ok(!Object.keys(result).some((key) => /error|term|locator|contentRef/i.test(key)));
    assert.ok(result.hits[0].snippet.includes(SECRET), "only the bounded snippet carries content");
    assert.ok(!Object.keys(result.hits[0]).some((key) => /contentRef|locator|raw/i.test(key)));

    // Snippet budget of 8 tokens (32 chars) bounds total snippet characters.
    const many = [];
    for (let i = 0; i < 4; i += 1) {
      many.push(await seed(client, scope, { lexemes: ["alpha", `term${i}`] }));
    }
    const manyContents = new Map(many.map((id) => [id, "z".repeat(100)]));
    const bounded = storeFor(client, scope, manyContents);
    const small = await bounded.store.searchMemory(identityFor(scope), query({ tokenBudget: 8 }));
    const total = small.hits.reduce((sum, hit) => sum + hit.snippet.length, 0);
    assert.ok(total <= 32, `total snippet characters ${total} exceed the 32-char budget`);
    for (const hit of small.hits) {
      assert.equal(hit.ownerId, scope.ownerId);
      assert.equal(hit.tenantId, scope.tenantId);
    }
  } finally {
    await closePersistenceClient(client);
  }
});

test("hydration configuration fails closed without host ports", () => {
  assert.throws(
    () => new PostgresMemorySearchStore({ client: {}, authority: {}, resolver: {} }),
    /hydration is not configured/,
  );
  assert.throws(
    () =>
      new PostgresProtectedMemorySearchStore({
        client: {},
        authority: {},
        resolver: {},
      }),
    /serving admission is not configured/,
  );

  const configured = {
    client: {},
    authority: { authorizeHydration: async () => null },
    resolver: { resolveProtectedContent: async () => null },
    servingAuthority: { admitMemoryServing: async () => null },
  };
  assert.throws(
    () => new PostgresProtectedMemorySearchStore(configured),
    /serving admission is not configured/,
    "no default backend identity",
  );
  for (const backendIdentity of [
    "",
    " ",
    "bad identity",
    "backend/slash",
    "x".repeat(129),
    null,
    undefined,
    123,
  ]) {
    assert.throws(
      () =>
        new PostgresProtectedMemorySearchStore({
          ...configured,
          backendIdentity,
        }),
      /serving admission is not configured/,
      `invalid backend identity rejected: ${String(backendIdentity)}`,
    );
  }
});

test("serving composition requires current host admission and reuses trusted hydration", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-serving-composition" });
    const memoryId = await seed(client, scope);
    const contents = new Map([[memoryId, "bounded protected content"]]);

    const servingCalls = [];
    let denied = false;
    const servingAuthority = {
      async admitMemoryServing(identity, backend) {
        servingCalls.push({ identity, backend, denied });
        if (denied) {
          return null;
        }
        return { backend, ownerId: identity.ownerId, tenantId: identity.tenantId };
      },
    };
    const authority = authorityFor(scope);
    const resolver = resolverFor(scope, contents);
    const backendIdentity = "fixture.backend-incarnation-v1";
    const composition = new PostgresProtectedMemorySearchStore({
      client,
      authority,
      resolver,
      backendIdentity,
      servingAuthority,
    });

    const result = await composition.searchMemory(identityFor(scope), query());
    assert.equal(result.hits.length, 1);
    assert.equal(result.hits[0].recordId, memoryId);
    assert.equal(result.hits[0].snippet, "bounded protected content");
    assert.equal(servingCalls.length, 2, "pre-query and pre-release confirmation");
    for (const servingCall of servingCalls) {
      assert.equal(servingCall.backend, backendIdentity);
      assert.equal(servingCall.identity.ownerId, scope.ownerId);
      assert.equal(servingCall.identity.tenantId, scope.tenantId);
    }
    assert.equal(authority.calls.length, 2, "trusted hydration authority is reused");
    assert.equal(resolver.calls.length, 1);

    denied = true;
    const beforeAuthorityCalls = authority.calls.length;
    const beforeResolverCalls = resolver.calls.length;
    const beforeServingCalls = servingCalls.length;
    await assert.rejects(
      composition.searchMemory(identityFor(scope), query()),
      /serving is not admitted/,
    );
    assert.equal(servingCalls.length, beforeServingCalls + 1, "denied before hydration");
    assert.equal(authority.calls.length, beforeAuthorityCalls, "no candidate work after denial");
    assert.equal(resolver.calls.length, beforeResolverCalls, "no content access after denial");
  } finally {
    await closePersistenceClient(client);
  }
});

test("serving composition drops a hit revoked during the final serving confirmation", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-serving-revocation" });
    const memoryId = await seed(client, scope);
    const contents = new Map([[memoryId, "bounded protected content"]]);
    const mutations = [
      [
        "epoch bumped during final serving confirmation",
        async () => {
          await client.$executeRaw`
            UPDATE "memory_index_epoch" SET "epoch" = "epoch" + 1, "reason" = 'corrected'
             WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          `;
        },
      ],
      [
        "tombstone added during final serving confirmation",
        async () => {
          await client.$executeRaw`
            INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
              "source_epoch", "reason", "revoked_at")
            VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
              ${memoryId}::uuid, 1, 'user_deleted', clock_timestamp())
          `;
        },
      ],
    ];

    for (const [label, mutate] of mutations) {
      let admissionCalls = 0;
      const servingAuthority = {
        async admitMemoryServing(identity, backend) {
          admissionCalls += 1;
          if (admissionCalls === 2) {
            await mutate();
          }
          return { backend, ownerId: identity.ownerId, tenantId: identity.tenantId };
        },
      };
      const authority = authorityFor(scope);
      const resolver = resolverFor(scope, contents);
      const composition = new PostgresProtectedMemorySearchStore({
        client,
        authority,
        resolver,
        backendIdentity: "fixture.backend-incarnation-v1",
        servingAuthority,
      });
      const result = await composition.searchMemory(identityFor(scope), query());
      assert.deepEqual(result.hits, [], label);
      assert.equal(admissionCalls, 2, `${label}: pre-query and pre-release confirmation`);
      assert.equal(authority.calls.length, 2, `${label}: exact renewal ran after confirmation`);
      assert.equal(resolver.calls.length, 1, `${label}: content was hydrated before revocation`);

      await client.$executeRaw`
        DELETE FROM "memory_revocation" WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
      `;
      await client.$executeRaw`
        UPDATE "memory_index_epoch" SET "epoch" = 1
         WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
      `;
    }
  } finally {
    await closePersistenceClient(client);
  }
});
