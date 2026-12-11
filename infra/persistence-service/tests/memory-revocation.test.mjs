// Focused tests for the *private* PostgreSQL protected-memory revocation
// writer (dream_build.md 12.7, 14.3-14.5).
//
// The writer is not a route and not a public capability. These checks drive it
// directly against a migrated PostgreSQL together with the private publication
// writer, candidate query and hydration adapter: a host deletion authority
// authorizes one exact record, and the writer appends a permanent tombstone,
// removes that record's derived rows and advances the scope epoch atomically.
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
import { PostgresMemorySearchStore } from "../dist/src/memory-hydration.js";
import {
  MAX_REVOCATION_REASON_BYTES,
  PostgresMemoryRecordRevoker,
} from "../dist/src/memory-revocation.js";
import { PostgresMemoryRecordWriter } from "../dist/src/memory-writer.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const DIGEST = "a".repeat(64);
const SOURCE_DIGEST = "b".repeat(64);
const FIXED_EXPIRY = "2099-01-01T00:00:00.000Z";
const SEARCH_QUERY = {
  query: "revoketerm",
  maxResults: 5,
  tokenBudget: 64,
  searchStrategy: "keyword",
};

test("revocation writer stays private and never deletes records", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-revocation/, "the revoker is not a public export");

  const source = readFileSync(resolve("src/memory-revocation.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /console\./, "the revoker never logs");
  assert.doesNotMatch(source, /\bfetch\(/, "the revoker makes no external request");
  assert.doesNotMatch(source, /content_ref/, "the revoker never touches the locator column");
  assert.doesNotMatch(source, /memoryRecord\.delete/, "record metadata is never deleted");
  assert.doesNotMatch(source, /memoryIndexEntry\.deleteMany\(\s*\{\s*\}\s*\)/, "deletes are scoped");
  assert.match(source, /FOR UPDATE/, "the scope epoch row is locked");
  assert.match(source, /clock_timestamp\(\)/, "timestamps use database time");
  assert.match(source, /TransactionIsolationLevel\.Serializable/, "writes are serializable");
  assert.match(source, /epoch: \{ increment: 1 \}/, "the scope epoch is advanced once");

  assert.throws(
    () => new PostgresMemoryRecordRevoker({ client: {}, authority: {} }),
    /not configured/,
  );
});

async function setupScope(client, { epoch = 1, display = "fixture-revocation" } = {}) {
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
  subjectId: "fixture-memory-revocation",
  ownerId,
  tenantId,
  scopes,
});

const admitted = (overrides = {}) => ({
  memoryId: randomUUID(),
  kind: "semantic",
  sensitivity: "private",
  contentRef: `protected://${randomUUID()}`,
  sourceRefs: ["session:revocation"],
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
  lexemes: ["revoketerm", "otherterm"],
  sourceDigest: SOURCE_DIGEST,
  ...overrides,
});

function publisherFor(client, scope, record, retentionOverrides = {}, projectionOverrides = {}) {
  const writer = new PostgresMemoryRecordWriter({
    client,
    retentionAuthority: { async authorizeRetention() { return retentionFor(scope, record, retentionOverrides); } },
    projectionAuthority: { async projectLexicalTerms() { return projectionFor(scope, record, projectionOverrides); } },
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
    calls: 0,
    async authorizeRevocation(_identity, target) {
      this.calls += 1;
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
  return { revoker: new PostgresMemoryRecordRevoker({ client, authority }), authority };
}

function searchStore(client, { onResolve } = {}) {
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
        if (onResolve !== undefined) {
          await onResolve(request);
        }
        return { ...request, content: `snippet for ${request.memoryId}` };
      },
    },
  });
}

async function stateOf(client, scope, memoryId) {
  const rows = await client.$queryRaw`
    SELECT (SELECT count(*) FROM "memory_record"
             WHERE "memory_id" = ${memoryId}::uuid AND "owner_id" = ${scope.ownerId}::uuid
               AND "tenant_id" = ${scope.tenantId}::uuid)::int AS records,
           (SELECT count(*) FROM "memory_retention_evidence"
             WHERE "memory_id" = ${memoryId}::uuid)::int AS evidence,
           (SELECT count(*) FROM "memory_index_entry"
             WHERE "memory_id" = ${memoryId}::uuid)::int AS entries,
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

test("revocation tombstones the record, removes derived rows and bumps the epoch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-happy" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);

    const request = revocationRequest(record);
    const { revoker, authority } = revokerFor(client, scope, request);
    const revoked = await revoker.revokeMemoryRecord(identityFor(scope), request);

    assert.deepEqual(Object.keys(revoked).sort(), ["epoch", "memoryId", "replay", "revokedAt", "revokedEpoch"]);
    assert.equal(revoked.memoryId, record.memoryId);
    assert.equal(revoked.revokedEpoch, 1);
    assert.equal(revoked.epoch, 2);
    assert.equal(revoked.replay, false);
    assert.ok(Number.isFinite(Date.parse(revoked.revokedAt)));
    assert.equal(authority.calls, 1);

    const tombstone = await client.memoryRevocation.findFirst({
      where: { ownerId: scope.ownerId, tenantId: scope.tenantId, memoryId: record.memoryId },
      select: { sourceEpoch: true, reason: true, requestRef: true },
    });
    assert.deepEqual(tombstone, { sourceEpoch: 1, reason: "user_deleted", requestRef: request.requestRef });

    const state = await stateOf(client, scope, record.memoryId);
    assert.deepEqual(state, { records: 1, evidence: 0, entries: 0, tombstones: 1, epoch: 2 });
    const metadata = await client.memoryRecord.findUnique({
      where: { memoryId: record.memoryId },
      select: { contentRef: true, type: true },
    });
    assert.equal(metadata.contentRef, record.contentRef, "record metadata and locator are preserved");
    assert.equal(metadata.type, "semantic");

    // Immediate invalidation: neither candidate selection nor hydration sees it.
    assert.deepEqual(await candidateIds(client, scope), []);
    const hydration = searchStore(client);
    assert.deepEqual((await hydration.searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY)).hits, []);

    // Exact replay writes nothing and reports the committed evidence.
    const replay = await revoker.revokeMemoryRecord(identityFor(scope), request);
    assert.deepEqual(replay, { ...revoked, replay: true });
    assert.deepEqual(await stateOf(client, scope, record.memoryId), state);
  } finally {
    await closePersistenceClient(client);
  }
});

test("a revoked record id is never resurrected after the epoch advances", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-resurrect" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));

    const request = revocationRequest(record);
    await revokerFor(client, scope, request).revoker.revokeMemoryRecord(identityFor(scope), request);

    // Publication at the new epoch is denied by the permanent record tombstone.
    const republish = publisherFor(client, scope, { ...record, expectedEpoch: 2 });
    await assert.rejects(republish(), /revoked/);

    // A hypothetical re-projection at the new epoch still cannot resurface the
    // record: the record-scoped tombstone matches regardless of its epoch.
    await client.$executeRaw`
      INSERT INTO "memory_index_entry"
        ("entry_id", "memory_id", "owner_id", "tenant_id", "source_epoch", "lexemes",
         "term_count", "source_digest", "expires_at")
      VALUES (${randomUUID()}::uuid, ${record.memoryId}::uuid, ${scope.ownerId}::uuid,
              ${scope.tenantId}::uuid, 2, ARRAY['revoketerm'], 1, ${SOURCE_DIGEST},
              clock_timestamp() + interval '7 days')
    `;
    await client.$executeRaw`
      INSERT INTO "memory_retention_evidence"
        ("evidence_id", "memory_id", "owner_id", "tenant_id", "retention",
         "expires_at", "source_epoch", "evidence_digest")
      VALUES (${randomUUID()}::uuid, ${record.memoryId}::uuid, ${scope.ownerId}::uuid,
              ${scope.tenantId}::uuid, 'fixture', clock_timestamp() + interval '7 days', 2, ${DIGEST})
    `;
    assert.deepEqual(await candidateIds(client, scope), [], "the tombstone outranks the old epoch");
    const hydration = searchStore(client);
    assert.deepEqual((await hydration.searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY)).hits, []);
  } finally {
    await closePersistenceClient(client);
  }
});

test("revocation is exact: cross-scope grants, stale epochs and bad shapes fail closed", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-scope" });
    const foreign = await setupScope(client, { display: "fixture-revocation-foreign" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));

    const request = revocationRequest(record);
    const denied = [
      ["null grant", null, /not authorized/],
      ["foreign owner", { ownerId: foreign.ownerId }, /unverifiable result/],
      ["foreign tenant", { tenantId: foreign.tenantId }, /unverifiable result/],
      ["other target", { memoryId: randomUUID() }, /unverifiable result/],
      ["stale epoch echo", { sourceEpoch: 9 }, /unverifiable result/],
      ["other request", { requestRef: "request:foreign" }, /unverifiable result/],
      ["missing reason", { reason: "" }, /unverifiable result/],
      ["oversized reason", { reason: "x".repeat(MAX_REVOCATION_REASON_BYTES + 1) }, /unverifiable result/],
      ["control reason", { reason: "user\u0000deleted" }, /unverifiable result/],
    ];
    for (const [label, overrides, expected] of denied) {
      const { revoker } = revokerFor(client, scope, request, overrides);
      await assert.rejects(revoker.revokeMemoryRecord(identityFor(scope), request), expected, label);
      assert.deepEqual(
        await stateOf(client, scope, record.memoryId),
        { records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 1 },
        `${label} must not write`,
      );
    }

    // A stale CAS assertion is refused before any tombstone is appended.
    const stale = { ...request, expectedEpoch: 0 };
    await assert.rejects(
      revokerFor(client, scope, stale).revoker.revokeMemoryRecord(identityFor(scope), stale),
      /epoch is stale/,
    );
    assert.equal((await stateOf(client, scope, record.memoryId)).tombstones, 0);

    // The caller cannot install scope, reason or tombstone identity.
    const clean = revokerFor(client, scope, request).revoker;
    for (const extra of [{ reason: "user_deleted" }, { ownerId: scope.ownerId }, { sourceEpoch: 1 }]) {
      await assert.rejects(
        clean.revokeMemoryRecord(identityFor(scope), { ...request, ...extra }),
        /unsupported field/,
      );
    }
    await assert.rejects(
      clean.revokeMemoryRecord(identityFor(scope, ["memory:read"]), request),
      /requires memory:write/,
    );
    await assert.rejects(
      clean.revokeMemoryRecord(identityFor({ ownerId: scope.ownerId, tenantId: foreign.tenantId }), request),
      /not provisioned/,
    );

    // A failing deletion authority is unavailable, not a silent deletion.
    const failing = new PostgresMemoryRecordRevoker({
      client,
      authority: {
        async authorizeRevocation() {
          throw new ForbiddenError("sensitive-fixture", "host-only diagnostic");
        },
      },
    });
    await assert.rejects(failing.revokeMemoryRecord(identityFor(scope), request), /unavailable/);
    assert.equal((await stateOf(client, scope, record.memoryId)).tombstones, 0);

    const exhausted = await setupScope(client, { epoch: 2_147_483_647 });
    const atLimit = { ...request, expectedEpoch: 2_147_483_647 };
    await assert.rejects(
      revokerFor(client, exhausted, atLimit).revoker.revokeMemoryRecord(identityFor(exhausted), atLimit),
      /epoch cannot advance/,
    );
    assert.equal((await stateOf(client, exhausted, record.memoryId)).tombstones, 0);
  } finally {
    await closePersistenceClient(client);
  }
});

test("revocation stays scope-bound and leaves unrelated principals available", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-bound" });
    const foreign = await setupScope(client, { display: "fixture-revocation-bound-foreign" });

    const target = admitted();
    const kept = admitted({ memoryId: randomUUID() });
    await publisherFor(client, scope, target)(identityFor(scope));
    await publisherFor(client, scope, kept)(identityFor(scope));
    const foreignRecord = admitted();
    await publisherFor(client, foreign, foreignRecord)(identityFor(foreign));

    const request = revocationRequest(target);
    await revokerFor(client, scope, request).revoker.revokeMemoryRecord(identityFor(scope), request);

    // Unrelated record metadata and derived rows in the same scope are intact;
    // only epoch availability changed (documented re-projection unit).
    assert.deepEqual(
      await stateOf(client, scope, kept.memoryId),
      { records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 2 },
    );
    assert.deepEqual(await candidateIds(client, scope), [], "older-epoch rows are unavailable until reprojected");

    // The other principal keeps its epoch, its candidates and its hydration.
    assert.deepEqual(await stateOf(client, foreign, foreignRecord.memoryId), {
      records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 1,
    });
    assert.deepEqual(await candidateIds(client, foreign), [foreignRecord.memoryId]);
    const foreignHits = await searchStore(client).searchMemory(
      identityFor(foreign, ["memory:read"]),
      SEARCH_QUERY,
    );
    assert.deepEqual(foreignHits.hits.map((hit) => hit.recordId), [foreignRecord.memoryId]);

    assert.equal((await stateOf(client, scope, target.memoryId)).tombstones, 1);
    assert.equal((await stateOf(client, foreign, target.memoryId)).tombstones, 0, "tombstones never cross scopes");
  } finally {
    await closePersistenceClient(client);
  }
});

test("revocation rolls back atomically when the epoch bump fails", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-rollback" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));

    const request = revocationRequest(record);
    const failing = failingEpochClient(client);
    const { revoker } = revokerFor(failing, scope, request);
    await assert.rejects(revoker.revokeMemoryRecord(identityFor(scope), request), /unavailable/);

    assert.deepEqual(
      await stateOf(client, scope, record.memoryId),
      { records: 1, evidence: 1, entries: 1, tombstones: 0, epoch: 1 },
      "tombstone and deletes roll back with the epoch bump",
    );
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("concurrent identical revocations converge on one tombstone and one epoch bump", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-concurrent" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));

    const request = revocationRequest(record);
    const first = revokerFor(client, scope, request).revoker;
    const second = revokerFor(client, scope, request).revoker;
    const results = await Promise.all([
      first.revokeMemoryRecord(identityFor(scope), request),
      second.revokeMemoryRecord(identityFor(scope), request),
    ]);

    assert.equal(results.filter((result) => result.replay === false).length, 1);
    assert.equal(results.filter((result) => result.replay === true).length, 1);
    for (const result of results) {
      assert.equal(result.revokedEpoch, 1);
      assert.equal(result.epoch, 2);
    }
    assert.deepEqual(
      await stateOf(client, scope, record.memoryId),
      { records: 1, evidence: 0, entries: 0, tombstones: 1, epoch: 2 },
      "exactly one tombstone and one epoch bump",
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("racing revocation invalidates an in-flight hydration and a concurrent publication", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-revocation-race" });
    const record = admitted();
    await publisherFor(client, scope, record)(identityFor(scope));

    // Hydration fetch starts first; revocation commits while the host resolver
    // is awaiting. The post-fetch re-check must drop the resolved content.
    const request = revocationRequest(record);
    const revoker = revokerFor(client, scope, request).revoker;
    let release;
    const revokedDuringResolve = new Promise((resolveRevocation) => { release = resolveRevocation; });
    let resolveStarted;
    const started = new Promise((resolveStart) => { resolveStarted = resolveStart; });
    const hydration = searchStore(client, {
      onResolve: async () => {
        resolveStarted();
        await revokedDuringResolve;
      },
    });
    const hydrationPromise = hydration.searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY);
    await started;
    await revoker.revokeMemoryRecord(identityFor(scope), request);
    release();
    const hydrated = await hydrationPromise;
    assert.deepEqual(hydrated.hits, [], "content fetched under a revoked grant is never released");

    // A publication racing the revocation settles without resurrecting data.
    const racing = admitted({ expectedEpoch: 2 });
    const raceRequest = revocationRequest(racing);
    const raceRevoker = revokerFor(client, scope, raceRequest);
    const settle = await Promise.allSettled([
      publisherFor(client, scope, racing)(identityFor(scope)),
      raceRevoker.revoker.revokeMemoryRecord(identityFor(scope), {
        ...raceRequest,
        expectedEpoch: 2,
      }),
    ]);
    const finalState = await stateOf(client, scope, racing.memoryId);
    assert.equal(finalState.entries, 0, `no derived row survives either order (${settle.map((s) => s.status).join(",")})`);
    assert.equal(finalState.tombstones, 1, "the revocation is permanent in either order");
    assert.deepEqual(await candidateIds(client, scope), []);
  } finally {
    await closePersistenceClient(client);
  }
});

/** Wrap the client so the epoch bump fails inside the transaction. */
function failingEpochClient(client) {
  return new Proxy(client, {
    get(target, property) {
      if (property === "$transaction") {
        return (operation, options) =>
          target.$transaction(
            (tx) =>
              operation(
                new Proxy(tx, {
                  get(txTarget, txProperty) {
                    if (txProperty === "memoryIndexEpoch") {
                      return {
                        update: async () => {
                          throw new Error("injected epoch update failure");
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
