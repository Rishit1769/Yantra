// Focused tests for the *private* PostgreSQL whole-scope retention revocation
// writer (dream_build.md 12.7, 14.5).
//
// This writer is not a route and not a public capability. It appends one
// permanent scope-wide tombstone (`memory_id IS NULL`) for the exact verified
// owner/tenant scope and advances that scope's epoch atomically. It uses a
// dedicated `MemoryScopeRetentionAuthority`, so a per-record deletion grant can
// never authorize a whole-scope revocation.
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
  PostgresMemoryScopeRevoker,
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

test("scope revoker stays private, distinct and never bulk-deletes", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-revocation/, "the scope revoker is not a public export");

  const source = readFileSync(resolve("src/memory-revocation.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /console\./, "the revoker never logs");
  assert.doesNotMatch(source, /\bfetch\(/, "the revoker makes no external request");
  assert.doesNotMatch(source, /content_ref/, "the revoker never touches the locator column");
  assert.doesNotMatch(source, /memoryRecord\.delete/, "record metadata is never deleted");
  assert.doesNotMatch(source, /deleteMany\(\s*\{\s*\}\s*\)/, "deletes are scoped");
  assert.match(source, /memoryId: null/, "the scope tombstone is scope-wide");
  assert.match(source, /sourceEpoch: epoch \+ 1/, "the tombstone is recorded at the bumped epoch");
  assert.match(source, /SCOPE_EPOCH_REASON/, "the epoch bump carries a scope reason");
  assert.match(source, /FOR UPDATE/, "the scope epoch row is locked");
  assert.match(source, /clock_timestamp\(\)/, "timestamps use database time");
  assert.match(source, /TransactionIsolationLevel\.Serializable/, "writes are serializable");
  assert.match(source, /epoch: \{ increment: 1 \}/, "the scope epoch is advanced once");

  assert.throws(
    () => new PostgresMemoryScopeRevoker({ client: {}, authority: {} }),
    /not configured/,
  );
  // A record-only deletion authority (`authorizeRevocation`) cannot authorize a
  // whole-scope revocation: the scope writer requires its own port.
  assert.throws(
    () =>
      new PostgresMemoryScopeRevoker({
        client: {},
        authority: { async authorizeRevocation() { return null; } },
      }),
    /not configured/,
  );
});

async function setupScope(client, { epoch = 1, display = "fixture-scope-revocation" } = {}) {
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
  subjectId: "fixture-scope-revocation",
  ownerId,
  tenantId,
  scopes,
});

const admitted = (overrides = {}) => ({
  memoryId: randomUUID(),
  kind: "semantic",
  sensitivity: "private",
  contentRef: `protected://${randomUUID()}`,
  sourceRefs: ["session:scope-revocation"],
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

function publisherFor(client, scope, record) {
  const writer = new PostgresMemoryRecordWriter({
    client,
    retentionAuthority: { async authorizeRetention() { return retentionFor(scope, record); } },
    projectionAuthority: { async projectLexicalTerms() { return projectionFor(scope, record); } },
  });
  return () => writer.publishMemoryRecord(identityFor(scope), record);
}

const scopeRequest = (expectedEpoch, overrides = {}) => ({
  expectedEpoch,
  requestRef: `request:${randomUUID()}`,
  ...overrides,
});

function scopeRevokerFor(client, scope, grantOverrides = {}) {
  const authority = {
    calls: 0,
    async authorizeScopeRevocation(_identity, request) {
      this.calls += 1;
      if (grantOverrides === null) {
        return null;
      }
      return {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        sourceEpoch: request.expectedEpoch,
        reason: "retention_expired",
        requestRef: request.requestRef,
        ...grantOverrides,
      };
    },
  };
  return { revoker: new PostgresMemoryScopeRevoker({ client, authority }), authority };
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

async function scopeState(client, scope) {
  const rows = await client.$queryRaw`
    SELECT
      (SELECT count(*) FROM "memory_record"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS records,
      (SELECT count(*) FROM "memory_index_entry"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS entries,
      (SELECT count(*) FROM "memory_retention_evidence"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS evidence,
      (SELECT count(*) FROM "memory_revocation"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          AND "memory_id" IS NULL)::int AS "scopeTombstones",
      (SELECT count(*) FROM "memory_revocation"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          AND "memory_id" IS NOT NULL)::int AS "recordTombstones",
      (SELECT "epoch" FROM "memory_index_epoch"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS epoch,
      (SELECT max("source_epoch") FROM "memory_revocation"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          AND "memory_id" IS NULL)::int AS "tombstoneEpoch"
  `;
  return rows[0];
}

const candidateIds = async (client, scope) =>
  (await new PostgresMemoryCandidateQuery(client).selectCandidates(
    identityFor(scope, ["memory:read"]),
    SEARCH_QUERY,
  )).map((candidate) => candidate.memoryId);

const hydrationIds = async (client, scope) =>
  (await searchStore(client).searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY))
    .hits.map((hit) => hit.recordId);

test("scope revocation appends one tombstone, bumps epoch and fences retrieval", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-happy" });
    const first = admitted();
    const second = admitted();
    await publisherFor(client, scope, first)();
    await publisherFor(client, scope, second)();
    assert.deepEqual((await candidateIds(client, scope)).sort(), [first.memoryId, second.memoryId].sort());
    assert.equal((await hydrationIds(client, scope)).length, 2);

    const request = scopeRequest(1);
    const { revoker, authority } = scopeRevokerFor(client, scope);
    const revoked = await revoker.revokeMemoryScope(identityFor(scope), request);

    assert.deepEqual(Object.keys(revoked).sort(), ["epoch", "replay", "revokedAt", "revokedEpoch"]);
    assert.equal(revoked.revokedEpoch, 1);
    assert.equal(revoked.epoch, 2);
    assert.equal(revoked.replay, false);
    assert.ok(Number.isFinite(Date.parse(revoked.revokedAt)));
    assert.equal(authority.calls, 1);

    // Both records keep metadata and derived rows: physical cleanup is a
    // separate unit and this writer never bulk-deletes. The scope tombstone is
    // recorded at the new epoch and no record tombstone is created.
    assert.deepEqual(await scopeState(client, scope), {
      records: 2, entries: 2, evidence: 2, scopeTombstones: 1, recordTombstones: 0,
      epoch: 2, tombstoneEpoch: 2,
    });
    const metadata = await client.memoryRecord.findUnique({
      where: { memoryId: first.memoryId },
      select: { contentRef: true },
    });
    assert.equal(metadata.contentRef, first.contentRef, "record metadata and locator are preserved");

    // Immediate invalidation across the whole scope.
    assert.deepEqual(await candidateIds(client, scope), []);
    assert.deepEqual(await hydrationIds(client, scope), []);

    // Exact replay with the same request reference writes nothing.
    const replay = await revoker.revokeMemoryScope(identityFor(scope), request);
    assert.deepEqual(replay, { ...revoked, replay: true });
    assert.deepEqual(await scopeState(client, scope), {
      records: 2, entries: 2, evidence: 2, scopeTombstones: 1, recordTombstones: 0,
      epoch: 2, tombstoneEpoch: 2,
    });

    // A different revocation while the scope is already revoked is a conflict,
    // not a silent second epoch bump.
    await assert.rejects(
      revoker.revokeMemoryScope(identityFor(scope), scopeRequest(2)),
      /already revoked/,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("old-source re-projection and publication are denied at the bumped epoch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-reproject" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const request = scopeRequest(1);
    await scopeRevokerFor(client, scope).revoker.revokeMemoryScope(identityFor(scope), request);

    // A stale re-projection at the new epoch cannot resurface the scope: the
    // tombstone is recorded at that exact epoch.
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
    assert.deepEqual(await candidateIds(client, scope), [], "the new-epoch tombstone fences the projection");
    assert.deepEqual(await hydrationIds(client, scope), []);

    // Publication at the new epoch is denied by the scope tombstone too, so no
    // authorized reopening is implied by this unit.
    await assert.rejects(
      publisherFor(client, scope, { ...record, memoryId: randomUUID(), expectedEpoch: 2 })(),
      /revoked/,
    );
    assert.deepEqual(await candidateIds(client, scope), []);
  } finally {
    await closePersistenceClient(client);
  }
});

test("scope revocation is exact: authority, CAS and shape all fail closed", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-errors" });
    const foreign = await setupScope(client, { display: "fixture-scope-errors-foreign" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const request = scopeRequest(1);
    const denied = [
      ["null grant", null, /not authorized/],
      ["foreign owner", { ownerId: foreign.ownerId }, /unverifiable result/],
      ["foreign tenant", { tenantId: foreign.tenantId }, /unverifiable result/],
      ["stale epoch echo", { sourceEpoch: 0 }, /unverifiable result/],
      ["other request", { requestRef: "request:foreign" }, /unverifiable result/],
      ["missing reason", { reason: "" }, /unverifiable result/],
      ["oversized reason", { reason: "x".repeat(MAX_REVOCATION_REASON_BYTES + 1) }, /unverifiable result/],
      ["control reason", { reason: "retention\u0000expired" }, /unverifiable result/],
    ];
    for (const [label, overrides, expected] of denied) {
      const { revoker } = scopeRevokerFor(client, scope, overrides);
      await assert.rejects(revoker.revokeMemoryScope(identityFor(scope), request), expected, label);
      assert.deepEqual(
        await scopeState(client, scope),
        { records: 1, entries: 1, evidence: 1, scopeTombstones: 0, recordTombstones: 0, epoch: 1, tombstoneEpoch: null },
        `${label} must not write`,
      );
    }

    // Stale CAS assertion is refused before any tombstone is appended.
    const stale = scopeRequest(0);
    await assert.rejects(
      scopeRevokerFor(client, scope).revoker.revokeMemoryScope(identityFor(scope), stale),
      /epoch is stale/,
    );
    assert.equal((await scopeState(client, scope)).scopeTombstones, 0);

    // The caller cannot install scope, reason or a target.
    const clean = scopeRevokerFor(client, scope).revoker;
    for (const extra of [{ reason: "retention_expired" }, { ownerId: scope.ownerId }, { memoryId: randomUUID() }]) {
      await assert.rejects(
        clean.revokeMemoryScope(identityFor(scope), { ...request, ...extra }),
        /unsupported field/,
      );
    }
    await assert.rejects(
      clean.revokeMemoryScope(identityFor(scope, ["memory:read"]), request),
      /requires memory:write/,
    );
    await assert.rejects(
      clean.revokeMemoryScope(
        identityFor({ ownerId: scope.ownerId, tenantId: foreign.tenantId }),
        request,
      ),
      /not provisioned/,
    );

    // A failing scope authority is unavailable, not a silent revocation.
    const failing = new PostgresMemoryScopeRevoker({
      client,
      authority: {
        async authorizeScopeRevocation() {
          throw new ForbiddenError("sensitive-fixture", "host-only diagnostic");
        },
      },
    });
    await assert.rejects(failing.revokeMemoryScope(identityFor(scope), request), /unavailable/);
    assert.equal((await scopeState(client, scope)).scopeTombstones, 0);

    const exhausted = await setupScope(client, { epoch: 2_147_483_647 });
    const atLimit = scopeRequest(2_147_483_647);
    await assert.rejects(
      scopeRevokerFor(client, exhausted).revoker.revokeMemoryScope(identityFor(exhausted), atLimit),
      /epoch cannot advance/,
    );
    assert.equal((await scopeState(client, exhausted)).scopeTombstones, 0);
  } finally {
    await closePersistenceClient(client);
  }
});

test("scope revocation stays scope-bound, preserves record semantics and principals", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-bound" });
    const foreign = await setupScope(client, { display: "fixture-scope-bound-foreign" });

    const target = admitted();
    const kept = admitted();
    await publisherFor(client, scope, target)();
    await publisherFor(client, scope, kept)();
    const foreignRecord = admitted();
    await publisherFor(client, foreign, foreignRecord)();

    const request = scopeRequest(1);
    await scopeRevokerFor(client, scope).revoker.revokeMemoryScope(identityFor(scope), request);

    // Unrelated principal is untouched: epoch, candidates and hydration.
    assert.deepEqual(await scopeState(client, foreign), {
      records: 1, entries: 1, evidence: 1, scopeTombstones: 0, recordTombstones: 0,
      epoch: 1, tombstoneEpoch: null,
    });
    assert.deepEqual(await candidateIds(client, foreign), [foreignRecord.memoryId]);
    assert.deepEqual(await hydrationIds(client, foreign), [foreignRecord.memoryId]);

    // A record-scoped grant cannot advance the epoch past an active scope fence.
    const recordRequest = {
      memoryId: kept.memoryId,
      expectedEpoch: 2,
      requestRef: `request:${randomUUID()}`,
    };
    const recordRevoker = new PostgresMemoryRecordRevoker({
      client,
      authority: {
        async authorizeRevocation(_identity, target2) {
          return {
            memoryId: target2.memoryId,
            ownerId: scope.ownerId,
            tenantId: scope.tenantId,
            sourceEpoch: target2.expectedEpoch,
            reason: "user_deleted",
            requestRef: target2.requestRef,
          };
        },
      },
    });
    await assert.rejects(
      recordRevoker.revokeMemoryRecord(identityFor(scope), recordRequest),
      /scope is already revoked/,
    );
    const boundState = await scopeState(client, scope);
    assert.equal(boundState.scopeTombstones, 1, "scope revocation is preserved");
    assert.equal(boundState.recordTombstones, 0);
    assert.equal(boundState.epoch, 2);
    await assert.rejects(
      publisherFor(client, scope, { ...kept, memoryId: randomUUID(), expectedEpoch: 2 })(),
      /revoked/,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("concurrent identical scope revocations converge on one tombstone and one bump", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-concurrent" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const request = scopeRequest(1);
    const first = scopeRevokerFor(client, scope).revoker;
    const second = scopeRevokerFor(client, scope).revoker;
    const results = await Promise.all([
      first.revokeMemoryScope(identityFor(scope), request),
      second.revokeMemoryScope(identityFor(scope), request),
    ]);

    assert.equal(results.filter((result) => result.replay === false).length, 1);
    assert.equal(results.filter((result) => result.replay === true).length, 1);
    for (const result of results) {
      assert.equal(result.revokedEpoch, 1);
      assert.equal(result.epoch, 2);
    }
    assert.deepEqual(await scopeState(client, scope), {
      records: 1, entries: 1, evidence: 1, scopeTombstones: 1, recordTombstones: 0,
      epoch: 2, tombstoneEpoch: 2,
    });
  } finally {
    await closePersistenceClient(client);
  }
});

test("scope revocation rolls back atomically when the epoch bump fails", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-rollback" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const request = scopeRequest(1);
    const failing = failingEpochClient(client);
    const { revoker } = scopeRevokerFor(failing, scope);
    await assert.rejects(revoker.revokeMemoryScope(identityFor(scope), request), /unavailable/);

    assert.deepEqual(await scopeState(client, scope), {
      records: 1, entries: 1, evidence: 1, scopeTombstones: 0, recordTombstones: 0,
      epoch: 1, tombstoneEpoch: null,
    }, "the tombstone rolls back with the epoch bump");
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("a scope revocation racing an in-flight hydration drops the fetched content", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-scope-race" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const request = scopeRequest(1);
    const revoker = scopeRevokerFor(client, scope).revoker;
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
    await revoker.revokeMemoryScope(identityFor(scope), request);
    release();
    const hydrated = await hydrationPromise;
    assert.deepEqual(hydrated.hits, [], "content fetched under a revoked scope is never released");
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
