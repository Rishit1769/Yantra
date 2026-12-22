// Focused tests for the *private* PostgreSQL protected-memory cleanup writer
// (dream_build.md 12.7, 14.3-14.5).
//
// The cleaner is not a route and not a public capability. These checks drive it
// directly against a migrated PostgreSQL together with the private publication
// and revocation writers: a host cleanup authority authorizes exactly one
// revoked record's current tombstone, and the cleaner deletes only that record's
// derived lexical/retention rows, independently verifies the postcondition and
// returns bounded idempotent evidence while preserving the tombstone, epoch,
// record metadata and every other record/scope.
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
import { ForbiddenError } from "../dist/src/errors.js";
import { PostgresMemoryCandidateQuery } from "../dist/src/memory-candidate-query.js";
import { PostgresMemoryCleanup } from "../dist/src/memory-cleanup.js";
import { PostgresMemorySearchStore } from "../dist/src/memory-hydration.js";
import { PostgresMemoryRecordRevoker } from "../dist/src/memory-revocation.js";
import { PostgresMemoryRecordWriter } from "../dist/src/memory-writer.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const DIGEST = "a".repeat(64);
const SOURCE_DIGEST = "b".repeat(64);
const FIXED_EXPIRY = "2099-01-01T00:00:00.000Z";
const SEARCH_QUERY = {
  query: "cleanupterm",
  maxResults: 5,
  tokenBudget: 64,
  searchStrategy: "keyword",
};

test("cleanup writer stays private and preserves tombstones, epoch and records", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-cleanup/, "the cleaner is not a public export");

  const source = readFileSync(resolve("src/memory-cleanup.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /console\./, "the cleaner never logs");
  assert.doesNotMatch(source, /\bfetch\(/, "the cleaner makes no external request");
  assert.doesNotMatch(source, /content_ref/, "the cleaner never touches the locator column");
  assert.doesNotMatch(source, /memoryRecord\.delete/, "record metadata is never deleted");
  assert.doesNotMatch(
    source,
    /memoryRevocation\.(delete|deleteMany|update|updateMany|create|upsert)/,
    "the tombstone ledger is never mutated",
  );
  assert.doesNotMatch(source, /memoryIndexEpoch\.update/, "the scope epoch is never advanced");
  assert.doesNotMatch(
    source,
    /memoryIndexEntry\.deleteMany\(\s*\{\s*\}\s*\)/,
    "deletes are exact-record scoped",
  );
  assert.match(source, /FOR UPDATE/, "the scope epoch row is locked in the shared order");
  assert.match(source, /clock_timestamp\(\)/, "the database clock is sampled after locks");
  assert.match(source, /TransactionIsolationLevel\.Serializable/, "cleanup is serializable");
  assert.match(source, /memoryIndexEntry\.deleteMany/, "derived lexical rows are cleaned");
  assert.match(source, /memoryRetentionEvidence\.deleteMany/, "linked derived evidence is cleaned");

  assert.throws(
    () => new PostgresMemoryCleanup({ client: {}, authority: {} }),
    /not configured/,
  );
});

async function setupScope(client, { epoch = 1, display = "fixture-cleanup" } = {}) {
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
  subjectId: "fixture-memory-cleanup",
  ownerId,
  tenantId,
  scopes,
});

const admitted = (overrides = {}) => ({
  memoryId: randomUUID(),
  kind: "semantic",
  sensitivity: "private",
  contentRef: `protected://${randomUUID()}`,
  sourceRefs: ["session:cleanup"],
  confidence: null,
  expectedEpoch: 1,
  ...overrides,
});

const retentionFor = (scope, record, overrides = {}) => ({
  memoryId: record.memoryId,
  ownerId: scope.ownerId,
  tenantId: scope.tenantId,
  sourceEpoch: record.expectedEpoch,
  retention: "fixture",
  expiresAt: FIXED_EXPIRY,
  evidenceDigest: DIGEST,
  ...overrides,
});

const projectionFor = (scope, record, overrides = {}) => ({
  memoryId: record.memoryId,
  ownerId: scope.ownerId,
  tenantId: scope.tenantId,
  sourceEpoch: record.expectedEpoch,
  contentRef: record.contentRef,
  lexemes: ["cleanupterm", "otherterm"],
  sourceDigest: SOURCE_DIGEST,
  ...overrides,
});

function publisherFor(client, scope, record, retentionOverrides = {}, projectionOverrides = {}) {
  const writer = new PostgresMemoryRecordWriter({
    client,
    retentionAuthority: {
      async authorizeRetention() {
        return retentionFor(scope, record, retentionOverrides);
      },
    },
    projectionAuthority: {
      async projectLexicalTerms() {
        return projectionFor(scope, record, projectionOverrides);
      },
    },
  });
  return (identity = identityFor(scope)) => writer.publishMemoryRecord(identity, record);
}

const revocationRequest = (record, overrides = {}) => ({
  memoryId: record.memoryId,
  expectedEpoch: record.expectedEpoch,
  requestRef: `request:${randomUUID()}`,
  ...overrides,
});

function revokerFor(client, scope, request, grantOverrides = {}) {
  const authority = {
    async authorizeRevocation(_identity, target) {
      if (grantOverrides === null) {
        return null;
      }
      return {
        memoryId: target.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        sourceEpoch: target.expectedEpoch,
        reason: "user_deleted",
        requestRef: target.requestRef,
        ...grantOverrides,
      };
    },
  };
  return new PostgresMemoryRecordRevoker({ client, authority });
}

async function revoke(client, scope, record) {
  const request = revocationRequest(record);
  await revokerFor(client, scope, request).revokeMemoryRecord(identityFor(scope), request);
  const tombstone = await client.memoryRevocation.findFirst({
    where: { ownerId: scope.ownerId, tenantId: scope.tenantId, memoryId: record.memoryId },
    select: {
      revocationId: true,
      sourceEpoch: true,
      reason: true,
      requestRef: true,
      revokedAt: true,
    },
  });
  assert.ok(tombstone !== null, "fixture revocation tombstone exists");
  return tombstone;
}

const cleanupRequest = (record, overrides = {}) => ({
  memoryId: record.memoryId,
  requestRef: `request:${randomUUID()}`,
  ...overrides,
});

function cleanerFor(client, scope, tombstone, grantOverrides = {}) {
  const authority = {
    calls: 0,
    async authorizeCleanup(_identity, target) {
      this.calls += 1;
      if (grantOverrides === null) {
        return null;
      }
      return {
        memoryId: target.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        revocationId: tombstone.revocationId,
        revokedEpoch: tombstone.sourceEpoch,
        requestRef: target.requestRef,
        ...grantOverrides,
      };
    },
  };
  return { cleaner: new PostgresMemoryCleanup({ client, authority }), authority };
}

async function insertStaleDerivedRows(client, scope, memoryId, { sourceEpoch = 2, terms = ["cleanupterm"] } = {}) {
  await client.$executeRaw`
    INSERT INTO "memory_index_entry"
      ("entry_id", "memory_id", "owner_id", "tenant_id", "source_epoch", "lexemes",
       "term_count", "source_digest", "expires_at")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${scope.ownerId}::uuid,
            ${scope.tenantId}::uuid, ${sourceEpoch}, ${terms}::text[], ${terms.length},
            ${SOURCE_DIGEST}, clock_timestamp() + interval '7 days')
  `;
  await client.$executeRaw`
    INSERT INTO "memory_retention_evidence"
      ("evidence_id", "memory_id", "owner_id", "tenant_id", "retention",
       "expires_at", "source_epoch", "evidence_digest")
    VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${scope.ownerId}::uuid,
            ${scope.tenantId}::uuid, 'fixture', clock_timestamp() + interval '7 days',
            ${sourceEpoch}, ${DIGEST})
  `;
}

async function stateOf(client, scope, memoryId) {
  const rows = await client.$queryRaw`
    SELECT (SELECT count(*) FROM "memory_record"
             WHERE "memory_id" = ${memoryId}::uuid AND "owner_id" = ${scope.ownerId}::uuid
               AND "tenant_id" = ${scope.tenantId}::uuid)::int AS records,
           (SELECT count(*) FROM "memory_retention_evidence"
             WHERE "memory_id" = ${memoryId}::uuid AND "owner_id" = ${scope.ownerId}::uuid
               AND "tenant_id" = ${scope.tenantId}::uuid)::int AS evidence,
           (SELECT count(*) FROM "memory_index_entry"
             WHERE "memory_id" = ${memoryId}::uuid AND "owner_id" = ${scope.ownerId}::uuid
               AND "tenant_id" = ${scope.tenantId}::uuid)::int AS entries,
           (SELECT count(*) FROM "memory_revocation"
             WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
               AND "memory_id" = ${memoryId}::uuid)::int AS tombstones,
           (SELECT "epoch" FROM "memory_index_epoch"
             WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS epoch
  `;
  return rows[0];
}

const candidateIds = async (client, scope) =>
  (await new PostgresMemoryCandidateQuery(client).selectCandidates(
    identityFor(scope, ["memory:read"]),
    SEARCH_QUERY,
  )).map((candidate) => candidate.memoryId);

function searchStore(client) {
  return new PostgresMemorySearchStore({
    client,
    authority: {
      async authorizeHydration(_identity, candidates) {
        return {
          purpose: "recall",
          destination: "model:session",
          memoryIds: candidates.map((candidate) => candidate.memoryId),
        };
      },
    },
    resolver: {
      async resolveProtectedContent(request) {
        return { ...request, content: `snippet for ${request.memoryId}` };
      },
    },
  });
}

test("cleanup deletes only the revoked record's derived rows and replays exactly", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-cleanup-happy" });
    const foreign = await setupScope(client, { display: "fixture-cleanup-foreign" });
    const target = admitted();
    const kept = admitted({ memoryId: randomUUID() });
    const foreignRecord = admitted();
    await publisherFor(client, scope, target)(identityFor(scope));
    await publisherFor(client, scope, kept)(identityFor(scope));
    await publisherFor(client, foreign, foreignRecord)(identityFor(foreign));

    const tombstone = await revoke(client, scope, target);
    const metadataBefore = await client.memoryRecord.findUnique({
      where: { memoryId: target.memoryId },
      select: { contentRef: true, type: true, sourceRefs: true, retention: true },
    });

    // A delayed stale re-projection writes lexical/retention rows after the
    // revocation; cleanup must remove every derived row for that exact record.
    await insertStaleDerivedRows(client, scope, target.memoryId, { sourceEpoch: 0, terms: ["oldterm"] });
    await insertStaleDerivedRows(client, scope, target.memoryId, { sourceEpoch: 2, terms: ["cleanupterm"] });
    assert.deepEqual(await stateOf(client, scope, target.memoryId), {
      records: 1, evidence: 2, entries: 2, tombstones: 1, epoch: 2,
    });

    const request = cleanupRequest(target);
    const { cleaner, authority } = cleanerFor(client, scope, tombstone);
    const cleaned = await cleaner.cleanupMemoryRecord(identityFor(scope), request);
    assert.deepEqual(Object.keys(cleaned).sort(), [
      "deletedIndexEntries",
      "deletedRetentionEvidence",
      "epoch",
      "memoryId",
      "replay",
      "revocationId",
      "revokedAt",
      "revokedEpoch",
    ]);
    assert.equal(authority.calls, 1);
    assert.equal(cleaned.memoryId, target.memoryId);
    assert.equal(cleaned.revocationId, tombstone.revocationId);
    assert.equal(cleaned.revokedEpoch, tombstone.sourceEpoch);
    assert.equal(cleaned.epoch, 2, "cleanup never advances the epoch");
    assert.equal(cleaned.revokedAt, tombstone.revokedAt.toISOString());
    assert.equal(cleaned.deletedIndexEntries, 2);
    assert.equal(cleaned.deletedRetentionEvidence, 2);
    assert.equal(cleaned.replay, false);

    assert.deepEqual(await stateOf(client, scope, target.memoryId), {
      records: 1, evidence: 0, entries: 0, tombstones: 1, epoch: 2,
    });
    const tombstoneAfter = await client.memoryRevocation.findFirst({
      where: { ownerId: scope.ownerId, tenantId: scope.tenantId, memoryId: target.memoryId },
      select: {
        revocationId: true,
        sourceEpoch: true,
        reason: true,
        requestRef: true,
        revokedAt: true,
      },
    });
    assert.deepEqual(tombstoneAfter, tombstone, "tombstone and original audit are preserved");
    const metadataAfter = await client.memoryRecord.findUnique({
      where: { memoryId: target.memoryId },
      select: { contentRef: true, type: true, sourceRefs: true, retention: true },
    });
    assert.deepEqual(metadataAfter, metadataBefore, "record metadata and locator policy are preserved");

    // Other records in the same scope and foreign scopes keep their derived rows.
    assert.deepEqual(await stateOf(client, scope, kept.memoryId), {
      records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 2,
    });
    assert.deepEqual(await stateOf(client, foreign, foreignRecord.memoryId), {
      records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 1,
    });
    assert.deepEqual(await candidateIds(client, scope), []);
    assert.deepEqual(
      (await searchStore(client).searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY)).hits,
      [],
    );
    assert.deepEqual(await candidateIds(client, foreign), [foreignRecord.memoryId]);

    // Exact replay deletes nothing and returns the same bounded evidence.
    const replay = await cleaner.cleanupMemoryRecord(identityFor(scope), request);
    assert.deepEqual(replay, { ...cleaned, deletedIndexEntries: 0, deletedRetentionEvidence: 0, replay: true });
    assert.deepEqual(await stateOf(client, scope, target.memoryId), {
      records: 1, evidence: 0, entries: 0, tombstones: 1, epoch: 2,
    });
  } finally {
    await closePersistenceClient(client);
  }
});

test("cleanup denies before delete and is bound to the exact record, scope and tombstone", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-cleanup-scope" });
    const foreign = await setupScope(client, { display: "fixture-cleanup-scope-foreign" });
    const target = admitted();
    await publisherFor(client, scope, target)(identityFor(scope));
    const tombstone = await revoke(client, scope, target);
    await insertStaleDerivedRows(client, scope, target.memoryId, { sourceEpoch: 2 });
    const request = cleanupRequest(target);
    const before = await stateOf(client, scope, target.memoryId);

    const denied = [
      ["null grant", null, /not authorized/],
      ["foreign owner", { ownerId: foreign.ownerId }, /unverifiable result/],
      ["foreign tenant", { tenantId: foreign.tenantId }, /unverifiable result/],
      ["other target", { memoryId: randomUUID() }, /unverifiable result/],
      ["other tombstone", { revocationId: randomUUID() }, /unverifiable result/],
      ["wrong tombstone epoch", { revokedEpoch: 0 }, /unverifiable result/],
      ["other request", { requestRef: "request:foreign" }, /unverifiable result/],
      ["malformed tombstone id", { revocationId: "not-a-uuid" }, /unverifiable result/],
    ];
    for (const [label, overrides, expected] of denied) {
      const { cleaner } = cleanerFor(client, scope, tombstone, overrides);
      await assert.rejects(cleaner.cleanupMemoryRecord(identityFor(scope), request), expected, label);
      assert.deepEqual(await stateOf(client, scope, target.memoryId), before, `${label} must not delete`);
    }

    // The caller cannot name scope, tombstone, epoch or reason fields.
    const clean = cleanerFor(client, scope, tombstone).cleaner;
    for (const extra of [
      { ownerId: scope.ownerId },
      { revocationId: tombstone.revocationId },
      { revokedEpoch: 1 },
      { reason: "user_deleted" },
      { contentRef: "protected://foreign" },
    ]) {
      await assert.rejects(
        clean.cleanupMemoryRecord(identityFor(scope), { ...request, ...extra }),
        /unsupported field/,
      );
    }
    await assert.rejects(
      clean.cleanupMemoryRecord(identityFor(scope, ["memory:read"]), request),
      /requires memory:write/,
    );
    await assert.rejects(
      clean.cleanupMemoryRecord(identityFor({ ownerId: scope.ownerId, tenantId: foreign.tenantId }), request),
      /not provisioned/,
    );

    // A failing cleanup authority is unavailable, never a silent delete.
    const failing = new PostgresMemoryCleanup({
      client,
      authority: {
        async authorizeCleanup() {
          throw new ForbiddenError("sensitive-fixture", "host-only diagnostic");
        },
      },
    });
    await assert.rejects(failing.cleanupMemoryRecord(identityFor(scope), request), /unavailable/);
    assert.deepEqual(await stateOf(client, scope, target.memoryId), before);

    // A non-revoked record is not cleanup-eligible even with a syntactically
    // valid host grant.
    const live = admitted({ memoryId: randomUUID(), expectedEpoch: 2 });
    await publisherFor(client, scope, live)(identityFor(scope));
    const liveBefore = await stateOf(client, scope, live.memoryId);
    const fakeTombstone = { revocationId: randomUUID(), sourceEpoch: 2 };
    const liveRequest = cleanupRequest(live);
    const liveCleaner = cleanerFor(client, scope, fakeTombstone).cleaner;
    await assert.rejects(
      liveCleaner.cleanupMemoryRecord(identityFor(scope), liveRequest),
      /permanent record tombstone/,
    );
    assert.deepEqual(await stateOf(client, scope, live.memoryId), liveBefore);

    // A tombstone without an existing record row also fails closed.
    const orphanId = randomUUID();
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "request_ref", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
        ${orphanId}::uuid, 2, 'user_deleted', 'request:orphan', clock_timestamp())
    `;
    const orphanTombstone = await client.memoryRevocation.findFirst({
      where: { ownerId: scope.ownerId, tenantId: scope.tenantId, memoryId: orphanId },
      select: { revocationId: true, sourceEpoch: true },
    });
    const orphanCleaner = cleanerFor(client, scope, orphanTombstone).cleaner;
    await assert.rejects(
      orphanCleaner.cleanupMemoryRecord(identityFor(scope), cleanupRequest({ memoryId: orphanId })),
      /existing revoked record/,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("concurrent cleanups converge and stale republishing stays fenced by tombstone and epoch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-cleanup-race" });
    const target = admitted();
    await publisherFor(client, scope, target)(identityFor(scope));
    const tombstone = await revoke(client, scope, target);
    await insertStaleDerivedRows(client, scope, target.memoryId, { sourceEpoch: 2 });
    const request = cleanupRequest(target);
    const first = cleanerFor(client, scope, tombstone).cleaner;
    const second = cleanerFor(client, scope, tombstone).cleaner;

    const settled = await Promise.allSettled([
      first.cleanupMemoryRecord(identityFor(scope), request),
      second.cleanupMemoryRecord(identityFor(scope), request),
    ]);
    const fulfilled = settled.filter((entry) => entry.status === "fulfilled");
    assert.equal(fulfilled.length, 2, `both cleanups converge (${settled.map((s) => s.status).join(",")})`);
    const results = fulfilled.map((entry) => entry.value);
    assert.equal(results.filter((result) => result.replay === false).length, 1);
    assert.equal(results.filter((result) => result.replay === true).length, 1);
    assert.equal(
      results.reduce((total, result) => total + result.deletedIndexEntries, 0),
      1,
    );
    assert.equal(
      results.reduce((total, result) => total + result.deletedRetentionEvidence, 0),
      1,
    );
    assert.deepEqual(await stateOf(client, scope, target.memoryId), {
      records: 1, evidence: 0, entries: 0, tombstones: 1, epoch: 2,
    });

    // Any later stale/new projection is still denied by the preserved tombstone
    // and epoch fence even after cleanup, and a repeat cleanup removes it.
    const republish = publisherFor(client, scope, { ...target, expectedEpoch: 2 });
    await assert.rejects(republish(), /revoked/);
    await insertStaleDerivedRows(client, scope, target.memoryId, { sourceEpoch: 2 });
    assert.deepEqual(await stateOf(client, scope, target.memoryId), {
      records: 1, evidence: 1, entries: 1, tombstones: 1, epoch: 2,
    });
    assert.deepEqual(await candidateIds(client, scope), [], "tombstone outranks stale derived rows");
    assert.deepEqual(
      (await searchStore(client).searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY)).hits,
      [],
    );
    const replayed = await first.cleanupMemoryRecord(identityFor(scope), request);
    assert.equal(replayed.deletedIndexEntries, 1);
    assert.equal(replayed.deletedRetentionEvidence, 1);
    assert.equal(replayed.replay, false);
    assert.equal(replayed.epoch, 2);
  } finally {
    await closePersistenceClient(client);
  }
});
