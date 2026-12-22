-- Distributed task coordination persistence (dream_build.md 26.2, 26.5):
-- PostgreSQL-authoritative tasks, fenced leases and external effects. Every
-- table carries owner_id/tenant_id for the authenticated workload scope, and
-- the custom block below enforces strictly monotonic fencing tokens per task
-- and at most one ACTIVE lease per task. No route, Python runtime change or
-- capability advertisement is part of this migration alone.
--
-- The frozen earlier migrations are untouched; every statement in the
-- Prisma-managed section is the output of `prisma migrate diff` from the
-- previous schema.

-- CreateTable
CREATE TABLE "coordination_task" (
    "task_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "definition" JSONB NOT NULL,
    "fence" INTEGER NOT NULL DEFAULT 0,
    "status" TEXT NOT NULL,
    "result_digest" TEXT,
    "created_at" DOUBLE PRECISION NOT NULL,
    "updated_at" DOUBLE PRECISION NOT NULL,

    CONSTRAINT "coordination_task_pkey" PRIMARY KEY ("task_id")
);

-- CreateTable
CREATE TABLE "coordination_lease" (
    "lease_id" UUID NOT NULL,
    "task_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "worker_id" UUID NOT NULL,
    "fence" INTEGER NOT NULL,
    "state" TEXT NOT NULL,
    "claimed_at" DOUBLE PRECISION NOT NULL,
    "expires_at" DOUBLE PRECISION NOT NULL,
    "created_at" DOUBLE PRECISION NOT NULL,

    CONSTRAINT "coordination_lease_pkey" PRIMARY KEY ("lease_id")
);

-- CreateTable
CREATE TABLE "coordination_effect" (
    "effect_id" UUID NOT NULL,
    "task_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "lease_id" UUID NOT NULL,
    "fence" INTEGER NOT NULL,
    "state" TEXT NOT NULL,
    "authorized_at" DOUBLE PRECISION NOT NULL,
    "resolved_at" DOUBLE PRECISION,
    "created_at" DOUBLE PRECISION NOT NULL,

    CONSTRAINT "coordination_effect_pkey" PRIMARY KEY ("task_id","effect_id")
);

-- CreateIndex
CREATE INDEX "coordination_task_owner_id_tenant_id_idx" ON "coordination_task"("owner_id", "tenant_id");

-- CreateIndex
CREATE UNIQUE INDEX "coordination_task_task_id_owner_id_tenant_id_key" ON "coordination_task"("task_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "coordination_lease_task_id_state_idx" ON "coordination_lease"("task_id", "state");

-- CreateIndex
CREATE INDEX "coordination_lease_task_id_expires_at_idx" ON "coordination_lease"("task_id", "expires_at");

-- CreateIndex
CREATE UNIQUE INDEX "coordination_lease_task_id_fence_key" ON "coordination_lease"("task_id", "fence");

-- CreateIndex
CREATE UNIQUE INDEX "coordination_lease_lease_id_task_id_owner_id_tenant_id_key" ON "coordination_lease"("lease_id", "task_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "coordination_effect_task_id_state_idx" ON "coordination_effect"("task_id", "state");

-- CreateIndex
CREATE INDEX "coordination_effect_owner_id_tenant_id_state_idx" ON "coordination_effect"("owner_id", "tenant_id", "state");

-- AddForeignKey
ALTER TABLE "coordination_task" ADD CONSTRAINT "coordination_task_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "coordination_lease" ADD CONSTRAINT "coordination_lease_task_id_owner_id_tenant_id_fkey" FOREIGN KEY ("task_id", "owner_id", "tenant_id") REFERENCES "coordination_task"("task_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "coordination_effect" ADD CONSTRAINT "coordination_effect_task_id_owner_id_tenant_id_fkey" FOREIGN KEY ("task_id", "owner_id", "tenant_id") REFERENCES "coordination_task"("task_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- yantra:custom-begin
-- Constraints Prisma cannot express declaratively: bounded state/fence CHECKs,
-- a single live claim per task, and monotonic fencing-token triggers.
-- `coordination_effect` also has a CREATE TABLE column list in the migration;
-- `resolved_at` exists because that block above is part of the generated DDL.

-- Valid states and nonnegative/positive fences.
ALTER TABLE "coordination_task"
  ADD CONSTRAINT "coordination_task_fence_nonnegative" CHECK ("fence" >= 0);

ALTER TABLE "coordination_task"
  ADD CONSTRAINT "coordination_task_status_valid" CHECK ("status" IN ('pending', 'leased', 'reconciliation_required', 'completed', 'cancelled'));

ALTER TABLE "coordination_lease"
  ADD CONSTRAINT "coordination_lease_fence_positive" CHECK ("fence" >= 1);

ALTER TABLE "coordination_lease"
  ADD CONSTRAINT "coordination_lease_state_valid" CHECK ("state" IN ('active', 'expired', 'released', 'cancelled'));

ALTER TABLE "coordination_effect"
  ADD CONSTRAINT "coordination_effect_fence_positive" CHECK ("fence" >= 1);

ALTER TABLE "coordination_effect"
  ADD CONSTRAINT "coordination_effect_state_valid" CHECK ("state" IN ('in_flight', 'succeeded', 'failed', 'outcome_unknown', 'not_executed'));

-- At most one active claim per task, including under concurrent claim races.
CREATE UNIQUE INDEX "coordination_lease_single_active_idx"
  ON "coordination_lease"("task_id") WHERE "state" = 'active';

-- Fences are strictly increasing per task: a new lease fence must exceed the
-- task's previous maximum, and the task fence may never decrease.
CREATE FUNCTION "yantra_coordination_lease_fence_monotonic"() RETURNS trigger
  LANGUAGE plpgsql AS $$
  BEGIN
    IF NEW."fence" <= COALESCE((
      SELECT MAX("fence") FROM "coordination_lease"
      WHERE "task_id" = NEW."task_id"
    ), 0) THEN
      RAISE EXCEPTION 'coordination lease fence must increase monotonically';
    END IF;
    RETURN NEW;
  END;
  $$;

CREATE TRIGGER "coordination_lease_fence_monotonic_trigger"
  BEFORE INSERT ON "coordination_lease"
  FOR EACH ROW EXECUTE FUNCTION "yantra_coordination_lease_fence_monotonic"();

CREATE FUNCTION "yantra_coordination_task_fence_monotonic"() RETURNS trigger
  LANGUAGE plpgsql AS $$
  BEGIN
    IF NEW."fence" < OLD."fence" THEN
      RAISE EXCEPTION 'coordination task fence cannot decrease';
    END IF;
    RETURN NEW;
  END;
  $$;

CREATE TRIGGER "coordination_task_fence_monotonic_trigger"
  BEFORE UPDATE OF "fence" ON "coordination_task"
  FOR EACH ROW EXECUTE FUNCTION "yantra_coordination_task_fence_monotonic"();
-- yantra:custom-end
