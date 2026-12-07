/**
 * Prisma/PostgreSQL implementation of {@link PersistenceStore}.
 *
 * This is the only module that issues PostgreSQL SQL. Every query filters by
 * the authenticated `ownerId` and `tenantId`; the composite foreign keys in the
 * schema are the backstop, not the primary control. Message and event appends
 * run inside one `SERIALIZABLE` transaction and rely on the
 * `(session_id, ordinal)` and `(run_id, sequence)` unique indexes so two writers
 * cannot both allocate the same slot and overwrite each other
 * (dream_build.md 12.4, 12.7).
 *
 * This module is type-checked and built but, by design, not exercised by the
 * unit tests: they inject a fake store. It must be verified against a
 * disposable PostgreSQL instance (see docs/database/persistence-service.md)
 * before any claim of live correctness.
 */

import { randomUUID } from "node:crypto";

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import {
  InvocationKind as DbInvocationKind,
  InvocationOutcome as DbInvocationOutcome,
  MessageRole as DbMessageRole,
  ProvenanceSource as DbProvenanceSource,
  ReceiptState as DbReceiptState,
  RunState as DbRunState,
  ToolExecutionStatus as DbToolExecutionStatus,
} from "../prisma/generated/enums.js";
import type {
  AcquireWorkerLeaseInput,
  AppendEventInput,
  AppendMessageInput,
  CreateRunInput,
  CreateSessionInput,
  ExecutionOutcome,
  MessageRole,
  ProvenanceSource,
  RecordExecutionOutcomeInput,
  RunState,
  RunTransitionInput,
  RunTransitionResult,
  StoredCheckpoint,
  StoredEvent,
  StoredExecutionOutcome,
  StoredMessage,
  StoredRun,
  StoredSession,
  StoredWorkerLease,
  WorkerLeaseOutcome,
  WorkloadIdentity,
} from "./contracts.js";
import {
  RUN_STATES,
  executionEvidenceDigest,
  executionOutcomeDigest,
  runTransitionDigest,
} from "./contracts.js";
import {
  ConflictError,
  NotFoundError,
  PersistenceServiceError,
  PersistenceUnavailableError,
} from "./errors.js";
import type { EventPage, MessagePage, PersistenceStore } from "./store.js";

const ROLE_TO_DB: Record<MessageRole, DbMessageRole> = {
  system: DbMessageRole.SYSTEM,
  developer: DbMessageRole.DEVELOPER,
  user: DbMessageRole.USER,
  assistant: DbMessageRole.ASSISTANT,
  tool: DbMessageRole.TOOL,
};

const DB_ROLE_TO_WIRE: Record<DbMessageRole, MessageRole> = {
  SYSTEM: "system",
  DEVELOPER: "developer",
  USER: "user",
  ASSISTANT: "assistant",
  TOOL: "tool",
};

/** Wire outcome names map to the stored ToolExecution/Invocation enums. */
const OUTCOME_TO_EXECUTION: Record<ExecutionOutcome, DbToolExecutionStatus> = {
  succeeded: DbToolExecutionStatus.SUCCEEDED,
  failed: DbToolExecutionStatus.FAILED,
  unknown: DbToolExecutionStatus.UNKNOWN,
};

const OUTCOME_TO_INVOCATION: Record<ExecutionOutcome, DbInvocationOutcome> = {
  succeeded: DbInvocationOutcome.SUCCEEDED,
  failed: DbInvocationOutcome.FAILED,
  unknown: DbInvocationOutcome.UNKNOWN,
};

const PROVENANCE_TO_DB: Record<ProvenanceSource, DbProvenanceSource> = {
  host: DbProvenanceSource.HOST,
  user: DbProvenanceSource.USER,
  model: DbProvenanceSource.MODEL,
  tool: DbProvenanceSource.TOOL,
  external: DbProvenanceSource.EXTERNAL,
};

const DB_PROVENANCE_TO_WIRE: Record<DbProvenanceSource, ProvenanceSource> = {
  HOST: "host",
  USER: "user",
  MODEL: "model",
  TOOL: "tool",
  EXTERNAL: "external",
};

const RUN_STATE_TO_DB: Record<RunState, DbRunState> = {
  created: DbRunState.CREATED,
  queued: DbRunState.QUEUED,
  ready: DbRunState.READY,
  resource_blocked: DbRunState.RESOURCE_BLOCKED,
  running: DbRunState.RUNNING,
  waiting_for_model: DbRunState.WAITING_FOR_MODEL,
  waiting_for_tool: DbRunState.WAITING_FOR_TOOL,
  waiting_for_approval: DbRunState.WAITING_FOR_APPROVAL,
  waiting_for_children: DbRunState.WAITING_FOR_CHILDREN,
  waiting_for_retry: DbRunState.WAITING_FOR_RETRY,
  suspended: DbRunState.SUSPENDED,
  completed: DbRunState.COMPLETED,
  failed: DbRunState.FAILED,
  cancelled: DbRunState.CANCELLED,
  budget_exhausted: DbRunState.BUDGET_EXHAUSTED,
  deadline_exceeded: DbRunState.DEADLINE_EXCEEDED,
  outcome_unknown: DbRunState.OUTCOME_UNKNOWN,
};

const DB_RUN_STATE_TO_WIRE: Record<DbRunState, RunState> = {
  CREATED: "created",
  QUEUED: "queued",
  READY: "ready",
  RESOURCE_BLOCKED: "resource_blocked",
  RUNNING: "running",
  WAITING_FOR_MODEL: "waiting_for_model",
  WAITING_FOR_TOOL: "waiting_for_tool",
  WAITING_FOR_APPROVAL: "waiting_for_approval",
  WAITING_FOR_CHILDREN: "waiting_for_children",
  WAITING_FOR_RETRY: "waiting_for_retry",
  SUSPENDED: "suspended",
  COMPLETED: "completed",
  FAILED: "failed",
  CANCELLED: "cancelled",
  BUDGET_EXHAUSTED: "budget_exhausted",
  DEADLINE_EXCEEDED: "deadline_exceeded",
  OUTCOME_UNKNOWN: "outcome_unknown",
};

/** Internal marker: a CAS race is retryable because a competing commit may have
 * written the replay receipt. Exhausting retries maps to a normal conflict. */
class RetryableTransitionError extends Error {
  readonly code = "P2034";
}

const MAX_WRITE_ATTEMPTS = 3;

/**
 * Task states a worker may claim. A terminal task is never claimable; a
 * RUNNING task must stay claimable so an expired worker's task can be taken
 * over with a higher fencing version.
 */
const CLAIMABLE_TASK_STATUSES: ReadonlySet<string> = new Set(["PENDING", "RUNNING"]);

/** A terminal task never changes hands again, for a claim or a renewal. */
const TERMINAL_TASK_STATUSES: ReadonlySet<string> = new Set([
  "COMPLETED",
  "FAILED",
  "CANCELLED",
]);

/** PostgreSQL `integer` upper bound for `worker_lease.fencing_version`. */
const MAX_FENCING_VERSION = 2_147_483_647;

type Transaction = Prisma.TransactionClient;

export class PrismaPersistenceStore implements PersistenceStore {
  readonly #client: PrismaClient;

  constructor(client: PrismaClient) {
    this.#client = client;
  }

  async createSession(
    identity: WorkloadIdentity,
    input: CreateSessionInput,
  ): Promise<StoredSession> {
    try {
      const row = await this.#client.session.create({
        data: {
          sessionId: input.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          retentionPolicy: input.retentionPolicy,
        },
      });
      return toStoredSession(row);
    } catch (error) {
      throw mapWriteError(error, "session");
    }
  }

  async getSession(identity: WorkloadIdentity, sessionId: string): Promise<StoredSession> {
    const row = await this.run(() =>
      this.#client.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      }),
    );
    if (row === null) {
      throw new NotFoundError();
    }
    return toStoredSession(row);
  }

  async createRun(identity: WorkloadIdentity, input: CreateRunInput): Promise<StoredRun> {
    if (input.event.sequence !== 1 || input.event.type !== "run.created") {
      throw new ConflictError("the admission event must be run.created at sequence 1");
    }
    return this.write("run", async (tx) => {
      const session = await tx.session.findFirst({
        where: {
          sessionId: input.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
        select: { sessionId: true },
      });
      if (session === null) {
        throw new NotFoundError();
      }

      const run = await tx.run.create({
        data: {
          runId: input.runId,
          sessionId: input.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          definitionVersion: input.definitionVersion,
          deadline: input.deadline === undefined ? null : new Date(input.deadline),
          ...(input.budget === undefined
            ? {}
            : { budget: input.budget as Prisma.InputJsonValue }),
        },
      });
      await tx.event.create({
        data: {
          eventId: input.event.eventId,
          runId: input.runId,
          sessionId: input.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: 1n,
          type: "run.created",
          schemaVersion: "1",
          occurredAt: new Date(input.event.occurredAt),
          actor: input.event.actor ?? null,
          payloadRef: input.event.payloadRef ?? null,
        },
      });
      return toStoredRun(run, 1n);
    });
  }

  async getRun(identity: WorkloadIdentity, runId: string): Promise<StoredRun> {
    // One repeatable-read snapshot keeps the state/version and the event cursor
    // consistent if a transition commits between the two queries.
    const found = await this.run(() =>
      this.#client.$transaction(
        async (tx) => {
          const row = await tx.run.findFirst({
            where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
          });
          if (row === null) {
            return null;
          }
          const aggregate = await tx.event.aggregate({
            _max: { sequence: true },
            where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
          });
          return { row, cursor: aggregate._max.sequence ?? 0n };
        },
        { isolationLevel: Prisma.TransactionIsolationLevel.RepeatableRead },
      ),
    );
    if (found === null) {
      throw new NotFoundError();
    }
    return toStoredRun(found.row, found.cursor);
  }

  async transitionRun(
    identity: WorkloadIdentity,
    runId: string,
    input: RunTransitionInput,
  ): Promise<RunTransitionResult> {
    return this.write("run transition", async (tx) => {
      const run = await tx.run.findFirst({
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true, state: true, stateVersion: true },
      });
      if (run === null) {
        throw new NotFoundError();
      }
      if (input.runId !== undefined && input.runId !== runId) {
        throw new ConflictError("runId does not match the path run");
      }
      if (input.sessionId !== undefined && input.sessionId !== run.sessionId) {
        throw new ConflictError("a run cannot be associated with multiple sessions");
      }

      const requestDigest = runTransitionDigest(identity, runId, run.sessionId, input);
      const receipt = await tx.transitionReceipt.findUnique({
        where: {
          ownerId_tenantId_idempotencyKey: {
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            idempotencyKey: input.idempotencyKey,
          },
        },
        select: { requestDigest: true, resultJson: true },
      });
      if (receipt !== null) {
        if (receipt.requestDigest !== requestDigest) {
          throw new ConflictError("idempotency key was reused with a different request");
        }
        return parseTransitionReceiptResult(
          receipt.resultJson,
          runId,
          input.idempotencyKey,
          requestDigest,
        );
      }

      const observedState = DB_RUN_STATE_TO_WIRE[run.state];
      const observedVersion = bigintToNumber(run.stateVersion, "run state version");
      if (
        observedVersion !== input.expectedVersion ||
        observedState !== input.currentState
      ) {
        throw new ConflictError(
          `run state conflict: expected version ${input.expectedVersion} in state ` +
            `${input.currentState}, current version ${observedVersion} in state ${observedState}`,
        );
      }

      const aggregate = await tx.event.aggregate({
        _max: { sequence: true },
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const nextSequence = bigintToNumber(
        aggregate._max.sequence ?? 0n,
        "event sequence",
      ) + 1;
      if (input.expectedEventSequence !== nextSequence) {
        throw new ConflictError(
          `event sequence ${input.expectedEventSequence} is not the next sequence ${nextSequence}`,
        );
      }

      const checkpoint = input.checkpoint;
      if (checkpoint !== undefined) {
        if (checkpoint.runId !== undefined && checkpoint.runId !== runId) {
          throw new ConflictError("checkpoint belongs to a different run");
        }
        const duplicate = await tx.checkpoint.findFirst({
          where: {
            runId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            OR: [
              { checkpointId: checkpoint.checkpointId },
              { stateVersion: BigInt(input.expectedVersion + 1) },
            ],
          },
          select: { checkpointId: true },
        });
        if (duplicate !== null) {
          throw new ConflictError(`checkpoint ${checkpoint.checkpointId} already exists`);
        }
      }

      const committedAt = new Date();
      const result: RunTransitionResult = {
        runId,
        sessionId: run.sessionId,
        state: input.nextState,
        version: input.expectedVersion + 1,
        eventSequence: input.expectedEventSequence,
        checkpointId: checkpoint === undefined ? null : checkpoint.checkpointId,
        idempotencyKey: input.idempotencyKey,
        requestDigest,
        replayed: false,
        committedAt: committedAt.toISOString(),
      };

      const updated = await tx.run.updateMany({
        where: {
          runId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          state: run.state,
          stateVersion: BigInt(input.expectedVersion),
        },
        data: {
          state: RUN_STATE_TO_DB[input.nextState],
          stateVersion: BigInt(result.version),
        },
      });
      if (updated.count !== 1) {
        // A competing writer advanced the run (or the transaction snapshot is
        // stale). Retry so an identical idempotency key can observe the winner's
        // receipt and replay instead of returning a spurious conflict.
        throw new RetryableTransitionError();
      }

      await tx.event.create({
        data: {
          eventId: input.event.eventId,
          runId,
          sessionId: run.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: BigInt(input.expectedEventSequence),
          type: input.event.type,
          schemaVersion: "1",
          occurredAt: new Date(input.event.occurredAt),
          actor: input.event.actor ?? null,
          payloadRef: input.event.payloadRef ?? null,
        },
      });

      if (checkpoint !== undefined) {
        await tx.checkpoint.create({
          data: {
            checkpointId: checkpoint.checkpointId,
            runId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            stateVersion: BigInt(checkpoint.stateVersion),
            eventCursor: BigInt(checkpoint.eventCursor),
            digest: checkpoint.digest,
            stateRef: checkpoint.stateRef ?? null,
          },
        });
      }

      await tx.transitionReceipt.create({
        data: {
          receiptId: randomUUID(),
          runId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          idempotencyKey: input.idempotencyKey,
          requestDigest,
          resultJson: result as unknown as Prisma.InputJsonValue,
          committedAt,
        },
      });
      return result;
    });
  }

  async getCheckpoint(
    identity: WorkloadIdentity,
    runId: string,
    checkpointId: string,
  ): Promise<StoredCheckpoint> {
    // A checkpoint outside the authenticated owner/tenant, or one attached to a
    // different run, is returned as the same not-found error so a caller cannot
    // probe for foreign boundaries.
    const row = await this.run(() =>
      this.#client.checkpoint.findFirst({
        where: {
          checkpointId,
          runId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      }),
    );
    if (row === null) {
      throw new NotFoundError();
    }
    return toStoredCheckpoint(row);
  }

  async recordExecutionOutcome(
    identity: WorkloadIdentity,
    executionId: string,
    input: RecordExecutionOutcomeInput,
  ): Promise<StoredExecutionOutcome> {
    return this.write("execution outcome", async (tx) => {
      // Lock the execution row first. This serializes concurrent settlements of
      // the same execution across independent connections; a competing key then
      // observes the committed terminal state instead of racing it.
      const rows = await tx.$queryRaw<
        Array<{ invocation_id: string; status: string }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "status"::text AS "status"
        FROM "tool_execution"
        WHERE "execution_id" = ${executionId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const execution = rows[0];
      if (execution === undefined) {
        // Absent and foreign are indistinguishable.
        throw new NotFoundError();
      }

      const requestDigest = executionOutcomeDigest(
        identity,
        executionId,
        execution.invocation_id,
        input,
      );
      const receipt = await tx.executionReceipt.findUnique({
        where: {
          ownerId_tenantId_idempotencyKey: {
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            idempotencyKey: input.idempotencyKey,
          },
        },
        select: {
          executionId: true,
          requestDigest: true,
          resultJson: true,
        },
      });
      if (receipt !== null) {
        if (receipt.executionId !== executionId || receipt.requestDigest !== requestDigest) {
          throw new ConflictError(
            "idempotency key was reused with a different execution outcome",
          );
        }
        return parseExecutionReceiptResult(
          receipt.resultJson,
          executionId,
          input.idempotencyKey,
          requestDigest,
        );
      }

      // Success is never granted from an unvalidated claim. It requires a
      // write-once, host-recorded evidence row in this exact owner/tenant scope
      // that binds this execution, the linked TOOL invocation, the same bounded
      // reference and a CONFIRMED state, and whose canonical digest still
      // matches. Anything else fails closed and leaves the execution DISPATCHED.
      if (input.outcome === "succeeded") {
        await requireConfirmedEvidence(
          tx,
          identity,
          executionId,
          execution.invocation_id,
          input.evidenceRef,
        );
      }

      if (execution.status !== DbToolExecutionStatus.DISPATCHED) {
        throw new ConflictError(
          `a tool execution in state ${execution.status} cannot be settled again`,
        );
      }
      const currentVersion = 0;
      if (input.expectedVersion !== currentVersion) {
        throw new ConflictError(
          `stale execution version: expected ${input.expectedVersion}, current ${currentVersion}`,
        );
      }

      const invocation = await tx.invocation.findFirst({
        where: {
          invocationId: execution.invocation_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
        select: { kind: true, outcome: true },
      });
      if (invocation === null) {
        throw new ConflictError("the linked invocation is missing from this scope");
      }
      if (invocation.kind !== DbInvocationKind.TOOL) {
        throw new ConflictError("the linked invocation is not a tool invocation");
      }
      if (invocation.outcome !== DbInvocationOutcome.PENDING) {
        throw new ConflictError("the linked invocation already has an outcome");
      }

      const committedAt = await readDatabaseNow(tx);
      const result: StoredExecutionOutcome = {
        executionId,
        invocationId: execution.invocation_id,
        status: input.outcome,
        version: currentVersion + 1,
        evidenceRef: input.evidenceRef ?? null,
        idempotencyKey: input.idempotencyKey,
        requestDigest,
        replayed: false,
        committedAt: committedAt.toISOString(),
      };

      const updated = await tx.toolExecution.updateMany({
        where: {
          executionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          status: DbToolExecutionStatus.DISPATCHED,
        },
        data: {
          status: OUTCOME_TO_EXECUTION[input.outcome],
          endedAt: committedAt,
        },
      });
      if (updated.count !== 1) {
        // A competing settlement won; retry so an identical key can replay and
        // a different key observes a clean terminal conflict.
        throw new RetryableTransitionError();
      }

      const invocationUpdated = await tx.invocation.updateMany({
        where: {
          invocationId: execution.invocation_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          kind: DbInvocationKind.TOOL,
          outcome: DbInvocationOutcome.PENDING,
        },
        data: {
          outcome: OUTCOME_TO_INVOCATION[input.outcome],
          endedAt: committedAt,
        },
      });
      if (invocationUpdated.count !== 1) {
        throw new ConflictError("the linked invocation changed while settling");
      }

      await tx.executionReceipt.create({
        data: {
          receiptId: randomUUID(),
          executionId,
          invocationId: execution.invocation_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          version: result.version,
          status: OUTCOME_TO_EXECUTION[input.outcome],
          evidenceRef: result.evidenceRef,
          idempotencyKey: input.idempotencyKey,
          requestDigest,
          resultJson: result as unknown as Prisma.InputJsonValue,
          committedAt,
        },
      });
      return result;
    });
  }

  async acquireWorkerLease(
    identity: WorkloadIdentity,
    input: AcquireWorkerLeaseInput,
  ): Promise<StoredWorkerLease> {
    // One serializable transaction per claim/renewal. The exact owner/tenant
    // task row is locked FOR UPDATE before the clock is read, so a request that
    // waited behind another transaction measures expiry from the instant it can
    // actually commit, not from transaction start. `clock_timestamp()` also
    // advances across the wait, unlike `now()`. The unique
    // (task_id, fencing_version) index is the backstop for two independent
    // connections and its P2002 retry re-reads the winner's committed lease.
    return this.write("worker lease", async (tx) => {
      const tasks = await tx.$queryRaw<Array<{ status: string }>>`
        SELECT "status"::text AS "status"
        FROM "task"
        WHERE "task_id" = ${input.taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const task = tasks[0];
      if (task === undefined) {
        // Absent and foreign are indistinguishable.
        throw new NotFoundError();
      }

      const databaseNow = await readDatabaseNow(tx);
      const expiresAt = new Date(
        databaseNow.getTime() + input.durationSeconds * 1_000,
      );
      // The newest generation is the only writable lease. A lower generation
      // that is still unexpired is superseded and can never renew.
      const latest = await tx.workerLease.findFirst({
        where: {
          taskId: input.taskId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
        orderBy: { fencingVersion: "desc" },
        select: {
          leaseId: true,
          taskId: true,
          workerId: true,
          fencingVersion: true,
          expiresAt: true,
        },
      });

      if (input.action === "renew") {
        if (TERMINAL_TASK_STATUSES.has(task.status)) {
          throw new ConflictError(`a task in state ${task.status} is not renewable`);
        }
        if (input.fencingVersion === undefined) {
          throw new ConflictError("fencingVersion is required to renew a lease");
        }
        if (
          latest === null ||
          latest.fencingVersion !== input.fencingVersion ||
          latest.workerId !== identity.subjectId
        ) {
          throw new ConflictError(
            "the lease is not held by this worker at the latest fencing version",
          );
        }
        if (latest.expiresAt.getTime() <= databaseNow.getTime()) {
          // An expired lease is never resurrected; the task must be reclaimed
          // with a higher fencing version.
          throw new ConflictError("the lease has expired");
        }
        const renewed = await tx.workerLease.updateMany({
          where: {
            leaseId: latest.leaseId,
            taskId: input.taskId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            workerId: identity.subjectId,
            fencingVersion: input.fencingVersion,
            expiresAt: { gt: databaseNow },
          },
          data: { expiresAt },
        });
        if (renewed.count !== 1) {
          // A competing renewal or takeover committed between the read and the
          // CAS write; the presented fence is no longer the active writer.
          throw new ConflictError("the lease changed while it was being renewed");
        }
        return toStoredWorkerLease(
          { ...latest, expiresAt },
          "renewed",
        );
      }

      if (!CLAIMABLE_TASK_STATUSES.has(task.status)) {
        throw new ConflictError(`a task in state ${task.status} is not claimable`);
      }

      if (latest !== null && latest.expiresAt.getTime() > databaseNow.getTime()) {
        // The current worker must renew; a claim never steals a live lease.
        throw new ConflictError("the task already has an active lease");
      }
      const fencingVersion = latest === null ? 1 : latest.fencingVersion + 1;
      if (fencingVersion > MAX_FENCING_VERSION) {
        throw new ConflictError("the task fencing version is exhausted");
      }

      const created = await tx.workerLease.create({
        data: {
          leaseId: randomUUID(),
          taskId: input.taskId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          workerId: identity.subjectId,
          expiresAt,
          createdAt: databaseNow,
          fencingVersion,
        },
      });
      return toStoredWorkerLease(created, "claimed");
    });
  }

  async appendMessage(
    identity: WorkloadIdentity,
    sessionId: string,
    input: AppendMessageInput,
  ): Promise<StoredMessage> {
    return this.write("message", async (tx) => {
      const session = await tx.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      });
      if (session === null) {
        throw new NotFoundError();
      }

      if (input.runId !== undefined) {
        const run = await tx.run.findFirst({
          where: {
            runId: input.runId,
            sessionId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
          },
          select: { runId: true },
        });
        if (run === null) {
          throw new NotFoundError("the referenced run was not found");
        }
      }

      const aggregate = await tx.message.aggregate({
        _max: { ordinal: true },
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const ordinal = (aggregate._max.ordinal ?? 0) + 1;

      const row = await tx.message.create({
        data: {
          messageId: input.messageId,
          sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          runId: input.runId ?? null,
          ordinal,
          role: ROLE_TO_DB[input.role],
          contentRef: input.contentRef,
          provenance:
            input.provenance === undefined ? null : PROVENANCE_TO_DB[input.provenance],
          sensitivity: input.sensitivity,
        },
      });
      return toStoredMessage(row);
    });
  }

  async listMessages(
    identity: WorkloadIdentity,
    sessionId: string,
    page: MessagePage,
  ): Promise<readonly StoredMessage[]> {
    await this.requireSession(identity, sessionId);
    const rows = await this.run(() =>
      this.#client.message.findMany({
        where: {
          sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          ordinal: { gt: page.afterOrdinal },
        },
        orderBy: { ordinal: "asc" },
        take: page.limit,
      }),
    );
    return rows.map(toStoredMessage);
  }

  async appendEvent(
    identity: WorkloadIdentity,
    runId: string,
    input: AppendEventInput,
  ): Promise<StoredEvent> {
    return this.write("event", async (tx) => {
      const run = await tx.run.findFirst({
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      });
      if (run === null) {
        throw new NotFoundError();
      }

      const aggregate = await tx.event.aggregate({
        _max: { sequence: true },
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const expected = (aggregate._max.sequence ?? 0n) + 1n;
      if (BigInt(input.sequence) !== expected) {
        throw new ConflictError(
          `event sequence ${input.sequence} is not the next sequence ${expected.toString()}`,
        );
      }

      const row = await tx.event.create({
        data: {
          eventId: input.eventId,
          runId,
          sessionId: run.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: BigInt(input.sequence),
          type: input.type,
          schemaVersion: "1",
          occurredAt: new Date(input.occurredAt),
          actor: input.actor ?? null,
          payloadRef: input.payloadRef ?? null,
        },
      });
      return toStoredEvent(row);
    });
  }

  async listEvents(
    identity: WorkloadIdentity,
    runId: string,
    page: EventPage,
  ): Promise<readonly StoredEvent[]> {
    await this.requireRun(identity, runId);
    const rows = await this.run(() =>
      this.#client.event.findMany({
        where: {
          runId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: { gt: BigInt(page.afterSequence) },
        },
        orderBy: { sequence: "asc" },
        take: page.limit,
      }),
    );
    return rows.map(toStoredEvent);
  }

  private async requireSession(identity: WorkloadIdentity, sessionId: string): Promise<void> {
    const session = await this.run(() =>
      this.#client.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      }),
    );
    if (session === null) {
      throw new NotFoundError();
    }
  }

  private async requireRun(identity: WorkloadIdentity, runId: string): Promise<void> {
    const run = await this.run(() =>
      this.#client.run.findFirst({
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { runId: true },
      }),
    );
    if (run === null) {
      throw new NotFoundError();
    }
  }

  private async run<T>(operation: () => Promise<T>): Promise<T> {
    try {
      return await operation();
    } catch (error) {
      if (error instanceof PersistenceServiceError) {
        throw error;
      }
      throw new PersistenceUnavailableError();
    }
  }

  private async write<T>(
    subject: string,
    operation: (tx: Transaction) => Promise<T>,
  ): Promise<T> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(operation, {
          isolationLevel: Prisma.TransactionIsolationLevel.Serializable,
        });
      } catch (error) {
        if (error instanceof PersistenceServiceError) {
          throw error;
        }
        attempt += 1;
        const code = prismaCode(error);
        const retryable = code === "P2034" || code === "P2002" || code === "P2003";
        if (!retryable || attempt >= MAX_WRITE_ATTEMPTS) {
          throw mapWriteError(error, subject);
        }
        await new Promise((resolve) => setTimeout(resolve, 5 * attempt));
      }
    }
  }
}

function toStoredSession(row: {
  sessionId: string;
  ownerId: string;
  tenantId: string;
  version: number;
  retentionPolicy: string;
  createdAt: Date;
  updatedAt: Date;
}): StoredSession {
  return {
    sessionId: row.sessionId,
    ownerId: row.ownerId,
    tenantId: row.tenantId,
    version: row.version,
    retentionPolicy: row.retentionPolicy,
    createdAt: row.createdAt.toISOString(),
    updatedAt: row.updatedAt.toISOString(),
  };
}

function toStoredRun(
  row: {
    runId: string;
    sessionId: string;
    ownerId: string;
    tenantId: string;
    definitionVersion: string;
    state: DbRunState;
    stateVersion: bigint;
    deadline: Date | null;
    budget: Prisma.JsonValue | null;
    createdAt: Date;
    updatedAt: Date;
  },
  eventCursor: bigint,
): StoredRun {
  const budget =
    row.budget !== null && typeof row.budget === "object" && !Array.isArray(row.budget)
      ? (row.budget as Record<string, unknown>)
      : null;
  return {
    runId: row.runId,
    sessionId: row.sessionId,
    ownerId: row.ownerId,
    tenantId: row.tenantId,
    definitionVersion: row.definitionVersion,
    state: DB_RUN_STATE_TO_WIRE[row.state],
    stateVersion: bigintToNumber(row.stateVersion, "run state version"),
    deadline: row.deadline === null ? null : row.deadline.toISOString(),
    budget,
    eventCursor: bigintToNumber(eventCursor, "event cursor"),
    createdAt: row.createdAt.toISOString(),
    updatedAt: row.updatedAt.toISOString(),
  };
}

function parseTransitionReceiptResult(
  value: Prisma.JsonValue,
  runId: string,
  idempotencyKey: string,
  requestDigest: string,
): RunTransitionResult {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new PersistenceUnavailableError("the stored transition receipt is invalid");
  }
  const record = value as Record<string, unknown>;
  const state = record["state"];
  const sessionId = record["sessionId"];
  const version = record["version"];
  const eventSequence = record["eventSequence"];
  const checkpointId = record["checkpointId"];
  const committedAt = record["committedAt"];
  if (
    record["runId"] !== runId ||
    record["idempotencyKey"] !== idempotencyKey ||
    record["requestDigest"] !== requestDigest ||
    typeof sessionId !== "string" ||
    typeof state !== "string" ||
    !(RUN_STATES as readonly string[]).includes(state) ||
    typeof version !== "number" ||
    !Number.isSafeInteger(version) ||
    typeof eventSequence !== "number" ||
    !Number.isSafeInteger(eventSequence) ||
    (checkpointId !== null && typeof checkpointId !== "string") ||
    typeof committedAt !== "string"
  ) {
    throw new PersistenceUnavailableError("the stored transition receipt is invalid");
  }
  return {
    runId,
    sessionId,
    state: state as RunState,
    version,
    eventSequence,
    checkpointId,
    idempotencyKey,
    requestDigest,
    replayed: true,
    committedAt,
  };
}

/** Validate a stored exact-replay receipt before returning it verbatim. */
function parseExecutionReceiptResult(
  value: Prisma.JsonValue,
  executionId: string,
  idempotencyKey: string,
  requestDigest: string,
): StoredExecutionOutcome {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new PersistenceUnavailableError("the stored execution receipt is invalid");
  }
  const record = value as Record<string, unknown>;
  const invocationId = record["invocationId"];
  const status = record["status"];
  const version = record["version"];
  const evidenceRef = record["evidenceRef"];
  const committedAt = record["committedAt"];
  if (
    record["executionId"] !== executionId ||
    record["idempotencyKey"] !== idempotencyKey ||
    record["requestDigest"] !== requestDigest ||
    typeof invocationId !== "string" ||
    typeof status !== "string" ||
    !["succeeded", "failed", "unknown"].includes(status) ||
    version !== 1 ||
    (evidenceRef !== null && typeof evidenceRef !== "string") ||
    typeof committedAt !== "string"
  ) {
    throw new PersistenceUnavailableError("the stored execution receipt is invalid");
  }
  return {
    executionId,
    invocationId,
    status: status as ExecutionOutcome,
    version,
    evidenceRef,
    idempotencyKey,
    requestDigest,
    replayed: true,
    committedAt,
  };
}

/**
 * Require a durable, write-once evidence row that authorizes `succeeded`.
 *
 * Runs inside the settlement transaction under SERIALIZABLE isolation, so the
 * authority is revalidated atomically with the execution CAS. Absent, foreign,
 * wrong-invocation, non-CONFIRMED and digest-mismatched evidence are the same
 * conflict and write nothing.
 */
async function requireConfirmedEvidence(
  tx: Transaction,
  identity: WorkloadIdentity,
  executionId: string,
  invocationId: string,
  evidenceRef: string | undefined,
): Promise<void> {
  if (evidenceRef === undefined) {
    throw new ConflictError("a succeeded tool outcome requires trusted evidence");
  }
  const row = await tx.executionEvidence.findFirst({
    where: {
      executionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      evidenceRef,
    },
    select: { invocationId: true, evidenceDigest: true, state: true },
  });
  if (row === null) {
    throw new ConflictError(
      "a succeeded tool outcome requires matching confirmed evidence from the " +
        "trusted outcome recorder",
    );
  }
  const expected = executionEvidenceDigest(identity, {
    executionId,
    invocationId,
    evidenceRef,
    state: "confirmed",
  });
  if (
    row.state !== DbReceiptState.CONFIRMED ||
    row.invocationId !== invocationId ||
    row.evidenceDigest !== expected
  ) {
    throw new ConflictError(
      "the stored evidence does not bind this exact confirmed execution outcome",
    );
  }
}

/** Read the committing transaction's wall clock; never trust the client.
 *
 * `clock_timestamp()` is evaluated when the statement runs, so a claim that
 * blocked on the task row lock measures its window from the post-wait instant.
 * `now()` would return transaction start and could hand out an already-expired
 * lease. */
async function readDatabaseNow(tx: Transaction): Promise<Date> {
  const rows = await tx.$queryRaw<Array<{ now: Date }>>`SELECT clock_timestamp() AS "now"`;
  const value = rows[0]?.now;
  if (!(value instanceof Date) || Number.isNaN(value.getTime())) {
    throw new PersistenceUnavailableError("the database clock is unavailable");
  }
  return value;
}

function toStoredWorkerLease(
  row: {
    leaseId: string;
    taskId: string;
    workerId: string;
    fencingVersion: number;
    expiresAt: Date;
  },
  action: WorkerLeaseOutcome,
): StoredWorkerLease {
  return {
    leaseId: row.leaseId,
    taskId: row.taskId,
    workerId: row.workerId,
    fencingVersion: row.fencingVersion,
    expiresAt: row.expiresAt.toISOString(),
    action,
  };
}

function toStoredCheckpoint(row: {
  checkpointId: string;
  runId: string;
  stateVersion: bigint;
  eventCursor: bigint;
  digest: string;
  stateRef: string | null;
  createdAt: Date;
}): StoredCheckpoint {
  return {
    checkpointId: row.checkpointId,
    runId: row.runId,
    stateVersion: bigintToNumber(row.stateVersion, "checkpoint state version"),
    eventCursor: bigintToNumber(row.eventCursor, "checkpoint event cursor"),
    digest: row.digest,
    stateRef: row.stateRef,
    createdAt: row.createdAt.toISOString(),
  };
}

function toStoredMessage(row: {
  messageId: string;
  sessionId: string;
  runId: string | null;
  ordinal: number;
  role: DbMessageRole;
  contentRef: string;
  provenance: DbProvenanceSource | null;
  sensitivity: string;
  createdAt: Date;
}): StoredMessage {
  return {
    messageId: row.messageId,
    sessionId: row.sessionId,
    runId: row.runId,
    ordinal: row.ordinal,
    role: DB_ROLE_TO_WIRE[row.role],
    contentRef: row.contentRef,
    provenance: row.provenance === null ? null : DB_PROVENANCE_TO_WIRE[row.provenance],
    sensitivity: row.sensitivity,
    createdAt: row.createdAt.toISOString(),
  };
}

function toStoredEvent(row: {
  eventId: string;
  runId: string;
  sessionId: string;
  sequence: bigint;
  type: string;
  schemaVersion: string;
  occurredAt: Date;
  actor: string | null;
  payloadRef: string | null;
}): StoredEvent {
  return {
    eventId: row.eventId,
    runId: row.runId,
    sessionId: row.sessionId,
    sequence: bigintToNumber(row.sequence, "event sequence"),
    type: row.type,
    schemaVersion: row.schemaVersion,
    occurredAt: row.occurredAt.toISOString(),
    actor: row.actor,
    payloadRef: row.payloadRef,
  };
}

function bigintToNumber(value: bigint, field: string): number {
  if (value > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new PersistenceUnavailableError(`${field} exceeds the safe integer range`);
  }
  return Number(value);
}

function prismaCode(error: unknown): string | undefined {
  if (error instanceof Prisma.PrismaClientKnownRequestError) {
    if (error.code === "P2010") {
      // A raw query can expose the PostgreSQL serialization failure through
      // the driver adapter instead of Prisma's transaction-conflict code.
      const driverError = error.meta?.["driverAdapterError"] as
        | { cause?: { originalCode?: unknown } }
        | undefined;
      if (error.meta?.["code"] === "40001" || driverError?.cause?.originalCode === "40001") {
        return "P2034";
      }
    }
    return error.code;
  }
  if (typeof error === "object" && error !== null && "code" in error) {
    const code = (error as { code?: unknown }).code;
    if (typeof code === "string") {
      return code;
    }
  }
  return undefined;
}

/** Map a database failure to a contract category without leaking SQL. */
function mapWriteError(error: unknown, subject: string): PersistenceServiceError {
  if (error instanceof PersistenceServiceError) {
    return error;
  }
  switch (prismaCode(error)) {
    case "P2002":
      return new ConflictError(`the ${subject} already exists`);
    case "P2003":
      return new ConflictError(`the ${subject} owner scope is not provisioned`);
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError();
  }
}
