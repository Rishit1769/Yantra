-- Additive host-owned evidence table for one tool execution.
--
-- A trusted outcome recorder, never the outcome HTTP route, writes this row.
-- The unique (execution_id, owner_id, tenant_id) tuple makes the evidence
-- write-once and prevents re-pointing a settlement at different evidence.
-- Only a CONFIRMED row can authorize a `succeeded` settlement. No existing
-- table, enum or column is altered.

-- CreateTable
CREATE TABLE "execution_evidence" (
    "evidence_id" UUID NOT NULL,
    "execution_id" UUID NOT NULL,
    "invocation_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "evidence_ref" TEXT NOT NULL,
    "evidence_digest" TEXT NOT NULL,
    "state" "ReceiptState" NOT NULL,
    "recorder_ref" TEXT NOT NULL,
    "recorded_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "execution_evidence_pkey" PRIMARY KEY ("evidence_id")
);

-- CreateIndex
CREATE INDEX "execution_evidence_owner_id_tenant_id_state_idx" ON "execution_evidence"("owner_id", "tenant_id", "state");

-- CreateIndex
CREATE UNIQUE INDEX "execution_evidence_execution_id_owner_id_tenant_id_key" ON "execution_evidence"("execution_id", "owner_id", "tenant_id");

-- AddForeignKey
ALTER TABLE "execution_evidence" ADD CONSTRAINT "execution_evidence_execution_id_owner_id_tenant_id_fkey" FOREIGN KEY ("execution_id", "owner_id", "tenant_id") REFERENCES "tool_execution"("execution_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;
