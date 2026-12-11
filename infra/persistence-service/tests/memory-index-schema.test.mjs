// Protected keyword-memory schema foundations (dream_build.md 14.2-14.5).
//
// These checks cover the *schema* only: no HTTP route, capability or Python
// storage changes are exercised here. They assert that the protected lexical
// index and its authoritative expiry/revocation/epoch evidence fail closed for
// legacy rows, that owner/tenant scope is enforced by the database, and that
// the index actually supports scoped bounded keyword access.
//
// The static assertions always run. The live assertions need a migrated
// PostgreSQL and are skipped unless YANTRA_FIXTURE_POSTGRES_URL is set (the
// repository's scripts/verify-postgres-fixture.sh supplies one).

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { resolve } from "node:path";
import test from "node:test";
import { closePersistenceClient, createPersistenceClient } from "../dist/src/index.js";

const fixtureUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const schema = readFileSync(resolve("prisma/schema.prisma"), "utf8").replace(/^\s*\/\/.*$/gm, "");

const modelBody = (name) => {
  const match = schema.match(new RegExp(`^model\\s+${name}\\s*\\{([\\s\\S]*?)^\\}`, "m"));
  return match?.[1] ?? "";
};

test("protected memory index models carry scope, epoch and no plaintext payload", () => {
  const expected = {
    MemoryIndexEpoch: ["ownerId", "tenantId", "epoch"],
    MemoryIndexEntry: ["memoryId", "ownerId", "tenantId", "sourceEpoch", "lexemes", "termCount", "sourceDigest"],
    MemoryRetentionEvidence: ["memoryId", "ownerId", "tenantId", "retention", "expiresAt", "sourceEpoch", "evidenceDigest"],
    MemoryRevocation: ["memoryId", "ownerId", "tenantId", "sourceEpoch", "reason", "revokedAt"],
  };
  for (const [model, fields] of Object.entries(expected)) {
    const body = modelBody(model);
    assert.notEqual(body, "", `${model} must exist in the schema`);
    for (const field of fields) {
      assert.match(body, new RegExp(`\\b${field}\\b`), `${model} must declare ${field}`);
    }
    assert.match(body, /@@map\("memory_[a-z_]+"\)/, `${model} must map to an explicit table`);
  }

  // The lexical index is a derived, separately protected table; the existing
  // MemoryRecord metadata must not grow a searchable plaintext corpus column.
  const memoryRecord = modelBody("MemoryRecord");
  assert.match(memoryRecord, /\bcontentRef\b/, "MemoryRecord still stores only a protected locator");
  for (const forbidden of ["content", "text", "body", "snippet", "plaintext"]) {
    assert.doesNotMatch(
      memoryRecord,
      new RegExp(`\\b${forbidden}\\b`),
      `MemoryRecord must not gain a plaintext ${forbidden} column`,
    );
  }

  // The lexical column must be backed by a GIN index so a later adapter can do
  // bounded, owner-scoped keyword containment without a sequential scan.
  const entry = modelBody("MemoryIndexEntry");
  assert.match(entry, /@@index\(\[lexemes\],\s*type:\s*Gin\)/, "lexemes needs a GIN index");
  assert.match(entry, /@@unique\(\[memoryId,\s*ownerId,\s*tenantId,\s*sourceEpoch\]\)/);
  assert.match(modelBody("MemoryIndexEpoch"), /@@unique\(\[ownerId,\s*tenantId\]\)/);
  assert.match(modelBody("MemoryRetentionEvidence"), /@@unique\(\[memoryId,\s*ownerId,\s*tenantId,\s*sourceEpoch\]\)/);
  assert.match(modelBody("MemoryRevocation"), /@@unique\(\[revocationId,\s*ownerId,\s*tenantId\]\)/);
});

test("protected memory index enforces owner scope, expiry, revocation and epoch authority", {
  skip: !fixtureUrl,
}, async () => {
  const client = createPersistenceClient({ connectionString: fixtureUrl });
  const ownerId = randomUUID();
  const tenantId = randomUUID();
  const foreign = { ownerId: randomUUID(), tenantId: randomUUID() };
  try {
    await client.owner.create({ data: { ownerId, tenantId, display: "fixture-memory" } });
    await client.owner.create({
      data: { ownerId: foreign.ownerId, tenantId: foreign.tenantId, display: "fixture-memory-foreign" },
    });

    // Append-only authority rows. Epoch 1 becomes served; the legacy record and
    // a stale-epoch record must stay unavailable.
    const epoch = 1;
    await client.$executeRaw`
      INSERT INTO "memory_index_epoch" ("epoch_id", "owner_id", "tenant_id", "epoch", "reason", "updated_at")
      VALUES (${randomUUID()}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${epoch}, 'fixture', clock_timestamp())
    `;

    const legacyMemory = randomUUID();
    const servedMemory = randomUUID();
    const staleMemory = randomUUID();
    const expiredMemory = randomUUID();
    const revokedMemory = randomUUID();
    const foreignMemory = randomUUID();
    const insertMemory = (memoryId, scopeOwner = ownerId, scopeTenant = tenantId) => client.$executeRaw`
      INSERT INTO "memory_record" ("memory_id", "owner_id", "tenant_id", "type", "source_refs",
        "sensitivity", "content_ref", "retention", "created_at", "updated_at")
      VALUES (${memoryId}::uuid, ${scopeOwner}::uuid, ${scopeTenant}::uuid, 'semantic', ARRAY['fixture'],
        'private', ${`protected://${memoryId}`}, 'fixture', clock_timestamp(), clock_timestamp())
    `;
    for (const memoryId of [legacyMemory, servedMemory, staleMemory, expiredMemory, revokedMemory]) {
      await insertMemory(memoryId);
    }
    await insertMemory(foreignMemory, foreign.ownerId, foreign.tenantId);

    const insertEvidence = (memoryId, sourceEpoch, expiresAt) => client.$executeRaw`
      INSERT INTO "memory_retention_evidence" ("evidence_id", "memory_id", "owner_id", "tenant_id",
        "retention", "expires_at", "source_epoch", "evidence_digest")
      VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
        'fixture', ${expiresAt}, ${sourceEpoch}, ${"a".repeat(64)})
    `;
    const insertEntry = (memoryId, sourceEpoch, lexemes) => client.$executeRaw`
      INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
        "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
      VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
        ${sourceEpoch}, ${lexemes}, ${lexemes.length}, ${"b".repeat(64)}, clock_timestamp() + interval '1 hour')
    `;
    const insertEntryRaw = ({
      memoryId = servedMemory,
      scopeOwner = ownerId,
      scopeTenant = tenantId,
      sourceEpoch = epoch,
      lexemes = ["alpha"],
      termCount = lexemes.length,
      digest = "b".repeat(64),
    } = {}) => client.$executeRaw`
      INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
        "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
      VALUES (${randomUUID()}::uuid, ${memoryId}::uuid, ${scopeOwner}::uuid, ${scopeTenant}::uuid,
        ${sourceEpoch}, ${lexemes}, ${termCount}, ${digest}, clock_timestamp() + interval '1 hour')
    `;

    // Entry expires_at is defensive only; the authoritative expiry is the
    // retention evidence joined on the exact epoch.
    await insertEvidence(servedMemory, epoch, null);
    await insertEvidence(staleMemory, epoch + 1, null);
    await insertEvidence(expiredMemory, epoch, new Date(Date.now() - 60_000));
    await insertEvidence(revokedMemory, epoch, null);
    await insertEntry(servedMemory, epoch, ["alpha", "beta"]);
    await insertEntry(staleMemory, epoch + 1, ["alpha", "beta"]);
    await insertEntry(expiredMemory, epoch, ["alpha", "beta"]);
    await insertEntry(revokedMemory, epoch, ["alpha", "beta"]);
    // Legacy record: index entry but no retention evidence at all.
    await insertEntry(legacyMemory, epoch, ["alpha", "beta"]);

    // Revocation active from the entry's epoch invalidates it.
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, ${revokedMemory}::uuid,
        ${epoch}, 'user_deleted', clock_timestamp())
    `;

    // The bounded, scoped keyword query a later adapter would issue.
    const search = (scopeOwner, scopeTenant, term, limit) => client.$queryRawUnsafe(
      `SELECT e."memory_id", e."term_count"
         FROM "memory_index_epoch" ep
         JOIN "memory_index_entry" e
           ON e."owner_id" = ep."owner_id" AND e."tenant_id" = ep."tenant_id"
          AND e."source_epoch" = ep."epoch"
         JOIN "memory_retention_evidence" r
           ON r."memory_id" = e."memory_id" AND r."owner_id" = e."owner_id"
          AND r."tenant_id" = e."tenant_id" AND r."source_epoch" = e."source_epoch"
        WHERE e."owner_id" = $1::uuid AND e."tenant_id" = $2::uuid
          AND e."lexemes" && ARRAY[$3]::text[]
          AND (r."expires_at" IS NULL OR r."expires_at" > clock_timestamp())
          AND NOT EXISTS (
            SELECT 1 FROM "memory_revocation" v
             WHERE v."owner_id" = e."owner_id" AND v."tenant_id" = e."tenant_id"
               AND (v."memory_id" IS NULL OR v."memory_id" = e."memory_id")
               AND v."source_epoch" >= e."source_epoch"
          )
        ORDER BY e."created_at" DESC
        LIMIT $4`,
      scopeOwner, scopeTenant, term, limit,
    );

    const hits = await search(ownerId, tenantId, "alpha", 10);
    assert.deepEqual(hits.map((hit) => hit.memory_id), [servedMemory]);
    assert.deepEqual(await search(foreign.ownerId, foreign.tenantId, "alpha", 10), []);
    assert.deepEqual(await search(ownerId, tenantId, "unknown-term", 10), []);

    // Full-text predicate over the stored vector with the pinned configuration.
    const ftsSearch = (scopeOwner, scopeTenant, term, limit) => client.$queryRawUnsafe(
      `SELECT e."memory_id"
         FROM "memory_index_epoch" ep
         JOIN "memory_index_entry" e
           ON e."owner_id" = ep."owner_id" AND e."tenant_id" = ep."tenant_id"
          AND e."source_epoch" = ep."epoch"
         JOIN "memory_retention_evidence" r
           ON r."memory_id" = e."memory_id" AND r."owner_id" = e."owner_id"
          AND r."tenant_id" = e."tenant_id" AND r."source_epoch" = e."source_epoch"
        WHERE e."owner_id" = $1::uuid AND e."tenant_id" = $2::uuid
          AND e."search_vector" @@ websearch_to_tsquery('pg_catalog.simple'::regconfig, $3)
          AND (r."expires_at" IS NULL OR r."expires_at" > clock_timestamp())
          AND NOT EXISTS (
            SELECT 1 FROM "memory_revocation" v
             WHERE v."owner_id" = e."owner_id" AND v."tenant_id" = e."tenant_id"
               AND (v."memory_id" IS NULL OR v."memory_id" = e."memory_id")
               AND v."source_epoch" >= e."source_epoch"
          )
        ORDER BY e."created_at" DESC
        LIMIT $4`,
      scopeOwner, scopeTenant, term, limit,
    );
    assert.deepEqual((await ftsSearch(ownerId, tenantId, "alpha", 10)).map((h) => h.memory_id), [servedMemory]);
    assert.deepEqual(await ftsSearch(foreign.ownerId, foreign.tenantId, "alpha", 10), []);
    assert.deepEqual(await ftsSearch(ownerId, tenantId, "absentterm", 10), []);

    // The full-text predicate must be index-backed when the planner is allowed
    // to use indexes; a sequential plan is not a usable PostgreSQL access path.
    const plan = await client.$transaction(async (tx) => {
      await tx.$executeRawUnsafe("SET LOCAL enable_seqscan = off");
      return tx.$queryRawUnsafe(
        `EXPLAIN (FORMAT JSON) SELECT "memory_id" FROM "memory_index_entry"
          WHERE "search_vector" @@ websearch_to_tsquery('pg_catalog.simple'::regconfig, $1)`,
        "alpha",
      );
    });
    assert.match(
      JSON.stringify(plan),
      /memory_index_entry_search_vector_idx/,
      "the full-text predicate must use the GIN search_vector index",
    );

    // Both the array containment and the full-text vector are GIN-indexed.
    const indexDefs = await client.$queryRaw`
      SELECT indexname, indexdef FROM pg_indexes
       WHERE schemaname = current_schema() AND tablename = 'memory_index_entry'
    `;
    assert.ok(
      indexDefs.some(
        ({ indexname, indexdef }) => indexname === "memory_index_entry_lexemes_idx" && /USING gin/i.test(indexdef),
      ),
      "memory_index_entry needs a GIN index on lexemes",
    );
    assert.ok(
      indexDefs.some(
        ({ indexname, indexdef }) =>
          indexname === "memory_index_entry_search_vector_idx" && /USING gin/i.test(indexdef),
      ),
      "memory_index_entry needs a GIN index on the stored search vector",
    );

    // Bounded derivations are rejected at insertion: claimed token count must
    // equal the array, and the array, bytes, lexemes, digest and epochs are
    // bounded.
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: 10, lexemes: ["alpha"], termCount: 2 }),
      /check constraint|violates check/i,
      "term_count must equal cardinality(lexemes)",
    );
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: 11, lexemes: Array.from({ length: 513 }, (_, i) => `t${i}`) }),
      /check constraint|violates check/i,
      "the lexeme count is bounded",
    );
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: 12, lexemes: ["x".repeat(9000)] }),
      /check constraint|violates check/i,
      "the lexeme byte budget is bounded",
    );
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: 13, lexemes: [""] }),
      /check constraint|violates check/i,
      "empty lexemes are rejected",
    );
    for (const terms of [null, [null]]) {
      await assert.rejects(
        client.$executeRaw`
          INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
            "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
          VALUES (${randomUUID()}::uuid, ${servedMemory}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
            15, ${terms}::text[], 1, ${"b".repeat(64)}, clock_timestamp() + interval '1 hour')
        `,
        /check constraint|violates check/i,
        "missing lexical arrays and null terms are rejected",
      );
    }
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: 14, digest: "not-a-digest" }),
      /check constraint|violates check/i,
      "the source digest must be lowercase hex SHA-256",
    );
    await assert.rejects(
      insertEntryRaw({ sourceEpoch: -1 }),
      /check constraint|violates check/i,
      "a negative source epoch is rejected",
    );
    await assert.rejects(
      insertEvidence(servedMemory, -1, null),
      /check constraint|violates check/i,
      "a negative retention-evidence epoch is rejected",
    );
    await assert.rejects(
      client.$executeRaw`
        UPDATE "memory_index_epoch" SET "epoch" = -1
         WHERE "owner_id" = ${ownerId}::uuid AND "tenant_id" = ${tenantId}::uuid
      `,
      /check constraint|violates check/i,
      "a negative authoritative epoch is rejected",
    );

    // Evidence cannot bind a foreign memory record even with a forged pointer:
    // the composite (memory_id, owner_id, tenant_id) foreign key refuses it.
    await assert.rejects(
      insertEntryRaw({ memoryId: foreignMemory }),
      /foreign key/i,
      "index evidence cannot bind another scope's memory record",
    );
    await assert.rejects(
      client.$executeRaw`
        INSERT INTO "memory_retention_evidence" ("evidence_id", "memory_id", "owner_id", "tenant_id",
          "retention", "expires_at", "source_epoch", "evidence_digest")
        VALUES (${randomUUID()}::uuid, ${foreignMemory}::uuid, ${ownerId}::uuid, ${tenantId}::uuid,
          'fixture', NULL, ${epoch}, ${"a".repeat(64)})
      `,
      /foreign key/i,
      "retention evidence cannot bind another scope's memory record",
    );

    // Scope and write-once constraints are enforced by the database.
    await assert.rejects(
      insertEntry(servedMemory, epoch, ["alpha"]),
      /duplicate key|unique constraint/i,
      "one index entry per memory and epoch",
    );
    await assert.rejects(
      insertEvidence(servedMemory, epoch, null),
      /duplicate key|unique constraint/i,
      "one retention evidence row per memory and epoch",
    );
    await assert.rejects(
      client.$executeRaw`
        INSERT INTO "memory_index_entry" ("entry_id", "memory_id", "owner_id", "tenant_id",
          "source_epoch", "lexemes", "term_count", "source_digest", "expires_at")
        VALUES (${randomUUID()}::uuid, ${randomUUID()}::uuid, ${foreign.ownerId}::uuid,
          ${foreign.tenantId}::uuid, ${epoch}, ARRAY['alpha'], 1, ${"b".repeat(64)}, clock_timestamp())
      `,
      /foreign key/i,
      "an index entry cannot point at a foreign owner scope",
    );

    // A scope-wide revocation (memory_id NULL) denies every entry at that epoch.
    await client.$executeRaw`
      INSERT INTO "memory_revocation" ("revocation_id", "owner_id", "tenant_id", "memory_id",
        "source_epoch", "reason", "revoked_at")
      VALUES (${randomUUID()}::uuid, ${ownerId}::uuid, ${tenantId}::uuid, NULL,
        ${epoch}, 'account_revoked', clock_timestamp())
    `;
    assert.deepEqual(await search(ownerId, tenantId, "alpha", 10), []);

    // Revocation evidence is independent of the payload: deleting the memory
    // record cascades the index entry and retention evidence away, but the
    // tombstone remains so a restored row stays denied.
    await client.$executeRaw`
      DELETE FROM "memory_record"
       WHERE "memory_id" = ${revokedMemory}::uuid
         AND "owner_id" = ${ownerId}::uuid AND "tenant_id" = ${tenantId}::uuid
    `;
    const countFor = async (table, column) => {
      const rows = await client.$queryRawUnsafe(
        `SELECT count(*)::int AS n FROM "${table}" WHERE "${column}" = $1::uuid
           AND "owner_id" = $2::uuid AND "tenant_id" = $3::uuid`,
        revokedMemory, ownerId, tenantId,
      );
      return rows[0].n;
    };
    assert.equal(await countFor("memory_index_entry", "memory_id"), 0);
    assert.equal(await countFor("memory_retention_evidence", "memory_id"), 0);
    assert.equal(await countFor("memory_revocation", "memory_id"), 1);

    // Restoring rows without authority evidence must not restore availability:
    // the served record's epoch row is the gate and the query requires it.
    await client.$executeRaw`
      DELETE FROM "memory_index_epoch" WHERE "owner_id" = ${ownerId}::uuid AND "tenant_id" = ${tenantId}::uuid
    `;
    assert.deepEqual(await search(ownerId, tenantId, "alpha", 10), []);
  } finally {
    await closePersistenceClient(client);
  }
});
