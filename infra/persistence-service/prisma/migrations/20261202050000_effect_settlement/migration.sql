-- Additive durable evidence and settlement tables for effect transaction C.
--
-- `effect_evidence` is written once by the host-owned recorder after the
-- external boundary; `effect_settlement` records the committed receipt, event
-- sequence and batch cursor; `effect_observation` records the minimal
-- normalized observation the trusted recorder saw. Transaction C writes the
-- settlement and observation together, so a rollback leaves neither and an
-- exact replay duplicates neither. The unique (effect_id, attempt_number)
-- tuples make evidence, settlement and observation write-once. No existing
-- table, column or enum is altered; the frozen `20261202000000_init` migration
-- is untouched.

-- CreateEnum
CREATE TYPE "EffectEvidenceKind" AS ENUM ('PROVIDER_ACKNOWLEDGED', 'PROVIDER_CONFIRMED', 'PROVIDER_REJECTED', 'PRE_DISPATCH_FAILED', 'DISPATCH_UNCERTAIN');

-- CreateTable
CREATE TABLE "effect_evidence" (
    "evidence_id" UUID NOT NULL,
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "attempt_number" INTEGER NOT NULL,
    "invocation_id" UUID NOT NULL,
    "kind" "EffectEvidenceKind" NOT NULL,
    "evidence_ref" TEXT NOT NULL,
    "evidence_digest" TEXT NOT NULL,
    "provider_reference" TEXT,
    "observed_at" TIMESTAMPTZ(6) NOT NULL,
    "recorder_ref" TEXT NOT NULL,
    "recorded_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "effect_evidence_pkey" PRIMARY KEY ("evidence_id")
);

-- CreateTable
CREATE TABLE "effect_settlement" (
    "settlement_id" UUID NOT NULL,
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "attempt_number" INTEGER NOT NULL,
    "invocation_id" UUID NOT NULL,
    "claim_digest" TEXT NOT NULL,
    "outcome" "ReceiptState" NOT NULL,
    "evidence_id" UUID NOT NULL,
    "receipt_digest" TEXT NOT NULL,
    "request_digest" TEXT NOT NULL,
    "event_sequence" INTEGER NOT NULL,
    "cursor" INTEGER NOT NULL DEFAULT 0,
    "settled_at" TIMESTAMPTZ(6) NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "effect_settlement_pkey" PRIMARY KEY ("settlement_id")
);

-- CreateIndex
CREATE INDEX "effect_evidence_owner_id_tenant_id_kind_idx" ON "effect_evidence"("owner_id", "tenant_id", "kind");

-- CreateIndex
CREATE UNIQUE INDEX "effect_evidence_effect_id_attempt_number_key" ON "effect_evidence"("effect_id", "attempt_number");

-- CreateIndex
CREATE UNIQUE INDEX "effect_evidence_evidence_id_owner_id_tenant_id_key" ON "effect_evidence"("evidence_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "effect_settlement_owner_id_created_at_idx" ON "effect_settlement"("owner_id", "created_at");

-- CreateIndex
CREATE UNIQUE INDEX "effect_settlement_effect_id_attempt_number_key" ON "effect_settlement"("effect_id", "attempt_number");

-- AddForeignKey
ALTER TABLE "effect_evidence" ADD CONSTRAINT "effect_evidence_effect_id_owner_id_tenant_id_fkey" FOREIGN KEY ("effect_id", "owner_id", "tenant_id") REFERENCES "effect"("effect_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "effect_settlement" ADD CONSTRAINT "effect_settlement_effect_id_owner_id_tenant_id_fkey" FOREIGN KEY ("effect_id", "owner_id", "tenant_id") REFERENCES "effect"("effect_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "effect_settlement" ADD CONSTRAINT "effect_settlement_evidence_id_owner_id_tenant_id_fkey" FOREIGN KEY ("evidence_id", "owner_id", "tenant_id") REFERENCES "effect_evidence"("evidence_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- CreateTable
CREATE TABLE "effect_observation" (
    "observation_id" UUID NOT NULL,
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "attempt_number" INTEGER NOT NULL,
    "kind" "EffectEvidenceKind" NOT NULL,
    "evidence_digest" TEXT NOT NULL,
    "observed_at" TIMESTAMPTZ(6) NOT NULL,
    "provider_reference" TEXT,
    "trusted_executor" BOOLEAN NOT NULL,
    "uncertainty_reason" TEXT,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "effect_observation_pkey" PRIMARY KEY ("observation_id")
);

-- CreateIndex
CREATE INDEX "effect_observation_owner_id_tenant_id_kind_idx" ON "effect_observation"("owner_id", "tenant_id", "kind");

-- CreateIndex
CREATE UNIQUE INDEX "effect_observation_effect_id_attempt_number_key" ON "effect_observation"("effect_id", "attempt_number");

-- AddForeignKey
ALTER TABLE "effect_observation" ADD CONSTRAINT "effect_observation_effect_id_owner_id_tenant_id_fkey" FOREIGN KEY ("effect_id", "owner_id", "tenant_id") REFERENCES "effect"("effect_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;
