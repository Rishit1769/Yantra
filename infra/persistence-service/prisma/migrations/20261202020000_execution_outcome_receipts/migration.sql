-- Additive settlement receipt for one dispatched tool execution.
--
-- No existing table or enum is altered. The receipt is the durable exact-replay
-- evidence and the barrier that allows exactly one settlement per execution.

-- CreateTable
CREATE TABLE "execution_receipt" (
    "receipt_id" UUID NOT NULL,
    "execution_id" UUID NOT NULL,
    "invocation_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "version" INTEGER NOT NULL,
    "status" "ToolExecutionStatus" NOT NULL,
    "evidence_ref" TEXT,
    "idempotency_key" TEXT NOT NULL,
    "request_digest" TEXT NOT NULL,
    "result_json" JSONB NOT NULL,
    "committed_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "execution_receipt_pkey" PRIMARY KEY ("receipt_id")
);

-- CreateIndex
CREATE INDEX "execution_receipt_execution_id_committed_at_idx" ON "execution_receipt"("execution_id", "committed_at");

-- CreateIndex
CREATE UNIQUE INDEX "execution_receipt_execution_id_owner_id_tenant_id_key" ON "execution_receipt"("execution_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE UNIQUE INDEX "execution_receipt_owner_id_tenant_id_idempotency_key_key" ON "execution_receipt"("owner_id", "tenant_id", "idempotency_key");

-- AddForeignKey
ALTER TABLE "execution_receipt" ADD CONSTRAINT "execution_receipt_execution_id_owner_id_tenant_id_fkey" FOREIGN KEY ("execution_id", "owner_id", "tenant_id") REFERENCES "tool_execution"("execution_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;
