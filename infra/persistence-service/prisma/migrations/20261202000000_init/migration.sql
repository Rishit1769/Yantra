-- CreateSchema
CREATE SCHEMA IF NOT EXISTS "public";

-- CreateEnum
CREATE TYPE "OwnerStatus" AS ENUM ('ACTIVE', 'SUSPENDED', 'DISABLED');

-- CreateEnum
CREATE TYPE "RunState" AS ENUM ('created', 'queued', 'ready', 'resource_blocked', 'running', 'waiting_for_model', 'waiting_for_tool', 'waiting_for_approval', 'waiting_for_children', 'waiting_for_retry', 'suspended', 'completed', 'failed', 'cancelled', 'budget_exhausted', 'deadline_exceeded', 'outcome_unknown');

-- CreateEnum
CREATE TYPE "MessageRole" AS ENUM ('system', 'developer', 'user', 'assistant', 'tool');

-- CreateEnum
CREATE TYPE "ProvenanceSource" AS ENUM ('host', 'user', 'model', 'tool', 'external');

-- CreateEnum
CREATE TYPE "TaskStatus" AS ENUM ('PENDING', 'RUNNING', 'WAITING_FOR_CHILDREN', 'COMPLETED', 'FAILED', 'CANCELLED');

-- CreateEnum
CREATE TYPE "InvocationKind" AS ENUM ('MODEL', 'TOOL', 'RETRIEVAL', 'WORKFLOW', 'OTHER');

-- CreateEnum
CREATE TYPE "InvocationOutcome" AS ENUM ('PENDING', 'SUCCEEDED', 'FAILED', 'UNKNOWN');

-- CreateEnum
CREATE TYPE "ToolExecutionStatus" AS ENUM ('PROPOSED', 'AUTHORIZED', 'DISPATCHED', 'SUCCEEDED', 'FAILED', 'UNKNOWN');

-- CreateEnum
CREATE TYPE "EffectState" AS ENUM ('PROPOSED', 'AUTHORIZED', 'IN_PROGRESS', 'ACCEPTED', 'CONFIRMED', 'PARTIAL', 'FAILED', 'UNKNOWN', 'RECONCILING', 'DENIED', 'CANCELLED');

-- CreateEnum
CREATE TYPE "ReceiptState" AS ENUM ('ACCEPTED', 'CONFIRMED', 'PARTIAL', 'FAILED', 'UNKNOWN');

-- CreateEnum
CREATE TYPE "ReviewState" AS ENUM ('DRAFT', 'APPROVED', 'REJECTED');

-- CreateEnum
CREATE TYPE "BindingState" AS ENUM ('ACTIVE', 'REVOKED', 'EXPIRED');

-- CreateEnum
CREATE TYPE "ScheduleOccurrenceStatus" AS ENUM ('PENDING', 'CLAIMED', 'COMPLETED', 'SKIPPED', 'FAILED');

-- CreateTable
CREATE TABLE "owner" (
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "display" TEXT NOT NULL,
    "status" "OwnerStatus" NOT NULL DEFAULT 'ACTIVE',
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "owner_pkey" PRIMARY KEY ("owner_id")
);

-- CreateTable
CREATE TABLE "agent_version" (
    "agent_id" UUID NOT NULL,
    "version" INTEGER NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "definition_digest" TEXT NOT NULL,
    "config_ref" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "agent_version_pkey" PRIMARY KEY ("agent_id","version")
);

-- CreateTable
CREATE TABLE "session" (
    "session_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "version" INTEGER NOT NULL DEFAULT 1,
    "retention_policy" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "session_pkey" PRIMARY KEY ("session_id")
);

-- CreateTable
CREATE TABLE "message" (
    "message_id" UUID NOT NULL,
    "session_id" UUID NOT NULL,
    "run_id" UUID,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "ordinal" INTEGER NOT NULL,
    "role" "MessageRole" NOT NULL,
    "content_ref" TEXT NOT NULL,
    "provenance" "ProvenanceSource",
    "sensitivity" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "message_pkey" PRIMARY KEY ("message_id")
);

-- CreateTable
CREATE TABLE "run" (
    "run_id" UUID NOT NULL,
    "session_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "definition_version" TEXT NOT NULL,
    "state" "RunState" NOT NULL DEFAULT 'created',
    "state_version" BIGINT NOT NULL DEFAULT 0,
    "deadline" TIMESTAMPTZ(6),
    "budget" JSONB,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "run_pkey" PRIMARY KEY ("run_id")
);

-- CreateTable
CREATE TABLE "task" (
    "task_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "parent_task_id" UUID,
    "status" "TaskStatus" NOT NULL DEFAULT 'PENDING',
    "allocation" JSONB,
    "depth" INTEGER NOT NULL DEFAULT 0,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "task_pkey" PRIMARY KEY ("task_id")
);

-- CreateTable
CREATE TABLE "event" (
    "event_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "session_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "sequence" BIGINT NOT NULL,
    "type" TEXT NOT NULL,
    "schema_version" TEXT NOT NULL DEFAULT '1',
    "occurred_at" TIMESTAMPTZ(6) NOT NULL,
    "actor" TEXT,
    "payload_ref" TEXT,

    CONSTRAINT "event_pkey" PRIMARY KEY ("event_id")
);

-- CreateTable
CREATE TABLE "invocation" (
    "invocation_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "task_id" UUID,
    "kind" "InvocationKind" NOT NULL,
    "request_digest" TEXT NOT NULL,
    "attempt" INTEGER NOT NULL DEFAULT 1,
    "outcome" "InvocationOutcome" NOT NULL DEFAULT 'PENDING',
    "started_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "ended_at" TIMESTAMPTZ(6),

    CONSTRAINT "invocation_pkey" PRIMARY KEY ("invocation_id")
);

-- CreateTable
CREATE TABLE "tool_execution" (
    "execution_id" UUID NOT NULL,
    "invocation_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "tool_ref" TEXT NOT NULL,
    "account_ref" TEXT,
    "status" "ToolExecutionStatus" NOT NULL DEFAULT 'PROPOSED',
    "receipt_ref" TEXT,
    "started_at" TIMESTAMPTZ(6),
    "ended_at" TIMESTAMPTZ(6),
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "tool_execution_pkey" PRIMARY KEY ("execution_id")
);

-- CreateTable
CREATE TABLE "approval" (
    "approval_id" UUID NOT NULL,
    "execution_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "proposal_hash" TEXT NOT NULL,
    "principal_ref" TEXT NOT NULL,
    "expires_at" TIMESTAMPTZ(6) NOT NULL,
    "consumed_at" TIMESTAMPTZ(6),
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "approval_pkey" PRIMARY KEY ("approval_id")
);

-- CreateTable
CREATE TABLE "checkpoint" (
    "checkpoint_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "state_version" BIGINT NOT NULL,
    "event_cursor" BIGINT NOT NULL,
    "digest" TEXT NOT NULL,
    "state_ref" TEXT,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "checkpoint_pkey" PRIMARY KEY ("checkpoint_id")
);

-- CreateTable
CREATE TABLE "skill_version" (
    "skill_id" UUID NOT NULL,
    "version" INTEGER NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "digest" TEXT NOT NULL,
    "manifest_ref" TEXT NOT NULL,
    "review_state" "ReviewState" NOT NULL DEFAULT 'DRAFT',
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "skill_version_pkey" PRIMARY KEY ("skill_id","version")
);

-- CreateTable
CREATE TABLE "memory_record" (
    "memory_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "type" TEXT NOT NULL,
    "source_refs" TEXT[],
    "sensitivity" TEXT NOT NULL,
    "content_ref" TEXT NOT NULL,
    "retention" TEXT NOT NULL,
    "confidence" DOUBLE PRECISION,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "memory_record_pkey" PRIMARY KEY ("memory_id")
);

-- CreateTable
CREATE TABLE "workflow" (
    "workflow_id" UUID NOT NULL,
    "version" INTEGER NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "dag_ref" TEXT NOT NULL,
    "policy_ref" TEXT NOT NULL,
    "digest" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "workflow_pkey" PRIMARY KEY ("workflow_id","version")
);

-- CreateTable
CREATE TABLE "schedule" (
    "schedule_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "workflow_id" UUID NOT NULL,
    "workflow_version" INTEGER NOT NULL,
    "timezone" TEXT NOT NULL,
    "next_due" TIMESTAMPTZ(6) NOT NULL,
    "enabled" BOOLEAN NOT NULL DEFAULT true,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "schedule_pkey" PRIMARY KEY ("schedule_id")
);

-- CreateTable
CREATE TABLE "schedule_occurrence" (
    "occurrence_id" UUID NOT NULL,
    "schedule_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "occurrence_key" TEXT NOT NULL,
    "due_at" TIMESTAMPTZ(6) NOT NULL,
    "status" "ScheduleOccurrenceStatus" NOT NULL DEFAULT 'PENDING',
    "run_id" UUID,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "schedule_occurrence_pkey" PRIMARY KEY ("occurrence_id")
);

-- CreateTable
CREATE TABLE "account_binding" (
    "account_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "issuer" TEXT NOT NULL,
    "subject" TEXT NOT NULL,
    "tenant_hint" TEXT,
    "alias" TEXT,
    "scopes" TEXT[],
    "credential_ref" TEXT NOT NULL,
    "state" "BindingState" NOT NULL DEFAULT 'ACTIVE',
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "account_binding_pkey" PRIMARY KEY ("account_id")
);

-- CreateTable
CREATE TABLE "remote_binding" (
    "binding_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "instance_id" UUID NOT NULL,
    "channel" TEXT NOT NULL,
    "channel_user_id" TEXT NOT NULL,
    "scope" TEXT NOT NULL,
    "state" "BindingState" NOT NULL DEFAULT 'ACTIVE',
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "remote_binding_pkey" PRIMARY KEY ("binding_id")
);

-- CreateTable
CREATE TABLE "artifact" (
    "artifact_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "digest" TEXT NOT NULL,
    "size" BIGINT NOT NULL,
    "media_type" TEXT NOT NULL,
    "locator" TEXT NOT NULL,
    "expires_at" TIMESTAMPTZ(6),
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "artifact_pkey" PRIMARY KEY ("artifact_id")
);

-- CreateTable
CREATE TABLE "evaluation" (
    "evaluation_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "suite_version" TEXT NOT NULL,
    "candidate_version" TEXT NOT NULL,
    "metrics_ref" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "evaluation_pkey" PRIMARY KEY ("evaluation_id")
);

-- CreateTable
CREATE TABLE "worker_lease" (
    "lease_id" UUID NOT NULL,
    "task_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "worker_id" TEXT NOT NULL,
    "expires_at" TIMESTAMPTZ(6) NOT NULL,
    "fencing_version" INTEGER NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "worker_lease_pkey" PRIMARY KEY ("lease_id")
);

-- CreateTable
CREATE TABLE "effect" (
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "task_id" UUID,
    "proposal_digest" TEXT NOT NULL,
    "account_ref" TEXT,
    "target" TEXT NOT NULL,
    "operation" TEXT NOT NULL,
    "state" "EffectState" NOT NULL DEFAULT 'PROPOSED',
    "current_attempt" INTEGER NOT NULL DEFAULT 0,
    "policy_version" TEXT NOT NULL,
    "idempotency_ref" TEXT NOT NULL,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "effect_pkey" PRIMARY KEY ("effect_id")
);

-- CreateTable
CREATE TABLE "effect_attempt" (
    "attempt_id" UUID NOT NULL,
    "effect_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "attempt_number" INTEGER NOT NULL,
    "invocation_id" UUID NOT NULL,
    "dispatch_claim_hash" TEXT NOT NULL,
    "dispatched_at" TIMESTAMPTZ(6),
    "settled_at" TIMESTAMPTZ(6),
    "outcome" "ReceiptState",
    "receipt_ref" TEXT,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "effect_attempt_pkey" PRIMARY KEY ("attempt_id")
);

-- CreateTable
CREATE TABLE "batch_continuation" (
    "continuation_id" UUID NOT NULL,
    "run_id" UUID NOT NULL,
    "owner_id" UUID NOT NULL,
    "tenant_id" UUID NOT NULL,
    "response_digest" TEXT NOT NULL,
    "proposal_list" JSONB NOT NULL,
    "next_position" INTEGER NOT NULL DEFAULT 0,
    "pending_approval" TEXT,
    "created_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updated_at" TIMESTAMPTZ(6) NOT NULL,

    CONSTRAINT "batch_continuation_pkey" PRIMARY KEY ("continuation_id")
);

-- CreateTable
CREATE TABLE "migration" (
    "version" TEXT NOT NULL,
    "checksum" TEXT NOT NULL,
    "applied_at" TIMESTAMPTZ(6) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "migration_pkey" PRIMARY KEY ("version")
);

-- CreateIndex
CREATE UNIQUE INDEX "owner_owner_id_tenant_id_key" ON "owner"("owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "agent_version_owner_id_agent_id_idx" ON "agent_version"("owner_id", "agent_id");

-- CreateIndex
CREATE INDEX "session_owner_id_updated_at_idx" ON "session"("owner_id", "updated_at");

-- CreateIndex
CREATE UNIQUE INDEX "session_session_id_owner_id_tenant_id_key" ON "session"("session_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "message_session_id_created_at_idx" ON "message"("session_id", "created_at");

-- CreateIndex
CREATE INDEX "message_run_id_idx" ON "message"("run_id");

-- CreateIndex
CREATE UNIQUE INDEX "message_session_id_ordinal_key" ON "message"("session_id", "ordinal");

-- CreateIndex
CREATE INDEX "run_session_id_created_at_idx" ON "run"("session_id", "created_at");

-- CreateIndex
CREATE INDEX "run_owner_id_state_idx" ON "run"("owner_id", "state");

-- CreateIndex
CREATE INDEX "run_state_updated_at_idx" ON "run"("state", "updated_at");

-- CreateIndex
CREATE UNIQUE INDEX "run_run_id_owner_id_tenant_id_key" ON "run"("run_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE UNIQUE INDEX "run_run_id_session_id_owner_id_tenant_id_key" ON "run"("run_id", "session_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "task_run_id_status_idx" ON "task"("run_id", "status");

-- CreateIndex
CREATE INDEX "task_parent_task_id_idx" ON "task"("parent_task_id");

-- CreateIndex
CREATE UNIQUE INDEX "task_task_id_owner_id_tenant_id_key" ON "task"("task_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "event_session_id_sequence_idx" ON "event"("session_id", "sequence");

-- CreateIndex
CREATE INDEX "event_run_id_type_occurred_at_idx" ON "event"("run_id", "type", "occurred_at");

-- CreateIndex
CREATE UNIQUE INDEX "event_run_id_sequence_key" ON "event"("run_id", "sequence");

-- CreateIndex
CREATE INDEX "invocation_run_id_started_at_idx" ON "invocation"("run_id", "started_at");

-- CreateIndex
CREATE INDEX "invocation_task_id_idx" ON "invocation"("task_id");

-- CreateIndex
CREATE UNIQUE INDEX "invocation_invocation_id_owner_id_tenant_id_key" ON "invocation"("invocation_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "tool_execution_invocation_id_status_idx" ON "tool_execution"("invocation_id", "status");

-- CreateIndex
CREATE UNIQUE INDEX "tool_execution_execution_id_owner_id_tenant_id_key" ON "tool_execution"("execution_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "approval_expires_at_idx" ON "approval"("expires_at");

-- CreateIndex
CREATE INDEX "approval_owner_id_expires_at_idx" ON "approval"("owner_id", "expires_at");

-- CreateIndex
CREATE UNIQUE INDEX "approval_execution_id_proposal_hash_key" ON "approval"("execution_id", "proposal_hash");

-- CreateIndex
CREATE INDEX "checkpoint_run_id_created_at_idx" ON "checkpoint"("run_id", "created_at");

-- CreateIndex
CREATE UNIQUE INDEX "checkpoint_run_id_state_version_key" ON "checkpoint"("run_id", "state_version");

-- CreateIndex
CREATE INDEX "skill_version_owner_id_skill_id_idx" ON "skill_version"("owner_id", "skill_id");

-- CreateIndex
CREATE INDEX "memory_record_owner_id_type_idx" ON "memory_record"("owner_id", "type");

-- CreateIndex
CREATE INDEX "memory_record_owner_id_sensitivity_idx" ON "memory_record"("owner_id", "sensitivity");

-- CreateIndex
CREATE INDEX "memory_record_owner_id_created_at_idx" ON "memory_record"("owner_id", "created_at");

-- CreateIndex
CREATE INDEX "workflow_owner_id_idx" ON "workflow"("owner_id");

-- CreateIndex
CREATE UNIQUE INDEX "workflow_workflow_id_version_owner_id_tenant_id_key" ON "workflow"("workflow_id", "version", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "schedule_enabled_next_due_idx" ON "schedule"("enabled", "next_due");

-- CreateIndex
CREATE INDEX "schedule_owner_id_next_due_idx" ON "schedule"("owner_id", "next_due");

-- CreateIndex
CREATE UNIQUE INDEX "schedule_schedule_id_owner_id_tenant_id_key" ON "schedule"("schedule_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE INDEX "schedule_occurrence_schedule_id_status_due_at_idx" ON "schedule_occurrence"("schedule_id", "status", "due_at");

-- CreateIndex
CREATE INDEX "schedule_occurrence_status_due_at_idx" ON "schedule_occurrence"("status", "due_at");

-- CreateIndex
CREATE UNIQUE INDEX "schedule_occurrence_schedule_id_occurrence_key_key" ON "schedule_occurrence"("schedule_id", "occurrence_key");

-- CreateIndex
CREATE INDEX "account_binding_owner_id_state_idx" ON "account_binding"("owner_id", "state");

-- CreateIndex
CREATE UNIQUE INDEX "account_binding_owner_id_issuer_subject_key" ON "account_binding"("owner_id", "issuer", "subject");

-- CreateIndex
CREATE INDEX "remote_binding_owner_id_state_idx" ON "remote_binding"("owner_id", "state");

-- CreateIndex
CREATE UNIQUE INDEX "remote_binding_owner_id_instance_id_channel_channel_user_id_key" ON "remote_binding"("owner_id", "instance_id", "channel", "channel_user_id");

-- CreateIndex
CREATE INDEX "artifact_owner_id_expires_at_idx" ON "artifact"("owner_id", "expires_at");

-- CreateIndex
CREATE INDEX "artifact_digest_idx" ON "artifact"("digest");

-- CreateIndex
CREATE INDEX "evaluation_owner_id_created_at_idx" ON "evaluation"("owner_id", "created_at");

-- CreateIndex
CREATE INDEX "worker_lease_task_id_expires_at_idx" ON "worker_lease"("task_id", "expires_at");

-- CreateIndex
CREATE INDEX "worker_lease_expires_at_idx" ON "worker_lease"("expires_at");

-- CreateIndex
CREATE UNIQUE INDEX "worker_lease_task_id_fencing_version_key" ON "worker_lease"("task_id", "fencing_version");

-- CreateIndex
CREATE INDEX "effect_owner_id_state_idx" ON "effect"("owner_id", "state");

-- CreateIndex
CREATE INDEX "effect_run_id_state_idx" ON "effect"("run_id", "state");

-- CreateIndex
CREATE UNIQUE INDEX "effect_effect_id_owner_id_tenant_id_key" ON "effect"("effect_id", "owner_id", "tenant_id");

-- CreateIndex
CREATE UNIQUE INDEX "effect_owner_id_idempotency_ref_key" ON "effect"("owner_id", "idempotency_ref");

-- CreateIndex
CREATE UNIQUE INDEX "effect_attempt_invocation_id_key" ON "effect_attempt"("invocation_id");

-- CreateIndex
CREATE INDEX "effect_attempt_owner_id_outcome_idx" ON "effect_attempt"("owner_id", "outcome");

-- CreateIndex
CREATE UNIQUE INDEX "effect_attempt_effect_id_attempt_number_key" ON "effect_attempt"("effect_id", "attempt_number");

-- CreateIndex
CREATE INDEX "batch_continuation_run_id_idx" ON "batch_continuation"("run_id");

-- CreateIndex
CREATE UNIQUE INDEX "batch_continuation_run_id_response_digest_key" ON "batch_continuation"("run_id", "response_digest");

-- AddForeignKey
ALTER TABLE "agent_version" ADD CONSTRAINT "agent_version_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "session" ADD CONSTRAINT "session_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "message" ADD CONSTRAINT "message_session_id_owner_id_tenant_id_fkey" FOREIGN KEY ("session_id", "owner_id", "tenant_id") REFERENCES "session"("session_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "run" ADD CONSTRAINT "run_session_id_owner_id_tenant_id_fkey" FOREIGN KEY ("session_id", "owner_id", "tenant_id") REFERENCES "session"("session_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "task" ADD CONSTRAINT "task_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "event" ADD CONSTRAINT "event_run_id_session_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "session_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "session_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "invocation" ADD CONSTRAINT "invocation_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "tool_execution" ADD CONSTRAINT "tool_execution_invocation_id_owner_id_tenant_id_fkey" FOREIGN KEY ("invocation_id", "owner_id", "tenant_id") REFERENCES "invocation"("invocation_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "approval" ADD CONSTRAINT "approval_execution_id_owner_id_tenant_id_fkey" FOREIGN KEY ("execution_id", "owner_id", "tenant_id") REFERENCES "tool_execution"("execution_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "checkpoint" ADD CONSTRAINT "checkpoint_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "skill_version" ADD CONSTRAINT "skill_version_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "memory_record" ADD CONSTRAINT "memory_record_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "workflow" ADD CONSTRAINT "workflow_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "schedule" ADD CONSTRAINT "schedule_workflow_id_workflow_version_owner_id_tenant_id_fkey" FOREIGN KEY ("workflow_id", "workflow_version", "owner_id", "tenant_id") REFERENCES "workflow"("workflow_id", "version", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "schedule_occurrence" ADD CONSTRAINT "schedule_occurrence_schedule_id_owner_id_tenant_id_fkey" FOREIGN KEY ("schedule_id", "owner_id", "tenant_id") REFERENCES "schedule"("schedule_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "account_binding" ADD CONSTRAINT "account_binding_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "remote_binding" ADD CONSTRAINT "remote_binding_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "artifact" ADD CONSTRAINT "artifact_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "evaluation" ADD CONSTRAINT "evaluation_owner_id_tenant_id_fkey" FOREIGN KEY ("owner_id", "tenant_id") REFERENCES "owner"("owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "worker_lease" ADD CONSTRAINT "worker_lease_task_id_owner_id_tenant_id_fkey" FOREIGN KEY ("task_id", "owner_id", "tenant_id") REFERENCES "task"("task_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "effect" ADD CONSTRAINT "effect_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "effect_attempt" ADD CONSTRAINT "effect_attempt_effect_id_owner_id_tenant_id_fkey" FOREIGN KEY ("effect_id", "owner_id", "tenant_id") REFERENCES "effect"("effect_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "batch_continuation" ADD CONSTRAINT "batch_continuation_run_id_owner_id_tenant_id_fkey" FOREIGN KEY ("run_id", "owner_id", "tenant_id") REFERENCES "run"("run_id", "owner_id", "tenant_id") ON DELETE CASCADE ON UPDATE CASCADE;
