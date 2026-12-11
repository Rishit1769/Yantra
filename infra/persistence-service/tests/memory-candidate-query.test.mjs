// Focused tests for the *private* PostgreSQL memory candidate query
// (dream_build.md 12.6-12.7, 14.2-14.3, 14.5).
//
// The candidate selector is not a route and not an exported public capability:
// these checks exercise it directly against a migrated PostgreSQL exactly the
// way a future trusted-hydration adapter would. They assert true keyword
// matches, a deterministic bounded ranking, the requested filters, fail-closed
// scope/epoch/tombstone/expiry behaviour and that malformed or unavailable
// queries never produce candidates.
//
// The static assertions always run. Live assertions need a migrated PostgreSQL
// and are skipped unless YANTRA_FIXTURE_POSTGRES_URL is set (the repository's
// scripts/verify-postgres-fixture.sh supplies one).

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { closePersistenceClient, createPersistenceClient } from "../dist/src/index.js";
import { PostgresMemoryCandidateQuery } from "../dist/src/memory-candidate-query.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const CANDIDATE_FIELDS = [
  "confidence",
  "createdAt",
  "evidenceDigest",
  "kind",
  "memoryId",
  "retentionExpiresAt",
  "score",
  "scoreType",
  "sourceDigest",
  "sourceEpoch",
];

test("candidate query stays private and never selects content", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-candidate-query/, "the selector is not a public export");

  // Check the code, not the prose that documents the guarantee.
  const source = readFileSync(resolve("src/memory-candidate-query.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /content_ref/, "the selector must not read the protected locator");
  for (const forbidden of ["snippet", "lexemes", "payload"]) {
    assert.doesNotMatch(
      source,
      new RegExp(`"${forbidden}"`, "i"),
      `the selector must not return ${forbidden}`,
    );
  }
  assert.match(source, /websearch_to_tsquery\('pg_catalog\.simple'/, "the query config is pinned");
  assert.match(source, /clock_timestamp\(\)/, "availability uses database time");
});

/** Build one isolated owner/tenant scope with fresh rows. */
async function setupScope(client, { epoch = 1, display = "fixture-candidate" } = {}) {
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
  {
    memoryId = randomUUID(),
    type = "semantic",
    sourceRefs = ["session:fixture"],
    confidence = null,
    createdAt = null,
  } = {},
) {
  await client.$executeRaw`
    INSERT INTO "memory_record" ("memory_id", "owner_id", "tenant_id", "type", "source_refs",
      "sensitivity", "content_ref", "retention", "confidence", "created_at", "updated_at")
    VALUES (${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${type}, ${sourceRefs}::text[],
      'private', ${`protected://${memoryId}`}, 'fixture', ${confidence},
      coalesce(${createdAt}::timestamptz, clock_timestamp()), clock_timestamp())
  `;
  return memoryId;
}

async function insertEvidence(
  client,
  { ownerId, tenantId },
  { memoryId, sourceEpoch = 1, expiresAt = null },
) {
  await client.$executeRaw`
    INSERT INTO "memory_retention_evidence" ("evidence_id", "memory_id", "owner_id", "tenant_id",
      "retention", "expires_at", "source_epoch", "evidence_digest")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
      'fixture', ${expiresAt}::timestamptz, ${sourceEpoch}, ${"a".repeat(64)})
  `;
}

async function insertEntry(
  client,
  { ownerId, tenantId },
  { memoryId, sourceEpoch = 1, lexemes = ["alpha"], expiresAt = null },
) {
  await client.$executeRaw`
    INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
      "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
      ${sourceEpoch}, ${lexemes}::text[], ${lexemes.length}, ${"b".repeat(64)},
      coalesce(${expiresAt}::timestamptz, clock_timestamp() + interval '1 hour'))
  `;
}

/** Seed one fully authorized record: record + evidence + current-epoch entry. */
async function seed(
  client,
  scope,
  { memoryId = randomUUID(), lexemes = ["alpha"], type = "semantic", sourceRefs = ["session:fixture"],
    confidence = null, createdAt = null, sourceEpoch = 1, evidenceExpiresAt = null,
    entryExpiresAt = null } = {},
) {
  await insertRecord(client, scope, { memoryId, type, sourceRefs, confidence, createdAt });
  await insertEvidence(client, scope, { memoryId, sourceEpoch, expiresAt: evidenceExpiresAt });
  await insertEntry(client, scope, { memoryId, sourceEpoch, lexemes, expiresAt: entryExpiresAt });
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

test("candidate selection returns true keyword matches and a deterministic bounded ranking", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-candidate-ranking" });
    const older = await seed(client, scope, {
      lexemes: ["alpha", "beta"],
      type: "semantic",
      createdAt: new Date(Date.now() - 10 * 86_400_000).toISOString(),
    });
    const newer = await seed(client, scope, {
      lexemes: ["alpha"],
      type: "episodic",
      createdAt: new Date(Date.now() - 60_000).toISOString(),
    });
    await seed(client, scope, { lexemes: ["gamma"], type: "semantic" });

    const selector = new PostgresMemoryCandidateQuery(client);
    const first = await selector.selectCandidates(identityFor(scope), query());
    const second = await selector.selectCandidates(identityFor(scope), query());

    assert.deepEqual(first.map((hit) => hit.memoryId), [newer, older]);
    assert.deepEqual(first, second, "the same database clock state ranks identically");
    for (let i = 1; i < first.length; i += 1) {
      assert.ok(first[i - 1].score >= first[i].score, "scores are non-increasing");
    }
    for (const hit of first) {
      assert.deepEqual(Object.keys(hit).sort(), CANDIDATE_FIELDS);
      assert.equal(hit.scoreType, "keyword");
      assert.equal(hit.sourceEpoch, 1);
      assert.match(hit.sourceDigest, /^[0-9a-f]{64}$/);
      assert.match(hit.evidenceDigest, /^[0-9a-f]{64}$/);
    }
    assert.equal(first[0].kind, "episodic");

    assert.deepEqual(await selector.selectCandidates(identityFor(scope), query({ query: "absentterm" })), []);
    assert.deepEqual(await selector.selectCandidates(identityFor(scope), query({ query: "???" })), []);
  } finally {
    await closePersistenceClient(client);
  }
});

test("candidate selection fails closed on stale epoch, tombstone, expiry and lost evidence", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { epoch: 3, display: "fixture-candidate-denial" });
    const served = await seed(client, scope, { sourceEpoch: 3 });

    await seed(client, scope, { sourceEpoch: 2 }); // stale epoch
    const expiredSource = await seed(client, scope, {
      sourceEpoch: 3,
      entryExpiresAt: new Date(Date.now() - 60_000).toISOString(),
    });
    const expiredEvidence = await seed(client, scope, {
      sourceEpoch: 3,
      evidenceExpiresAt: new Date(Date.now() - 60_000).toISOString(),
    });
    const revoked = await seed(client, scope, { sourceEpoch: 3 });
    const changedPolicy = await seed(client, scope, { sourceEpoch: 3 });
    await client.$executeRaw`
      UPDATE "memory_record" SET "retention" = 'updated-fixture'
      WHERE "memory_id" = ${changedPolicy}::uuid
    `;
    const legacyRecord = randomUUID();
    await insertRecord(client, scope, { memoryId: legacyRecord });
    await insertEntry(client, scope, { memoryId: legacyRecord, sourceEpoch: 3 });
    const unindexed = await seed(client, scope, { sourceEpoch: 3, lexemes: ["delta"] });

    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
        ${revoked}::uuid, 3, 'user_deleted', clock_timestamp())
    `;

    const selector = new PostgresMemoryCandidateQuery(client);
    const hits = await selector.selectCandidates(identityFor(scope), query());

    assert.deepEqual(hits.map((hit) => hit.memoryId), [served]);
    for (const denied of [expiredSource, expiredEvidence, revoked, legacyRecord, changedPolicy]) {
      assert.ok(!hits.some((hit) => hit.memoryId === denied), "denied records never surface");
    }
    assert.deepEqual(
      (await selector.selectCandidates(identityFor(scope), query({ query: "delta" }))).map(
        (hit) => hit.memoryId,
      ),
      [unindexed],
      "an unrelated term selects only its own record",
    );

    // A scope-wide tombstone denies every record at or below its epoch.
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
        NULL, 3, 'account_revoked', clock_timestamp())
    `;
    assert.deepEqual(await selector.selectCandidates(identityFor(scope), query()), []);

    // Losing the authoritative epoch row makes every entry unavailable.
    const restoredScope = await setupScope(client, { epoch: 1, display: "fixture-candidate-noepoch" });
    await seed(client, restoredScope);
    const restoredSelector = new PostgresMemoryCandidateQuery(client);
    assert.equal((await restoredSelector.selectCandidates(identityFor(restoredScope), query())).length, 1);
    await client.$executeRaw`
      DELETE FROM "memory_index_epoch"
       WHERE "owner_id" = ${restoredScope.ownerId}::uuid AND "tenant_id" = ${restoredScope.tenantId}::uuid
    `;
    assert.deepEqual(await restoredSelector.selectCandidates(identityFor(restoredScope), query()), []);
  } finally {
    await closePersistenceClient(client);
  }
});

test("candidate selection applies kinds, source refs and time filters", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-candidate-filters" });
    const semantic = await seed(client, scope, {
      type: "semantic",
      sourceRefs: ["session:alpha-one"],
      createdAt: new Date(Date.now() - 30 * 86_400_000).toISOString(),
    });
    const episodic = await seed(client, scope, {
      type: "episodic",
      sourceRefs: ["session:beta-two"],
      createdAt: new Date(Date.now() - 3_600_000).toISOString(),
    });

    const selector = new PostgresMemoryCandidateQuery(client);
    const ids = async (overrides) =>
      (await selector.selectCandidates(identityFor(scope), query(overrides))).map((hit) => hit.memoryId);

    assert.deepEqual(await ids({ allowedKinds: ["episodic"] }), [episodic]);
    assert.deepEqual(await ids({ allowedKinds: ["semantic"] }), [semantic]);
    assert.deepEqual(await ids({ scopeRefs: ["session:alpha-one"] }), [semantic]);
    assert.deepEqual(await ids({ scopeRefs: ["session:absent"] }), []);
    assert.deepEqual(
      await ids({ timeFilter: { after: new Date(Date.now() - 7 * 86_400_000).toISOString() } }),
      [episodic],
    );
    assert.deepEqual(
      await ids({ timeFilter: { before: new Date(Date.now() - 7 * 86_400_000).toISOString() } }),
      [semantic],
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("candidate selection is bounded by the result and token budgets", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-candidate-budget" });
    for (let i = 0; i < 12; i += 1) {
      await seed(client, scope, { lexemes: ["alpha", `term${i}`], type: "semantic" });
    }

    const selector = new PostgresMemoryCandidateQuery(client);
    const byResults = await selector.selectCandidates(
      identityFor(scope),
      query({ maxResults: 5, tokenBudget: 4096 }),
    );
    assert.equal(byResults.length, 5);

    const byTokens = await selector.selectCandidates(
      identityFor(scope),
      query({ maxResults: 20, tokenBudget: 8 }),
    );
    assert.equal(byTokens.length, 8, "a token budget of 8 caps candidates at 8");

    const capped = await selector.selectCandidates(
      identityFor(scope),
      query({ maxResults: 50, tokenBudget: 8 }),
    );
    assert.equal(capped.length, 8);
  } finally {
    await closePersistenceClient(client);
  }
});

test("candidate selection denies other scopes and never echoes terms or locators", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-candidate-scope" });
    const foreign = await setupScope(client, { display: "fixture-candidate-foreign" });
    const secret = "ultrasecretterm";
    const localMemory = await seed(client, scope, { lexemes: [secret] });
    const foreignMemory = await seed(client, foreign, { lexemes: [secret] });

    const selector = new PostgresMemoryCandidateQuery(client);
    const own = await selector.selectCandidates(identityFor(scope), query({ query: secret }));
    assert.deepEqual(own.map((hit) => hit.memoryId), [localMemory]);

    const other = await selector.selectCandidates(identityFor(foreign), query({ query: secret }));
    assert.deepEqual(other.map((hit) => hit.memoryId), [foreignMemory]);

    // A scope that mixes an authorized owner with another tenant is not a scope.
    assert.deepEqual(
      await selector.selectCandidates(identityFor({ ...scope, tenantId: foreign.tenantId }), query({ query: secret })),
      [],
    );
    assert.deepEqual(
      await selector.selectCandidates(identityFor({ ...foreign, ownerId: scope.ownerId }), query({ query: secret })),
      [],
    );

    const serialized = JSON.stringify(own);
    assert.ok(!serialized.includes(secret), "terms are never returned");
    assert.ok(!serialized.includes("protected://"), "locators are never returned");
    assert.ok(!serialized.includes(localMemory) || own.some((hit) => hit.memoryId === localMemory));
    assert.ok(!serialized.includes(foreignMemory), "foreign ids are never returned");
    assert.ok(!Object.keys(own[0]).some((key) => /owner|tenant|ref|snippet/i.test(key)));
  } finally {
    await closePersistenceClient(client);
  }
});

test("candidate selection fails closed on malformed or unavailable input", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-candidate-malformed" });
    await seed(client, scope);
    const selector = new PostgresMemoryCandidateQuery(client);

    await assert.rejects(
      selector.selectCandidates({ ...identityFor(scope), ownerId: "not-a-uuid" }, query()),
      /not verifiable/,
      "an unverifiable scope never reaches the database",
    );
    await assert.rejects(
      selector.selectCandidates({ ...identityFor(scope), scopes: [] }, query()),
      /requires memory:read/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ searchStrategy: "vector" })),
      /keyword strategy/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ maxResults: 0 })),
      /maxResults/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ tokenBudget: 4 })),
      /tokenBudget/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ allowedKinds: ["Semantic"] })),
      /allowedKinds/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ query: "alpha\u0000beta" })),
      /malformed/,
    );
    await assert.rejects(
      selector.selectCandidates(identityFor(scope), query({ timeFilter: { after: "not-a-date" } })),
      /timeFilter/,
    );

    // An unavailable database fails the whole selection with no partial output.
    const unavailable = createPersistenceClient({
      connectionString: "postgresql://fixture@127.0.0.1:1/yantra_fixture",
      connectionTimeoutMs: 250,
    });
    await assert.rejects(
      new PostgresMemoryCandidateQuery(unavailable).selectCandidates(identityFor(scope), query()),
      /candidate selection is unavailable/,
    );
    await closePersistenceClient(unavailable);
  } finally {
    await closePersistenceClient(client);
  }
});
