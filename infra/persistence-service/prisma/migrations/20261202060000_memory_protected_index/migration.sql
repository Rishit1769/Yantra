-- Additive schema foundations for protected keyword memory (dream_build.md
-- 14.2-14.5). No HTTP route, capability or Python storage change is part of
-- this migration.
--
-- `memory_index_epoch` is the authoritative per-scope retrieval epoch: a
-- correction, deletion or revocation bumps it, and an absent row makes every
-- index entry unavailable. `memory_index_entry` holds bounded normalized
-- lexemes derived from protected content (never a full payload, snippet or
-- embedding) plus a defensive expiry, a stored full-text vector and a GIN
-- array/vector index. `memory_retention_evidence` is the authoritative expiry
-- for one memory record at one epoch, and `memory_revocation` is the
-- append-only tombstone ledger (a NULL memory_id revokes the whole scope).
--
-- Scope binding: `memory_index_entry` and `memory_retention_evidence` carry a
-- composite foreign key on (memory_id, owner_id, tenant_id) to `memory_record`,
-- so evidence cannot bind another owner's or tenant's record even if a caller
-- supplies a forged pointer. `memory_revocation` deliberately has no such
-- foreign key: it must outlive the deleted payload (there is still an
-- owner/tenant foreign key, and the scope columns fence denial).
--
-- Availability stays fail-closed: legacy `memory_record` rows and rows restored
-- without matching epoch/retention evidence remain unavailable. The frozen
-- `20261202000000_init` migration is untouched and every statement in the
-- Prisma-managed section is the output of `prisma migrate diff` from the
-- previous schema.
--
-- Bounded derivations (enforced by CHECK constraints in the custom section):
--   term_count         0..512 and exactly cardinality(lexemes)
--   lexeme bytes       total <= 8192, no empty lexeme
--   digests            lowercase hex SHA-256 (64 characters)
--   epochs             source_epoch/epoch >= 0
--   reason             non-empty and <= 128 bytes

-- CreateTable
CREATE TABLE "memory_index_epoch" (
    "epoch_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "epoch" INTEGER NOT NULL DEFAULT 0,
    "reason" TEXT NOT NULL,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "memory_index_epoch_pkey" PRIMARY KEY ("epoch_id")
);

-- CreateTable
CREATE TABLE "memory_index_entry" (
    "entry_id" UUID NOT NULL,
    "memory_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "source_epoch" INTEGER NOT NULL,
    "lexemes" TEXT[] DEFAULT ARRAY[]::TEXT[],
    "term_count" INTEGER NOT NULL,
    "source_digest" TEXT NOT NULL,
    "expires_at" TIMESTAMPTZ(6) NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "memory_index_entry_pkey" PRIMARY KEY ("entry_id")
);

-- CreateTable
CREATE TABLE "memory_retention_evidence" (
    "evidence_id" UUID NOT NULL,
    "memory_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "retention" TEXT NOT NULL,
    "expires_at" TIMESTAMPTZ(6),
    "source_epoch" INTEGER NOT NULL,
    "evidence_digest" TEXT NOT NULL,
    "recorded_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "memory_retention_evidence_pkey" PRIMARY KEY ("evidence_id")
);

-- CreateTable
CREATE TABLE "memory_revocation" (
    "revocation_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "memory_id" UUID,
    "source_epoch" INTEGER NOT NULL,
    "reason" TEXT NOT NULL,
    "request_ref" TEXT,
    "revoked_at" TIMESTAMPTZ(6) NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "memory_revocation_pkey" PRIMARY KEY ("revocation_id")
);

-- CreateIndex
CREATE UNIQUE INDEX "memory_index_epoch_owner_id_tenant_id_key" ON "memory_index_epoch"("owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "memory_index_entry_owner_id_tenant_id_source_epoch_idx" ON "memory_index_entry"("owner_id", "tenant_id", "source_epoch");

-- CreateIndex
CREATE INDEX "memory_index_entry_lexemes_idx" ON "memory_index_entry" USING GIN ("lexemes");

-- CreateIndex
CREATE INDEX "memory_index_entry_owner_id_tenant_id_expires_at_idx" ON "memory_index_entry"("owner_id", "tenant_id", "expires_at");

-- CreateIndex
CREATE UNIQUE INDEX "memory_index_entry_memory_id_owner_id_tenant_id_source_epoc_key" ON "memory_index_entry"("memory_id", "owner_id", "tenant_id", "source_epoch");

-- CreateIndex
CREATE INDEX "memory_retention_evidence_owner_id_tenant_id_expires_at_idx" ON "memory_retention_evidence"("owner_id", "tenant_id", "expires_at");

-- CreateIndex
CREATE UNIQUE INDEX "memory_retention_evidence_memory_id_owner_id_tenant_id_sour_key" ON "memory_retention_evidence"("memory_id", "owner_id", "tenant_id", "source_epoch");

-- CreateIndex
CREATE INDEX "memory_revocation_owner_id_tenant_id_memory_id_idx" ON "memory_revocation"("owner_id", "tenant_id", "memory_id");

-- CreateIndex
CREATE INDEX "memory_revocation_owner_id_tenant_id_revoked_at_idx" ON "memory_revocation"("owner_id", "tenant_id", "revoked_at");

-- CreateIndex
CREATE UNIQUE INDEX "memory_revocation_revocation_id_owner_id_tenant_id_key" ON "memory_revocation"("revocation_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE UNIQUE INDEX "memory_record_memory_id_owner_id_tenant_id_key" ON "memory_record"("memory_id", "owner_id", "tenant_id");

-- AddForeignKey
ALTER TABLE "memory_index_epoch" ADD CONSTRAINT "memory_index_epoch_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_index_entry" ADD CONSTRAINT "memory_index_entry_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_index_entry" ADD CONSTRAINT "memory_index_entry_memory_id_owner_id_tenant_id_fkey" FOREIGN KEY ("memory_id", "owner_id", "tenant_id") REFERENCES "memory_record"("memory_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_retention_evidence" ADD CONSTRAINT "memory_retention_evidence_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_retention_evidence" ADD CONSTRAINT "memory_retention_evidence_memory_id_owner_id_tenant_id_fkey" FOREIGN KEY ("memory_id", "owner_id", "tenant_id") REFERENCES "memory_record"("memory_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_revocation" ADD CONSTRAINT "memory_revocation_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- yantra:custom-begin
-- Custom DDL that Prisma cannot express declaratively. `prisma migrate diff`
-- from the datamodel will not reproduce these statements; the migration
-- invariant check excludes this marked block from the reproducibility
-- comparison and asserts each statement below instead. Prisma introspection
-- (and a `migrate dev` drift check) sees the generated column, the GIN
-- vector index and the CHECK constraints as extra database objects.

-- PostgreSQL full-text access path (dream_build.md 14.3). The text search
-- configuration is pinned to `pg_catalog.simple` so retrieval never depends on
-- a locale or `default_text_search_config`; changing it is a schema change and
-- must bump `memory_index_epoch`. `array_to_string` is only STABLE in
-- PostgreSQL (an array's element output function is not guaranteed immutable),
-- so it cannot appear directly in a generated column; this small SQL helper
-- declares the deterministic text[]-to-vector conversion IMMUTABLE so the
-- stored vector can be generated automatically for every insert and restore.
-- Future adapter query shape:
--   SELECT e.memory_id
--     FROM memory_index_entry e
--     JOIN memory_index_epoch ep ON ep.owner_id = e.owner_id
--                               AND ep.tenant_id = e.tenant_id AND ep.epoch = e.source_epoch
--     JOIN memory_retention_evidence r ON r.memory_id = e.memory_id
--                               AND r.owner_id = e.owner_id AND r.tenant_id = e.tenant_id
--                               AND r.source_epoch = e.source_epoch
--    WHERE e.owner_id = $1 AND e.tenant_id = $2
--      AND e.search_vector @@ websearch_to_tsquery('pg_catalog.simple'::regconfig, $3)
--      AND (r.expires_at IS NULL OR r.expires_at > clock_timestamp())
--      AND NOT EXISTS (SELECT 1 FROM memory_revocation v
--                       WHERE v.owner_id = e.owner_id AND v.tenant_id = e.tenant_id
--                         AND (v.memory_id IS NULL OR v.memory_id = e.memory_id)
--                         AND v.source_epoch >= e.source_epoch)
--    ORDER BY e.created_at DESC
--    LIMIT $4;
CREATE FUNCTION "yantra_memory_lexemes_tsv"("terms" text[]) RETURNS tsvector
  LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
  AS $$ SELECT to_tsvector('pg_catalog.simple'::regconfig, array_to_string($1, ' ')) $$;

ALTER TABLE "memory_index_entry" ADD COLUMN "search_vector" tsvector
  GENERATED ALWAYS AS ("yantra_memory_lexemes_tsv"("lexemes")) STORED;

CREATE INDEX "memory_index_entry_search_vector_idx"
  ON "memory_index_entry" USING GIN ("search_vector");

-- Bounded derivations: reject a corpus whose claimed token count disagrees with
-- its array, an oversized or empty-lexeme corpus, a malformed digest and a
-- negative epoch at insertion.
ALTER TABLE "memory_index_epoch"
  ADD CONSTRAINT "memory_index_epoch_epoch_nonnegative" CHECK ("epoch" >= 0);

ALTER TABLE "memory_index_entry"
  ADD CONSTRAINT "memory_index_entry_source_epoch_nonnegative" CHECK ("source_epoch" >= 0);

ALTER TABLE "memory_index_entry"
  ADD CONSTRAINT "memory_index_entry_lexeme_bounds" CHECK (
    "term_count" >= 0
    AND "term_count" <= 512
    AND cardinality("lexemes") = "term_count"
    AND "lexemes" IS NOT NULL
    AND array_position("lexemes", NULL) IS NULL
    AND octet_length(coalesce(array_to_string("lexemes", ''), '')) <= 8192
    AND NOT ('' = ANY ("lexemes"))
  );

ALTER TABLE "memory_index_entry"
  ADD CONSTRAINT "memory_index_entry_source_digest_format" CHECK ("source_digest" ~ '^[0-9a-f]{64}$');

ALTER TABLE "memory_retention_evidence"
  ADD CONSTRAINT "memory_retention_evidence_source_epoch_nonnegative" CHECK ("source_epoch" >= 0);

ALTER TABLE "memory_retention_evidence"
  ADD CONSTRAINT "memory_retention_evidence_digest_format" CHECK ("evidence_digest" ~ '^[0-9a-f]{64}$');

ALTER TABLE "memory_revocation"
  ADD CONSTRAINT "memory_revocation_source_epoch_nonnegative" CHECK ("source_epoch" >= 0);

ALTER TABLE "memory_revocation"
  ADD CONSTRAINT "memory_revocation_reason_bounds" CHECK (octet_length("reason") BETWEEN 1 AND 128);

ALTER TABLE "memory_index_epoch"
  ADD CONSTRAINT "memory_index_epoch_reason_bounds" CHECK (octet_length("reason") BETWEEN 1 AND 128);
-- yantra:custom-end
