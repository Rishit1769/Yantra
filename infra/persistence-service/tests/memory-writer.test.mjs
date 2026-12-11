// Focused tests for the *private* PostgreSQL memory publication writer
// (dream_build.md 12.7, 14.1-14.5).
//
// The writer is not a route and not a public capability. These checks drive it
// directly against a migrated PostgreSQL the way a future host adapter would:
// a host retention authority and a host lexical-projection authority supply
// independent evidence, and the writer locks the exact scope epoch and applies
// record, evidence and index entry atomically.
//
// Static assertions always run. Live assertions need a migrated PostgreSQL and
// are skipped unless YANTRA_FIXTURE_POSTGRES_URL is set (the repository's
// scripts/verify-postgres-fixture.sh supplies one).

import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { closePersistenceClient, createPersistenceClient } from "../dist/src/index.js";
import { PostgresMemoryCandidateQuery } from "../dist/src/memory-candidate-query.js";
import {
  MAX_MEMORY_LEXEMES,
  PostgresMemoryRecordWriter,
} from "../dist/src/memory-writer.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const DIGEST = "a".repeat(64);
const SOURCE_DIGEST = "b".repeat(64);
const WEEK_MS = 7 * 86_400_000;
const futureExpiry = (offsetMs = WEEK_MS) => new Date(Date.now() + offsetMs).toISOString();
// A deterministic expiry: replay and retry must observe the same authorized
// expiry for the same record, so helpers never derive it from the wall clock.
const FIXED_EXPIRY = "2099-01-01T00:00:00.000Z";

/** Read the fixture's database clock; the fixture DB clock is offset. */
async function readDbNow(client) {
  const rows = await client.$queryRaw`SELECT clock_timestamp() AS "now"`;
  return rows[0].now;
}

test("writer stays private and rejects caller-installed trust fields", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-writer/, "the writer is not a public export");

  const source = readFileSync(resolve("src/memory-writer.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /content_ref/, "the writer never touches the snake_case locator column");
  assert.doesNotMatch(source, /console\./, "the writer never logs content");
  assert.doesNotMatch(source, /\bfetch\(/, "the writer makes no external request");
  assert.doesNotMatch(source, /search_vector/, "the writer never computes the stored vector");
  assert.match(source, /FOR UPDATE/, "the scope epoch row is locked");
  assert.match(source, /clock_timestamp\(\)/, "availability uses database time");
  assert.match(source, /TransactionIsolationLevel\.Serializable/, "writes are serializable");
  assert.doesNotMatch(source, /Promise\.all/, "host ports are never sampled concurrently up front");
  assert.doesNotMatch(source, /100 \* 365/, "there is no arbitrary hundred-year expiry fallback");

  // A caller cannot smuggle lexemes/retention/evidence into the admitted shape.
  assert.throws(
    () => new PostgresMemoryRecordWriter({ client: {}, retentionAuthority: {}, projectionAuthority: {} }),
    /not configured/,
  );
});

async function setupScope(client, { epoch = 1, display = "fixture-writer" } = {}) {
  const ownerId = randomUUID();
  const tenantId = randomUUID();
  await client.owner.create({ data: { ownerId, tenantId, display } });
  await client.$executeRaw`
    INSERT INTO "memory_index_epoch" ("epoch_id", "owner_id", "tenant_id", "epoch", "reason", "updated_at")
    VALUES (${randomUUID()}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${epoch}, 'fixture', clock_timestamp())
  `;
  return { ownerId, tenantId };
}

const identityFor = ({ ownerId, tenantId }, scopes = ["memory:write"]) => ({
  subjectId: "fixture-memory-writer",
  ownerId,
  tenantId,
  scopes,
});

const admitted = (overrides = {}) => ({
  memoryId: randomUUID(),
  kind: "semantic",
  sensitivity: "private",
  contentRef: `protected://${randomUUID()}`,
  sourceRefs: ["session:writer"],
  confidence: null,
  expectedEpoch: 1,
  ...overrides,
});

function retentionFor(scope, record, overrides = {}) {
  return {
    memoryId: record.memoryId,
    ownerId: scope.ownerId,
    tenantId: scope.tenantId,
    sourceEpoch: record.expectedEpoch,
    retention: "fixture",
    expiresAt: FIXED_EXPIRY,
    evidenceDigest: DIGEST,
    ...overrides,
  };
}

function projectionFor(scope, record, overrides = {}) {
  return {
    memoryId: record.memoryId,
    ownerId: scope.ownerId,
    tenantId: scope.tenantId,
    sourceEpoch: record.expectedEpoch,
    contentRef: record.contentRef,
    lexemes: ["alpha", "beta"],
    sourceDigest: SOURCE_DIGEST,
    ...overrides,
  };
}

function writerFor(client, scope, record, retentionOverrides = {}, projectionOverrides = {}) {
  const authority = {
    calls: 0,
    async authorizeRetention() {
      this.calls += 1;
      return retentionFor(scope, record, retentionOverrides);
    },
  };
  const projection = {
    calls: 0,
    async projectLexicalTerms() {
      this.calls += 1;
      return projectionFor(scope, record, projectionOverrides);
    },
  };
  return {
    writer: new PostgresMemoryRecordWriter({
      client,
      retentionAuthority: authority,
      projectionAuthority: projection,
    }),
    authority,
    projection,
  };
}

async function countRows(client, scope, memoryId) {
  const rows = await client.$queryRaw`
    SELECT (SELECT count(*) FROM "memory_record"
             WHERE "memory_id" = ${memoryId}::uuid AND "owner_id" = ${scope.ownerId}::uuid
               AND "tenant_id" = ${scope.tenantId}::uuid)::int AS records,
           (SELECT count(*) FROM "memory_retention_evidence"
             WHERE "memory_id" = ${memoryId}::uuid)::int AS evidence,
           (SELECT count(*) FROM "memory_index_entry"
             WHERE "memory_id" = ${memoryId}::uuid)::int AS entries
  `;
  return rows[0];
}

test("publication commits record, evidence and index entry at the exact epoch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-happy" });
    const record = admitted({ confidence: 0.5 });
    const expiresAt = futureExpiry();
    const { writer } = writerFor(client, scope, record, { expiresAt });

    const published = await writer.publishMemoryRecord(identityFor(scope), record);

    assert.equal(published.memoryId, record.memoryId);
    assert.equal(published.kind, "semantic");
    assert.equal(published.sourceEpoch, 1);
    assert.equal(published.sourceDigest, SOURCE_DIGEST);
    assert.equal(published.evidenceDigest, DIGEST);
    assert.equal(published.replay, false);
    assert.deepEqual(
      Object.keys(published).sort(),
      ["createdAt", "evidenceDigest", "kind", "memoryId", "replay", "sourceDigest", "sourceEpoch"],
    );

    const stored = await client.memoryRecord.findUnique({
      where: { memoryId: record.memoryId },
      select: { ownerId: true, tenantId: true, type: true, contentRef: true, retention: true },
    });
    assert.equal(stored.ownerId, scope.ownerId);
    assert.equal(stored.tenantId, scope.tenantId);
    assert.equal(stored.contentRef, record.contentRef);
    assert.equal(stored.retention, "fixture");

    const entry = await client.memoryIndexEntry.findFirst({
      where: { memoryId: record.memoryId },
      select: { sourceEpoch: true, lexemes: true, termCount: true, sourceDigest: true, expiresAt: true },
    });
    assert.equal(entry.sourceEpoch, 1);
    assert.deepEqual(entry.lexemes, ["alpha", "beta"]);
    assert.equal(entry.termCount, 2);
    assert.equal(entry.sourceDigest, SOURCE_DIGEST);
    assert.equal(
      entry.expiresAt.toISOString(),
      new Date(expiresAt).toISOString(),
      "the index entry carries the exact authorized expiry",
    );

    const rows = await countRows(client, scope, record.memoryId);
    assert.deepEqual(rows, { records: 1, evidence: 1, entries: 1 });

    // Exactly replaying the same evidence is idempotent and adds no rows.
    const replay = await writer.publishMemoryRecord(identityFor(scope), record);
    assert.equal(replay.replay, true);
    assert.equal(replay.createdAt, published.createdAt);
    assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 1, evidence: 1, entries: 1 });
  } finally {
    await closePersistenceClient(client);
  }
});

test("published records become candidates only after the exact commit", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-candidates" });
    const selector = new PostgresMemoryCandidateQuery(client);
    const searchIdentity = { ...identityFor(scope), scopes: ["memory:read"] };
    const query = { query: "hydratedterm", maxResults: 5, tokenBudget: 64, searchStrategy: "keyword" };

    assert.deepEqual(await selector.selectCandidates(searchIdentity, query), []);

    const record = admitted();
    const expiresAt = futureExpiry();
    const { writer } = writerFor(
      client, scope, record,
      { expiresAt },
      { lexemes: ["hydratedterm", "other"] },
    );
    const published = await writer.publishMemoryRecord(identityFor(scope), record);
    assert.equal(published.sourceEpoch, 1);

    const hits = await selector.selectCandidates(searchIdentity, query);
    assert.deepEqual(hits.map((hit) => hit.memoryId), [record.memoryId]);
    assert.equal(hits[0].sourceEpoch, 1);
    assert.equal(hits[0].sourceDigest, SOURCE_DIGEST);
    assert.equal(hits[0].evidenceDigest, DIGEST);
    assert.equal(hits[0].retentionExpiresAt, new Date(expiresAt).toISOString());
  } finally {
    await closePersistenceClient(client);
  }
});

test("publication refuses forged evidence, scope and caller trust", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-forged" });
    const foreign = await setupScope(client, { display: "fixture-writer-forged-foreign" });
    const record = admitted();
    const identity = identityFor(scope);

    const cases = [
      ["retention record mismatch", { retentionOverrides: { memoryId: randomUUID() } }, /unverifiable result/],
      ["retention owner mismatch", { retentionOverrides: { ownerId: randomUUID() } }, /unverifiable result/],
      ["retention tenant mismatch", { retentionOverrides: { tenantId: randomUUID() } }, /unverifiable result/],
      ["retention epoch mismatch", { retentionOverrides: { sourceEpoch: 2 } }, /unverifiable result/],
      ["retention label malformed", { retentionOverrides: { retention: "Bad Label" } }, /unverifiable result/],
      ["evidence digest malformed", { retentionOverrides: { evidenceDigest: "ABC" } }, /unverifiable result/],
      ["expiry missing", { retentionOverrides: { expiresAt: null } }, /unverifiable result/],
      ["expiry malformed", { retentionOverrides: { expiresAt: "not-a-date" } }, /unverifiable result/],
      ["projection record mismatch", { projectionOverrides: { memoryId: randomUUID() } }, /unverifiable result/],
      ["projection owner mismatch", { projectionOverrides: { ownerId: randomUUID() } }, /unverifiable result/],
      ["projection tenant mismatch", { projectionOverrides: { tenantId: randomUUID() } }, /unverifiable result/],
      ["projection epoch mismatch", { projectionOverrides: { sourceEpoch: 2 } }, /unverifiable result/],
      ["projection locator mismatch", { projectionOverrides: { contentRef: "protected://other" } }, /unverifiable result/],
      ["source digest malformed", { projectionOverrides: { sourceDigest: "xyz" } }, /unverifiable result/],
      ["too many lexemes", { projectionOverrides: { lexemes: Array.from({ length: MAX_MEMORY_LEXEMES + 1 }, (_, i) => `t${i}`) } }, /unverifiable result/],
      ["lexeme with whitespace", { projectionOverrides: { lexemes: ["two words"] } }, /unverifiable result/],
      ["empty lexeme", { projectionOverrides: { lexemes: [""] } }, /unverifiable result/],
      ["oversized lexeme", { projectionOverrides: { lexemes: ["x".repeat(129)] } }, /unverifiable result/],
      ["derivation over the byte bound", { projectionOverrides: { lexemes: Array.from({ length: 100 }, () => "y".repeat(100)) } }, /unverifiable result/],
    ];
    for (const [label, overrides, expected] of cases) {
      const { writer } = writerFor(client, scope, record, overrides.retentionOverrides, overrides.projectionOverrides);
      await assert.rejects(
        writer.publishMemoryRecord(identity, record),
        expected,
        `${label} must fail closed`,
      );
      assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 0, evidence: 0, entries: 0 }, label);
    }

    // Null grants are denials, not empty publications.
    for (const override of [{ retention: true }, { projection: true }]) {
      const authority = { async authorizeRetention() { return override.retention ? null : retentionFor(scope, record); } };
      const projection = { async projectLexicalTerms() { return override.projection ? null : projectionFor(scope, record); } };
      const writer = new PostgresMemoryRecordWriter({ client, retentionAuthority: authority, projectionAuthority: projection });
      await assert.rejects(writer.publishMemoryRecord(identity, record), /not authorized/);
    }

    // The caller cannot install terms or retention evidence in the input.
    const { writer: cleanWriter } = writerFor(client, scope, record);
    for (const extra of [{ lexemes: ["alpha"] }, { retention: "fixture" }, { evidenceDigest: DIGEST }, { expectedEpoch: "1" }]) {
      await assert.rejects(
        cleanWriter.publishMemoryRecord(identity, { ...record, ...extra }),
        /unsupported field|expectedEpoch/,
      );
    }
    await assert.rejects(
      cleanWriter.publishMemoryRecord({ ...identity, scopes: ["memory:read"] }, record),
      /requires memory:write/,
    );

    // A mixed owner/tenant identity has no locked epoch row and fails closed.
    const mixed = { ownerId: scope.ownerId, tenantId: foreign.tenantId };
    await assert.rejects(
      writerFor(client, mixed, record).writer.publishMemoryRecord(identityFor(mixed), record),
      /not provisioned/,
    );

    // A record identifier owned by another scope is never adopted.
    const otherRecord = admitted();
    const otherWriter = writerFor(client, foreign, otherRecord);
    await otherWriter.writer.publishMemoryRecord(identityFor(foreign), otherRecord);
    const hijack = { ...otherRecord };
    await assert.rejects(
      writerFor(client, scope, hijack).writer.publishMemoryRecord(identity, hijack),
      /conflicts with committed state/,
    );
    const foreignRows = await countRows(client, foreign, otherRecord.memoryId);
    assert.deepEqual(foreignRows, { records: 1, evidence: 1, entries: 1 }, "the foreign publication is untouched");
  } finally {
    await closePersistenceClient(client);
  }
});

test("denied retention never reaches the lexical projection port", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-retention-gate" });
    const identity = identityFor(scope);

    // Null retention decision: no projection of protected content at all.
    const deniedRecord = admitted();
    let projectionCalls = 0;
    const deniedWriter = new PostgresMemoryRecordWriter({
      client,
      retentionAuthority: { async authorizeRetention() { return null; } },
      projectionAuthority: {
        async projectLexicalTerms() {
          projectionCalls += 1;
          return projectionFor(scope, deniedRecord);
        },
      },
    });
    await assert.rejects(deniedWriter.publishMemoryRecord(identity, deniedRecord), /not authorized/);
    assert.equal(projectionCalls, 0, "a denied retention grant must not trigger a projection");

    // A retention port failure is unavailable, still with no projection.
    const failingRecord = admitted();
    const failingWriter = new PostgresMemoryRecordWriter({
      client,
      retentionAuthority: { async authorizeRetention() { throw new Error("host retention down"); } },
      projectionAuthority: {
        async projectLexicalTerms() {
          projectionCalls += 1;
          return projectionFor(scope, failingRecord);
        },
      },
    });
    await assert.rejects(failingWriter.publishMemoryRecord(identity, failingRecord), /unavailable/);
    assert.equal(projectionCalls, 0, "an unavailable retention port must not trigger a projection");

    for (const record of [deniedRecord, failingRecord]) {
      assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 0, evidence: 0, entries: 0 });
    }
  } finally {
    await closePersistenceClient(client);
  }
});

test("host authorities are consulted only after the exact epoch lock", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-order" });
    const record = admitted();
    const order = [];
    const instrumented = orderingClient(client, order);

    const authority = {
      async authorizeRetention() {
        order.push("retention");
        return retentionFor(scope, record);
      },
    };
    const projection = {
      async projectLexicalTerms() {
        order.push("projection");
        return projectionFor(scope, record);
      },
    };
    const writer = new PostgresMemoryRecordWriter({
      client: instrumented,
      retentionAuthority: authority,
      projectionAuthority: projection,
    });
    await writer.publishMemoryRecord(identityFor(scope), record);

    const lockAt = order.indexOf("lock");
    const retentionAt = order.indexOf("retention");
    const projectionAt = order.indexOf("projection");
    assert.ok(lockAt >= 0, "the epoch row is locked before any host call");
    assert.ok(retentionAt > lockAt, "retention is authorized under the lock");
    assert.ok(projectionAt > retentionAt, "projection is requested only after retention");
  } finally {
    await closePersistenceClient(client);
  }
});

test("a grant that expires while projection awaits is denied", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-await-expiry" });
    const record = admitted();
    const dbNow = await readDbNow(client);
    const authority = {
      calls: 0,
      async authorizeRetention() {
        this.calls += 1;
        // Valid when authorized on the database clock, expired long before the
        // projection returns.
        return retentionFor(scope, record, {
          expiresAt: new Date(dbNow.getTime() + 1_000).toISOString(),
        });
      },
    };
    const projection = {
      calls: 0,
      async projectLexicalTerms() {
        this.calls += 1;
        await new Promise((resolve) => setTimeout(resolve, 2_000));
        return projectionFor(scope, record);
      },
    };
    const writer = new PostgresMemoryRecordWriter({
      client,
      retentionAuthority: authority,
      projectionAuthority: projection,
    });

    await assert.rejects(writer.publishMemoryRecord(identityFor(scope), record), /retention window has expired/);
    assert.equal(projection.calls, 1, "the projection was requested once and then discarded");
    assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 0, evidence: 0, entries: 0 });
  } finally {
    await closePersistenceClient(client);
  }
});

test("a retried attempt re-authorizes instead of reusing earlier evidence", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-retry" });
    const record = admitted();
    const authority = { calls: 0, async authorizeRetention() { this.calls += 1; return retentionFor(scope, record); } };
    const projection = { calls: 0, async projectLexicalTerms() { this.calls += 1; return projectionFor(scope, record); } };
    const writer = new PostgresMemoryRecordWriter({
      client: retryOnceClient(client),
      retentionAuthority: authority,
      projectionAuthority: projection,
    });

    const published = await writer.publishMemoryRecord(identityFor(scope), record);
    assert.equal(published.replay, false);
    assert.equal(authority.calls, 2, "retention is re-authorized inside the second attempt");
    assert.equal(projection.calls, 2, "projection is re-derived inside the second attempt");
    assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 1, evidence: 1, entries: 1 });
  } finally {
    await closePersistenceClient(client);
  }
});

test("publication fails closed on stale epoch, expiry and revocation", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { epoch: 2, display: "fixture-writer-bounds" });
    const record = admitted({ expectedEpoch: 2 });
    const identity = identityFor(scope);

    const stale = writerFor(client, scope, { ...record, expectedEpoch: 1 });
    await assert.rejects(
      stale.writer.publishMemoryRecord(identity, { ...record, expectedEpoch: 1 }),
      /epoch is stale/,
    );

    const expired = writerFor(client, scope, record, {
      expiresAt: new Date(Date.now() - 60_000).toISOString(),
    });
    await assert.rejects(expired.writer.publishMemoryRecord(identity, record), /retention window has expired/);

    const revokedRecord = admitted({ expectedEpoch: 2 });
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
        ${revokedRecord.memoryId}::uuid, 1, 'user_deleted', clock_timestamp())
    `;
    const revokedWriter = writerFor(client, scope, revokedRecord);
    await assert.rejects(revokedWriter.writer.publishMemoryRecord(identity, revokedRecord), /revoked/);
    assert.equal(revokedWriter.authority.calls, 0, "a revoked record is denied before retention");
    assert.equal(revokedWriter.projection.calls, 0, "a revoked record never reaches projection");
    assert.deepEqual(await countRows(client, scope, revokedRecord.memoryId), { records: 0, evidence: 0, entries: 0 });

    // A scope-wide tombstone at the current epoch denies every publication.
    const scopeWide = await setupScope(client, { epoch: 2, display: "fixture-writer-scope-tombstone" });
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scopeWide.ownerId}::uuid, ${scopeWide.tenantId}::uuid,
        NULL, 2, 'account_revoked', clock_timestamp())
    `;
    const scopeRecord = admitted({ expectedEpoch: 2 });
    const scopeWriter = writerFor(client, scopeWide, scopeRecord);
    await assert.rejects(
      scopeWriter.writer.publishMemoryRecord(identityFor(scopeWide), scopeRecord),
      /revoked/,
    );

    // Missing epoch provision makes publication unavailable, never implicit.
    const unprovisioned = await setupScope(client, { display: "fixture-writer-noepoch" });
    await client.$executeRaw`
      DELETE FROM "memory_index_epoch"
       WHERE "owner_id" = ${unprovisioned.ownerId}::uuid AND "tenant_id" = ${unprovisioned.tenantId}::uuid
    `;
    const unprovisionedRecord = admitted();
    const unprovisionedWriter = writerFor(client, unprovisioned, unprovisionedRecord);
    await assert.rejects(
      unprovisionedWriter.writer.publishMemoryRecord(identityFor(unprovisioned), unprovisionedRecord),
      /not provisioned/,
    );

    // A changed replay of a committed record is a conflict and never overwrites.
    const committed = admitted({ expectedEpoch: 2 });
    const first = writerFor(client, scope, committed);
    await first.writer.publishMemoryRecord(identity, committed);
    const changed = writerFor(client, scope, committed, {}, { lexemes: ["differentterm"], sourceDigest: "c".repeat(64) });
    await assert.rejects(changed.writer.publishMemoryRecord(identity, committed), /conflicts with committed state/);
    const stored = await client.memoryIndexEntry.findFirst({
      where: { memoryId: committed.memoryId },
      select: { lexemes: true, sourceDigest: true },
    });
    assert.deepEqual(stored.lexemes, ["alpha", "beta"]);
    assert.equal(stored.sourceDigest, SOURCE_DIGEST);
  } finally {
    await closePersistenceClient(client);
  }
});

test("publication rolls back atomically when the index insert fails", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-rollback" });
    const record = admitted();
    const failing = failingEntryClient(client);
    const { writer } = writerFor(failing, scope, record);
    await assert.rejects(writer.publishMemoryRecord(identityFor(scope), record), /unavailable/);
    assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 0, evidence: 0, entries: 0 }, "record and evidence rolled back");
  } finally {
    await closePersistenceClient(client);
  }
});

test("concurrent identical publications converge to one committed row", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-writer-concurrent" });
    const record = admitted();
    const { writer } = writerFor(client, scope, record);
    const results = await Promise.all([
      writer.publishMemoryRecord(identityFor(scope), record),
      writer.publishMemoryRecord(identityFor(scope), record),
    ]);
    assert.equal(results.filter((result) => result.replay === false).length, 1);
    assert.equal(results.filter((result) => result.replay === true).length, 1);
    assert.deepEqual(await countRows(client, scope, record.memoryId), { records: 1, evidence: 1, entries: 1 });

    // Concurrent conflicting publications settle with exactly one winner.
    const contested = admitted();
    const winner = writerFor(client, scope, contested);
    const loser = writerFor(client, scope, contested, {}, { lexemes: ["contestedterm"], sourceDigest: "d".repeat(64) });
    const settled = await Promise.allSettled([
      winner.writer.publishMemoryRecord(identityFor(scope), contested),
      loser.writer.publishMemoryRecord(identityFor(scope), contested),
    ]);
    const fulfilled = settled.filter((entry) => entry.status === "fulfilled");
    const rejected = settled.filter((entry) => entry.status === "rejected");
    assert.equal(fulfilled.length, 1, "exactly one publication commits");
    assert.equal(rejected.length, 1, "the conflicting publication fails closed");
    assert.deepEqual(await countRows(client, scope, contested.memoryId), { records: 1, evidence: 1, entries: 1 });
  } finally {
    await closePersistenceClient(client);
  }
});

/** Wrap the client so the index-entry insert fails inside the transaction. */
function failingEntryClient(client) {
  return new Proxy(client, {
    get(target, property) {
      if (property === "$transaction") {
        return (operation, options) =>
          target.$transaction(
            (tx) =>
              operation(
                new Proxy(tx, {
                  get(txTarget, txProperty) {
                    if (txProperty === "memoryIndexEntry") {
                      return {
                        create: async () => {
                          throw new Error("injected index write failure");
                        },
                      };
                    }
                    const value = txTarget[txProperty];
                    return typeof value === "function" ? value.bind(txTarget) : value;
                  },
                }),
              ),
            options,
          );
      }
      const value = target[property];
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}

/** Record the order of the epoch lock and clock samples relative to host ports. */
function orderingClient(client, order) {
  return new Proxy(client, {
    get(target, property) {
      if (property === "$transaction") {
        return (operation, options) =>
          target.$transaction(
            (tx) =>
              operation(
                new Proxy(tx, {
                  get(txTarget, txProperty) {
                    if (txProperty === "$queryRaw") {
                      return (sql, ...args) => {
                        const text = typeof sql?.sql === "string" ? sql.sql : "";
                        if (text.includes("FOR UPDATE")) {
                          order.push("lock");
                        } else if (text.includes("clock_timestamp")) {
                          order.push("clock");
                        }
                        return txTarget.$queryRaw(sql, ...args);
                      };
                    }
                    const value = txTarget[txProperty];
                    return typeof value === "function" ? value.bind(txTarget) : value;
                  },
                }),
              ),
            options,
          );
      }
      const value = target[property];
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}

/**
 * Fail the first transaction after its body ran (so the host ports were
 * consulted), which forces one retry without committing the first attempt.
 */
function retryOnceClient(client) {
  let failed = false;
  return new Proxy(client, {
    get(target, property) {
      if (property === "$transaction") {
        return async (operation, options) => {
          if (!failed) {
            failed = true;
            await target.$transaction(async (tx) => {
              await operation(tx);
              throw Object.assign(new Error("injected serialization conflict"), {
                name: "DriverAdapterError",
                cause: { kind: "TransactionWriteConflict" },
              });
            }, options);
            throw new Error("unreachable: the injected conflict must propagate");
          }
          return target.$transaction(operation, options);
        };
      }
      const value = target[property];
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}
