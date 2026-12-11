// Focused tests for the *private* PostgreSQL memory restore reconciliation
// seam (dream_build.md 12.7, 12.8, 14.5).
//
// The module is not a route, a capability or a release path. These checks drive
// it directly against a migrated PostgreSQL: a quarantined restored scope with
// old content is reconciled from an independently attested current ledger, and
// the restored records become unavailable without deleting any metadata.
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
  MAX_MANIFEST_TOMBSTONES,
  PostgresMemoryRestoreReconciler,
  memoryRestoreManifestDigest,
} from "../dist/src/memory-reconciliation.js";
import { PostgresMemoryRecordWriter } from "../dist/src/memory-writer.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const DIGEST = "a".repeat(64);
const SOURCE_DIGEST = "b".repeat(64);
const BACKUP_DIGEST = "c".repeat(64);
const FIXED_EXPIRY = "2099-01-01T00:00:00.000Z";
const NOW = "2026-01-01T00:00:00.000Z";
const GENERATED = "2025-12-31T23:00:00.000Z";
const EXPIRES = "2026-01-01T01:00:00.000Z";
const REVOKED = "2025-12-31T22:00:00.000Z";
const SEARCH_QUERY = {
  query: "revoketerm",
  maxResults: 5,
  tokenBudget: 64,
  searchStrategy: "keyword",
};
const IDENTITY = {
  restoreId: randomUUID(),
  backupDigest: BACKUP_DIGEST,
  sourceSchemaVersion: 7,
};

test("restore reconciliation stays private and never releases or deletes", () => {
  const index = readFileSync(resolve("src/index.ts"), "utf8");
  assert.doesNotMatch(index, /memory-reconciliation/, "the reconciler is not a public export");

  const source = readFileSync(resolve("src/memory-reconciliation.ts"), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^\s*\/\/.*$/gm, "");
  assert.doesNotMatch(source, /console\./, "the reconciler never logs");
  assert.doesNotMatch(source, /\bfetch\(/, "the reconciler makes no external request");
  assert.doesNotMatch(source, /content_ref/, "the reconciler never touches the locator column");
  assert.doesNotMatch(source, /memoryRecord\.delete/, "record metadata is never deleted");
  assert.doesNotMatch(source, /deleteMany|\.delete\(/, "the reconciler deletes no rows");
  assert.doesNotMatch(source, /keywordSearch|capabilit|release|quarantine/i);
  assert.match(source, /FOR UPDATE/, "the scope epoch row is locked");
  assert.match(source, /clock_timestamp\(\)/, "database time is used");
  assert.match(source, /TransactionIsolationLevel\.Serializable/, "writes are serializable");
  assert.match(source, /memoryId: null/, "scope tombstones are scope-wide");
  assert.match(source, /createHash\("sha256"\)/, "the manifest digest is canonical SHA-256");
  assert.match(source, /epoch: evidence\.currentEpoch/, "the epoch is applied exactly");

  assert.throws(
    () => new PostgresMemoryRestoreReconciler({ client: {}, authority: {}, clock: {} }),
    /not configured/,
  );
  assert.throws(
    () =>
      new PostgresMemoryRestoreReconciler({
        client: {},
        authority: { async authorizeRevocation() { return null; } },
        clock: { sample() { return new Date(NOW); } },
      }),
    /not configured/,
  );
  assert.throws(
    () =>
      new PostgresMemoryRestoreReconciler({
        client: {},
        authority: { async attest() { return null; } },
        clock: {},
      }),
    /not configured/,
  );
});

test("an over-bound manifest is refused before iteration or any database access", async () => {
  // A cheaply oversized array: if the bound were checked after iteration this
  // getter would fire and the assertion below would fail with the wrong error.
  const bomb = new Array(MAX_MANIFEST_TOMBSTONES + 1);
  Object.defineProperty(bomb, 0, {
    enumerable: true,
    configurable: true,
    get() {
      throw new Error("the over-bound manifest was iterated");
    },
  });
  const untouchedClient = {
    $transaction() {
      throw new Error("the database was used for an over-bound manifest");
    },
  };
  const scope = { ownerId: randomUUID(), tenantId: randomUUID() };

  await assert.rejects(
    reconcilerFor(untouchedClient).reconcileMemoryScope(
      IDENTITY,
      evidenceFor(scope, { recordTombstones: bomb }),
    ),
    /bounded reconciliation working set/,
  );
});

test("a tombstone revoked after the manifest was generated is refused", async () => {
  const scope = { ownerId: randomUUID(), tenantId: randomUUID() };
  const untouchedClient = {
    $transaction() {
      throw new Error("the database was used for invalid evidence");
    },
  };
  await assert.rejects(
    reconcilerFor(untouchedClient).reconcileMemoryScope(
      IDENTITY,
      evidenceFor(scope, {
        generatedAt: REVOKED,
        recordTombstones: [
          recordTombstone(
            { memoryId: randomUUID() },
            { revokedAt: "2025-12-31T23:00:00.000Z" },
          ),
        ],
      }),
    ),
    /revoked after the evidence was generated/,
  );
});

async function setupScope(client, { epoch = 1, display = "fixture-restore-memory" } = {}) {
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
  subjectId: "fixture-restore-reconciliation",
  ownerId,
  tenantId,
  scopes,
});

const admitted = (overrides = {}) => ({
  memoryId: randomUUID(),
  kind: "semantic",
  sensitivity: "private",
  contentRef: `protected://${randomUUID()}`,
  sourceRefs: ["session:restore-reconciliation"],
  confidence: null,
  expectedEpoch: 1,
  ...overrides,
});

function publisherFor(client, scope, record) {
  const writer = new PostgresMemoryRecordWriter({
    client,
    retentionAuthority: {
      async authorizeRetention() {
        return {
          memoryId: record.memoryId,
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          sourceEpoch: record.expectedEpoch,
          retention: "fixture",
          expiresAt: FIXED_EXPIRY,
          evidenceDigest: DIGEST,
        };
      },
    },
    projectionAuthority: {
      async projectLexicalTerms() {
        return {
          memoryId: record.memoryId,
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          sourceEpoch: record.expectedEpoch,
          contentRef: record.contentRef,
          lexemes: ["revoketerm", "otherterm"],
          sourceDigest: SOURCE_DIGEST,
        };
      },
    },
  });
  return () => writer.publishMemoryRecord(identityFor(scope), record);
}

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

async function scopeState(client, scope) {
  const rows = await client.$queryRaw`
    SELECT
      (SELECT count(*) FROM "memory_record"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS records,
      (SELECT count(*) FROM "memory_index_entry"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid)::int AS entries,
      (SELECT count(*) FROM "memory_revocation"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          AND "memory_id" IS NULL)::int AS "scopeTombstones",
      (SELECT count(*) FROM "memory_revocation"
        WHERE "owner_id" = ${scope.ownerId}::uuid AND "tenant_id" = ${scope.tenantId}::uuid
          AND "memory_id" IS NOT NULL)::int AS "recordTombstones",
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

const hydrationIds = async (client, scope) =>
  (await searchStore(client).searchMemory(identityFor(scope, ["memory:read"]), SEARCH_QUERY))
    .hits.map((hit) => hit.recordId);

function recordTombstone(record, overrides = {}) {
  return {
    memoryId: record.memoryId,
    sourceEpoch: 1,
    reason: "user_deleted",
    requestRef: `request:${randomUUID()}`,
    revokedAt: REVOKED,
    ...overrides,
  };
}

function scopeTombstone(overrides = {}) {
  return {
    sourceEpoch: 2,
    reason: "retention_expired",
    requestRef: `request:${randomUUID()}`,
    revokedAt: REVOKED,
    ...overrides,
  };
}

function evidenceFor(scope, { currentEpoch = 2, recordTombstones = [], scopeTombstones = [], ...overrides } = {}) {
  return {
    provenanceSha256: BACKUP_DIGEST,
    scope: { ownerId: scope.ownerId, tenantId: scope.tenantId },
    currentEpoch,
    generatedAt: GENERATED,
    expiresAt: EXPIRES,
    recordTombstones,
    scopeTombstones,
    ...overrides,
  };
}

function authorityFor({ deny = false, throws = false, overrides = {} } = {}) {
  return {
    calls: 0,
    async attest(input) {
      this.calls += 1;
      if (throws) {
        throw new ForbiddenError("sensitive-fixture", "host-only diagnostic");
      }
      if (deny) {
        return null;
      }
      return {
        manifestDigest: input.manifestDigest,
        restoreId: input.identity.restoreId,
        backupDigest: input.identity.backupDigest,
        ownerId: input.scope.ownerId,
        tenantId: input.scope.tenantId,
        ...overrides,
      };
    },
  };
}

function reconcilerFor(client, authority = authorityFor(), now = NOW) {
  return new PostgresMemoryRestoreReconciler({
    client,
    authority,
    clock: { sample: () => new Date(now) },
  });
}

async function reproject(client, scope, record, epoch = 2) {
  await client.$executeRaw`
    INSERT INTO "memory_index_entry"
      ("entry_id", "memory_id", "owner_id", "tenant_id", "source_epoch", "lexemes",
       "term_count", "source_digest", "expires_at")
    VALUES (${randomUUID()}::uuid, ${record.memoryId}::uuid, ${scope.ownerId}::uuid,
            ${scope.tenantId}::uuid, ${epoch}, ARRAY['revoketerm'], 1, ${SOURCE_DIGEST},
            clock_timestamp() + interval '7 days')
  `;
  await client.$executeRaw`
    INSERT INTO "memory_retention_evidence"
      ("evidence_id", "memory_id", "owner_id", "tenant_id", "retention",
       "expires_at", "source_epoch", "evidence_digest")
    VALUES (${randomUUID()}::uuid, ${record.memoryId}::uuid, ${scope.ownerId}::uuid,
            ${scope.tenantId}::uuid, 'fixture', clock_timestamp() + interval '7 days', ${epoch}, ${DIGEST})
  `;
}

test("a restored record tombstone is applied and old content cannot be served", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-record" });
    const revoked = admitted();
    const kept = admitted();
    await publisherFor(client, scope, revoked)();
    await publisherFor(client, scope, kept)();
    assert.deepEqual((await candidateIds(client, scope)).sort(), [revoked.memoryId, kept.memoryId].sort());

    const evidence = evidenceFor(scope, {
      currentEpoch: 2,
      recordTombstones: [recordTombstone(revoked)],
    });
    const authority = authorityFor();
    const report = await reconcilerFor(client, authority).reconcileMemoryScope(IDENTITY, evidence);

    assert.equal(authority.calls, 1);
    assert.equal(report.previousEpoch, 1);
    assert.equal(report.epoch, 2);
    assert.equal(report.insertedRecordTombstones, 1);
    assert.equal(report.insertedScopeTombstones, 0);
    assert.equal(report.changed, true);
    assert.equal(report.recordTombstones, 1);
    assert.equal(report.manifestDigest, memoryRestoreManifestDigest(IDENTITY, evidence));

    // Nothing is physically deleted: the restored content and metadata remain.
    const state = await scopeState(client, scope);
    assert.deepEqual(state, { records: 2, entries: 2, scopeTombstones: 0, recordTombstones: 1, epoch: 2 });
    const metadata = await client.memoryRecord.findUnique({
      where: { memoryId: revoked.memoryId },
      select: { contentRef: true },
    });
    assert.equal(metadata.contentRef, revoked.contentRef);

    // The old-epoch projection is unavailable (epoch advance), and after an
    // exact re-projection at the new epoch only the non-revoked record returns:
    // the permanent record tombstone still fences the revoked id.
    assert.deepEqual(await candidateIds(client, scope), []);
    await reproject(client, scope, revoked, 2);
    await reproject(client, scope, kept, 2);
    assert.deepEqual(await candidateIds(client, scope), [kept.memoryId]);
    assert.deepEqual(await hydrationIds(client, scope), [kept.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("restored scope evidence fences the whole scope at the current epoch", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-scope" });
    const first = admitted();
    const second = admitted();
    await publisherFor(client, scope, first)();
    await publisherFor(client, scope, second)();
    assert.equal((await candidateIds(client, scope)).length, 2);

    const evidence = evidenceFor(scope, {
      currentEpoch: 2,
      scopeTombstones: [scopeTombstone({ sourceEpoch: 2 })],
    });
    const report = await reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidence);
    assert.equal(report.insertedScopeTombstones, 1);
    assert.equal(report.epoch, 2);

    assert.deepEqual(await candidateIds(client, scope), []);
    assert.deepEqual(await hydrationIds(client, scope), []);

    // A stale re-projection at the tombstoned epoch is still denied.
    await reproject(client, scope, first, 2);
    await reproject(client, scope, second, 2);
    assert.deepEqual(await candidateIds(client, scope), []);

    // Publication at the reconciled epoch is denied by the same scope fence.
    await assert.rejects(
      publisherFor(client, scope, admitted({ expectedEpoch: 2 }))(),
      /revoked/,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("an identical manifest replay is deterministic and writes nothing", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-replay" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    const evidence = evidenceFor(scope, {
      currentEpoch: 3,
      recordTombstones: [recordTombstone(record, { sourceEpoch: 2 })],
    });
    const first = await reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidence);
    assert.equal(first.changed, true);
    const afterFirst = await scopeState(client, scope);

    const second = await reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidence);
    assert.equal(second.changed, false);
    assert.equal(second.insertedRecordTombstones, 0);
    assert.equal(second.insertedScopeTombstones, 0);
    assert.equal(second.previousEpoch, 3);
    assert.equal(second.epoch, 3);
    assert.deepEqual(await scopeState(client, scope), afterFirst);
  } finally {
    await closePersistenceClient(client);
  }
});

test("unsupported, stale or foreign evidence is refused without writes", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-refuse" });
    const foreign = await setupScope(client, { display: "fixture-restore-refuse-foreign" });
    const record = admitted();
    await publisherFor(client, scope, record)();
    const baseline = await scopeState(client, scope);
    const request = recordTombstone(record);
    const scopeRow = scopeTombstone();

    const cases = [
      ["no attestation", authorityFor({ deny: true }), evidenceFor(scope, { recordTombstones: [request] }), /not authorized/],
      ["digest mismatch", authorityFor({ overrides: { manifestDigest: "d".repeat(64) } }), evidenceFor(scope, { recordTombstones: [request] }), /unverifiable result/],
      ["restore mismatch", authorityFor({ overrides: { restoreId: randomUUID() } }), evidenceFor(scope, { recordTombstones: [request] }), /unverifiable result/],
      ["backup mismatch", authorityFor({ overrides: { backupDigest: "e".repeat(64) } }), evidenceFor(scope, { recordTombstones: [request] }), /unverifiable result/],
      ["owner mismatch", authorityFor({ overrides: { ownerId: foreign.ownerId } }), evidenceFor(scope, { recordTombstones: [request] }), /unverifiable result/],
      ["tenant mismatch", authorityFor({ overrides: { tenantId: foreign.tenantId } }), evidenceFor(scope, { recordTombstones: [request] }), /unverifiable result/],
      ["authority throws", authorityFor({ throws: true }), evidenceFor(scope, { recordTombstones: [request] }), /unavailable/],
      ["expired evidence", authorityFor(), evidenceFor(scope, { recordTombstones: [request] }), /expired/],
      ["future evidence", authorityFor(), evidenceFor(scope, { recordTombstones: [request], generatedAt: "2026-01-01T00:30:00.000Z" }), /generated after/],
      ["foreign provenance", authorityFor(), evidenceFor(scope, { recordTombstones: [request], provenanceSha256: "f".repeat(64) }), /provenance does not match/],
      ["record newer than epoch", authorityFor(), evidenceFor(scope, { currentEpoch: 1, recordTombstones: [recordTombstone(record, { sourceEpoch: 2 })] }), /newer than the evidence epoch/],
      ["scope newer than epoch", authorityFor(), evidenceFor(scope, { currentEpoch: 1, scopeTombstones: [scopeRow] }), /newer than the evidence epoch/],
      ["duplicate record", authorityFor(), evidenceFor(scope, { recordTombstones: [request, { ...request }] }), /duplicate record/],
      ["duplicate scope ref", authorityFor(), evidenceFor(scope, { currentEpoch: 3, scopeTombstones: [scopeRow, { ...scopeRow, sourceEpoch: 3 }] }), /duplicate scope/],
      ["duplicate scope epoch", authorityFor(), evidenceFor(scope, { scopeTombstones: [scopeRow, { ...scopeRow, requestRef: `request:${randomUUID()}` }] }), /two scope tombstones/],
      ["empty reason", authorityFor(), evidenceFor(scope, { recordTombstones: [{ ...request, reason: "" }] }), /bounded policy reason/],
      ["bad request ref", authorityFor(), evidenceFor(scope, { recordTombstones: [{ ...request, requestRef: "not a ref" }] }), /bounded opaque reference/],
      ["non-canonical time", authorityFor(), evidenceFor(scope, { recordTombstones: [{ ...request, revokedAt: "2025-12-31T22:00:00Z" }] }), /canonical UTC instant/],
      ["unknown evidence field", authorityFor(), evidenceFor(scope, { recordTombstones: [request], safeToServe: true }), /unsupported field/],
    ];

    for (const [label, authority, evidence, expected] of cases) {
      const now = label === "expired evidence" ? EXPIRES : NOW;
      await assert.rejects(
        reconcilerFor(client, authority, now).reconcileMemoryScope(IDENTITY, evidence),
        expected,
        label,
      );
      assert.deepEqual(await scopeState(client, scope), baseline, `${label} must not write`);
    }

    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope({ ...IDENTITY, backupDigest: "x".repeat(64) }, evidenceFor(scope, { recordTombstones: [request] })),
      /SHA-256 hex digest|provenance does not match/,
    );
    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope({ ...IDENTITY, extra: true }, evidenceFor(scope, { recordTombstones: [request] })),
      /unsupported field/,
    );
  } finally {
    await closePersistenceClient(client);
  }
});

test("epoch regression is refused and preserves the restored quarantine", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { epoch: 2, display: "fixture-restore-regress" });
    const record = admitted({ expectedEpoch: 2 });
    await publisherFor(client, scope, record)();
    const baseline = await scopeState(client, scope);

    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidenceFor(scope, { currentEpoch: 1 })),
      /epoch regresses/,
    );
    assert.deepEqual(await scopeState(client, scope), baseline);
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("an incomplete or conflicting restored ledger refuses the whole bundle", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-incomplete" });
    const record = admitted();
    await publisherFor(client, scope, record)();
    await client.$executeRaw`
      INSERT INTO "memory_revocation"
        ("revocation_id", "owner_id", "tenant_id", "memory_id", "source_epoch", "reason", "request_ref", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
              ${record.memoryId}::uuid, 1, 'restored_reason', 'request:restored-record', ${new Date(REVOKED)}::timestamptz)
    `;
    const baseline = await scopeState(client, scope);

    // Evidence omits the restored record tombstone.
    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidenceFor(scope)),
      /incomplete for the restored scope/,
    );
    assert.deepEqual(await scopeState(client, scope), baseline);

    // Evidence contradicts the restored tombstone.
    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope(
        IDENTITY,
        evidenceFor(scope, {
          recordTombstones: [recordTombstone(record, { requestRef: "request:different" })],
        }),
      ),
      /conflicts with a restored record tombstone/,
    );
    assert.deepEqual(await scopeState(client, scope), baseline);

    await client.$executeRaw`
      INSERT INTO "memory_revocation"
        ("revocation_id", "owner_id", "tenant_id", "memory_id", "source_epoch", "reason", "request_ref", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
              NULL, 1, 'restored_scope', 'request:restored-scope', ${new Date(REVOKED)}::timestamptz)
    `;
    const withScope = await scopeState(client, scope);
    const stored = await client.memoryRevocation.findFirst({
      where: { ownerId: scope.ownerId, tenantId: scope.tenantId, memoryId: record.memoryId },
      select: { sourceEpoch: true, reason: true, requestRef: true, revokedAt: true },
    });
    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope(
        IDENTITY,
        evidenceFor(scope, {
          recordTombstones: [{
            memoryId: record.memoryId,
            sourceEpoch: stored.sourceEpoch,
            reason: stored.reason,
            requestRef: stored.requestRef,
            revokedAt: stored.revokedAt.toISOString(),
          }],
        }),
      ),
      /incomplete for the restored scope/,
    );
    assert.deepEqual(await scopeState(client, scope), withScope);
  } finally {
    await closePersistenceClient(client);
  }
});

test("a failure after tombstone inserts rolls the whole reconciliation back", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-rollback" });
    const record = admitted();
    await publisherFor(client, scope, record)();
    const baseline = await scopeState(client, scope);

    const evidence = evidenceFor(scope, {
      currentEpoch: 2,
      recordTombstones: [recordTombstone(record)],
    });
    const failing = failingEpochClient(client);
    await assert.rejects(
      reconcilerFor(failing).reconcileMemoryScope(IDENTITY, evidence),
      /unavailable/,
    );
    assert.deepEqual(await scopeState(client, scope), baseline);
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("evidence that goes stale during the awaited attestation writes nothing", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-stale" });
    const record = admitted();
    await publisherFor(client, scope, record)();
    const baseline = await scopeState(client, scope);

    // First sample is current; the second sample (after the awaited verdict) is
    // exactly the expiry instant, so the evidence has aged out mid-decision.
    const instants = [new Date(NOW), new Date(EXPIRES)];
    const authority = authorityFor();
    const reconciler = new PostgresMemoryRestoreReconciler({
      client,
      authority,
      clock: { sample: () => instants.shift() ?? new Date(EXPIRES) },
    });

    await assert.rejects(
      reconciler.reconcileMemoryScope(
        IDENTITY,
        evidenceFor(scope, { currentEpoch: 2, recordTombstones: [recordTombstone(record)] }),
      ),
      /expired/,
    );
    assert.equal(authority.calls, 1, "the verdict was requested exactly once");
    assert.deepEqual(await scopeState(client, scope), baseline);
    assert.deepEqual(await candidateIds(client, scope), [record.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

test("a restored ledger larger than the manifest working set refuses without partial application", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-oversized" });
    const record = admitted();
    await publisherFor(client, scope, record)();

    // One past the bound: a complete superset cannot fit the working set.
    await client.$executeRaw`
      INSERT INTO "memory_revocation"
        ("revocation_id", "owner_id", "tenant_id", "memory_id", "source_epoch",
         "reason", "request_ref", "revoked_at")
      SELECT gen_random_uuid(), ${scope.ownerId}::uuid, ${scope.tenantId}::uuid,
             gen_random_uuid(), 1, 'restored_bulk', 'request:bulk-' || g,
             ${new Date(REVOKED)}::timestamptz
        FROM generate_series(1, ${MAX_MANIFEST_TOMBSTONES + 1}) AS g
    `;
    const baseline = await scopeState(client, scope);

    await assert.rejects(
      reconcilerFor(client).reconcileMemoryScope(IDENTITY, evidenceFor(scope)),
      /bounded reconciliation working set/,
    );
    assert.deepEqual(await scopeState(client, scope), baseline);
  } finally {
    await closePersistenceClient(client);
  }
});

test("reconciling one tenant leaves unrelated scopes untouched", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  try {
    const scope = await setupScope(client, { display: "fixture-restore-bound" });
    const foreign = await setupScope(client, { display: "fixture-restore-bound-foreign" });
    const target = admitted();
    const other = admitted();
    await publisherFor(client, scope, target)();
    await publisherFor(client, foreign, other)();

    await reconcilerFor(client).reconcileMemoryScope(
      IDENTITY,
      evidenceFor(scope, { currentEpoch: 2, recordTombstones: [recordTombstone(target)] }),
    );

    assert.deepEqual(await scopeState(client, foreign), {
      records: 1, entries: 1, scopeTombstones: 0, recordTombstones: 0, epoch: 1,
    });
    assert.deepEqual(await candidateIds(client, foreign), [other.memoryId]);
    assert.deepEqual(await hydrationIds(client, foreign), [other.memoryId]);
  } finally {
    await closePersistenceClient(client);
  }
});

/** Wrap the client so the epoch application fails inside the transaction. */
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
