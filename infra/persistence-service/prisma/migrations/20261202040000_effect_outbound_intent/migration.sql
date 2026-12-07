-- CreateTable
CREATE TABLE "effect_outbound_intent" (
    "outbound_intent_id" UUID NOT NULL,
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "attempt_number" INTEGER NOT NULL,
    "invocation_id" UUID NOT NULL,
    "claim_digest" TEXT NOT NULL,
    "target" TEXT NOT NULL,
    "operation" TEXT NOT NULL,
    "idempotency_ref" TEXT,
    "intent_digest" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "effect_outbound_intent_pkey" PRIMARY KEY ("outbound_intent_id")
);

-- CreateIndex
CREATE INDEX "effect_outbound_intent_owner_id_created_at_idx" ON "effect_outbound_intent"("owner_id", "created_at");

-- CreateIndex
CREATE UNIQUE INDEX "effect_outbound_intent_effect_id_attempt_number_key" ON "effect_outbound_intent"("effect_id", "attempt_number");

-- CreateIndex
CREATE UNIQUE INDEX "effect_outbound_intent_owner_id_invocation_id_key" ON "effect_outbound_intent"("owner_id", "invocation_id");

-- AddForeignKey
ALTER TABLE "effect_outbound_intent" ADD CONSTRAINT "effect_outbound_intent_effect_id_owner_id_tenant_id_fkey" FOREIGN KEY ("effect_id", "owner_id", "tenant_id") REFERENCES "effect"("effect_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;
