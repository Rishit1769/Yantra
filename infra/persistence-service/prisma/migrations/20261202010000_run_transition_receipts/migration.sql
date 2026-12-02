-- CreateTable
CREATE TABLE "transition_receipt" (
    "receipt_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "idempotency_key" TEXT NOT NULL,
    "request_digest" TEXT NOT NULL,
    "result_json" JSONB NOT NULL,
    "committed_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "transition_receipt_pkey" PRIMARY KEY ("receipt_id")
);

-- CreateIndex
CREATE INDEX "transition_receipt_run_id_committed_at_idx" ON "transition_receipt"("run_id", "committed_at");

-- CreateIndex
CREATE UNIQUE INDEX "transition_receipt_owner_id_tenant_id_idempotency_key_key" ON "transition_receipt"("owner_id", "tenant_id", "idempotency_key");

-- AddForeignKey
ALTER TABLE "transition_receipt" ADD CONSTRAINT "transition_receipt_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "transition_receipt" ADD CONSTRAINT "transition_receipt_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;
