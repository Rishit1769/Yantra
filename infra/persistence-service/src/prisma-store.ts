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
import { EffectState as DbEffectState } from "../prisma/generated/enums.js";
import type {
  AcquireWorkerLeaseInput,
  AppendEventInput,
  AppendMessageInput,
  AuthorizeEffectAttemptInput,
  CreateRunInput,
  CreateSessionInput,
  EffectClaimBinding,
  ExecutionOutcome,
  MessageRole,
  ProvenanceSource,
  RecordExecutionOutcomeInput,
  RedeemEffectClaimInput,
  RunState,
  RunTransitionInput,
  RunTransitionResult,
  StoredAuthorizedEffectAttempt,
  StoredCheckpoint,
  StoredEvent,
  StoredExecutionOutcome,
  StoredMessage,
  StoredRedeemedEffectClaim,
  StoredRun,
  StoredSession,
  StoredWorkerLease,
  TrustedEffectAuthority,
  WorkerLeaseOutcome,
  WorkloadIdentity,
} from "./contracts.js";
import {
  EFFECT_AUTHORIZED_EVENT_TYPE,
  EFFECT_REDEEMED_EVENT_TYPE,
  MAX_EFFECT_CLAIM_SECONDS,
  RUN_STATES,
  effectClaimDigest,
  effectOutboundIntentDigest,
  executionEvidenceDigest,
  executionOutcomeDigest,
  isTerminalRunState,
  parseAuthorizeEffectAttempt,
  parseRedeemEffectClaim,
  runTransitionDigest,
} from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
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
  readonly #effectAuthority: TrustedEffectAuthority | null;

  /**
   * `effectAuthority` is the host-owned live policy source for the durable
   * effect journal; timing always comes from the database clock. Without it,
   * transaction A is explicitly unavailable and nothing is written; there is no
   * caller-supplied fallback.
   */
  constructor(client: PrismaClient, effectAuthority?: TrustedEffectAuthority) {
    this.#client = client;
    this.#effectAuthority = effectAuthority ?? null;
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

  /**
   * Commit transaction A for one pre-provisioned first effect attempt.
   *
   * This is a host-owned seam, deliberately absent from {@link PersistenceStore}
   * and the HTTP route table: only the trusted runtime can present the minted
   * single-use claim. Inside one SERIALIZABLE transaction it locks the exact
   * scoped run, task, tool execution/linked invocation, pre-provisioned effect,
   * latest lease and approval; reads the database clock and synchronous live
   * policy *after* the locks; revalidates scope, immutable proposal digest,
   * idempotency reference, target/operation/account, expected version, live
   * latest worker fence, unconsumed and unexpired approval, claim lifetime and a
   * bounded claim hash; then consumes the approval, records the attempt and
   * appends the authorization event together. An absent effect is refused, never
   * constructed from caller data. Any failure (including a forced unique
   * violation on the event or attempt) rolls the whole transaction back, so no
   * approval is consumed and no claim becomes usable. Nothing external is
   * called.
   */
  async authorizeEffectAttempt(
    identity: WorkloadIdentity,
    input: AuthorizeEffectAttemptInput,
  ): Promise<StoredAuthorizedEffectAttempt> {
    const parsed = parseAuthorizeEffectAttempt(input);
    if (parsed.expectedVersion !== 0) {
      // This unit admits the first attempt only; later attempts need the
      // verified pre-dispatch-failure retry authority from a separate unit.
      throw new ConflictError("transaction A admits only the first effect attempt");
    }
    const authority = this.#effectAuthority;
    if (authority === null) {
      throw new PersistenceUnavailableError(
        "no trusted effect authority is configured for this store",
      );
    }

    return this.write("effect authorization", async (tx) => {
      // Lock order is run -> task -> execution -> effect -> lease -> approval so
      // two admissions for one run serialize on the run row first.
      const runs = await tx.$queryRaw<
        Array<{ session_id: string; state: string; deadline: Date | null }>
      >`
        SELECT "session_id"::text AS "session_id", "state"::text AS "state", "deadline"
        FROM "run"
        WHERE "run_id" = ${parsed.runId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const run = runs[0];
      if (run === undefined) {
        throw new NotFoundError();
      }
      // Raw SQL returns the mapped PostgreSQL labels, which match wire states.
      if (!Object.hasOwn(RUN_STATE_TO_DB, run.state)) {
        throw new PersistenceUnavailableError();
      }
      if (isTerminalRunState(run.state as RunState)) {
        throw new ForbiddenError(
          "effect_denied",
          "a terminal run cannot authorize a new effect attempt",
        );
      }

      const tasks = await tx.$queryRaw<Array<{ run_id: string; status: string }>>`
        SELECT "run_id"::text AS "run_id", "status"::text AS "status"
        FROM "task"
        WHERE "task_id" = ${parsed.taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const task = tasks[0];
      if (task === undefined) {
        throw new NotFoundError();
      }
      if (task.run_id !== parsed.runId) {
        throw new ConflictError("the task belongs to a different run");
      }
      if (TERMINAL_TASK_STATUSES.has(task.status)) {
        throw new ForbiddenError(
          "effect_denied",
          `a task in state ${task.status} cannot authorize an effect attempt`,
        );
      }

      // The tool execution is the pre-dispatch intent; its linked TOOL
      // invocation is the only invocation this attempt can bind.
      const executions = await tx.$queryRaw<
        Array<{
          invocation_id: string;
          status: string;
          account_ref: string | null;
        }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "status"::text AS "status",
               "account_ref"::text AS "account_ref"
        FROM "tool_execution"
        WHERE "execution_id" = ${parsed.executionId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const execution = executions[0];
      if (execution === undefined) {
        throw new NotFoundError();
      }
      if (execution.status !== DbToolExecutionStatus.PROPOSED) {
        throw new ConflictError(
          `a tool execution in state ${execution.status} cannot be authorized`,
        );
      }
      if (execution.account_ref !== (parsed.accountRef ?? null)) {
        throw new ForbiddenError(
          "effect_denied",
          "the execution account does not match the authorized effect",
        );
      }

      const invocation = await tx.invocation.findFirst({
        where: {
          invocationId: execution.invocation_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
        select: { runId: true, taskId: true, kind: true },
      });
      if (invocation === null) {
        throw new ConflictError("the linked invocation is missing from this scope");
      }
      if (invocation.kind !== DbInvocationKind.TOOL) {
        throw new ConflictError("effect authorization requires a tool invocation");
      }
      if (invocation.runId !== parsed.runId || invocation.taskId !== parsed.taskId) {
        throw new ConflictError("the linked invocation belongs to a different run or task");
      }

      const effects = await tx.$queryRaw<
        Array<{
          run_id: string;
          task_id: string | null;
          proposal_digest: string;
          account_ref: string | null;
          target: string;
          operation: string;
          state: string;
          current_attempt: number;
          policy_version: string;
          idempotency_ref: string;
        }>
      >`
        SELECT "run_id"::text AS "run_id", "task_id"::text AS "task_id",
               "proposal_digest", "account_ref"::text AS "account_ref",
               "target", "operation", "state"::text AS "state",
               "current_attempt", "policy_version", "idempotency_ref"
        FROM "effect"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const effect = effects[0];
      if (effect === undefined) {
        // Transaction A never invents authority: the logical effect and its
        // immutable tuple are pre-provisioned with the admission intent. Absent
        // and foreign scope are indistinguishable.
        throw new NotFoundError();
      }
      // A pre-provisioned logical effect may only be authorized once, and every
      // caller field must be its exact immutable binding.
      if (
        effect.run_id !== parsed.runId ||
        effect.task_id !== parsed.taskId ||
        effect.target !== parsed.target ||
        effect.operation !== parsed.operation ||
        effect.account_ref !== (parsed.accountRef ?? null) ||
        effect.proposal_digest !== parsed.proposalDigest ||
        effect.policy_version !== parsed.policyVersion ||
        effect.idempotency_ref !== parsed.idempotencyRef
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the effect binding does not match the authorized proposal",
        );
      }
      if (
        effect.state !== DbEffectState.PROPOSED ||
        effect.current_attempt !== parsed.expectedVersion
      ) {
        throw new ConflictError("effect version conflict");
      }

      const leases = await tx.$queryRaw<
        Array<{
          lease_id: string;
          worker_id: string;
          fencing_version: number;
          expires_at: Date;
        }>
      >`
        SELECT "lease_id"::text AS "lease_id", "worker_id"::text AS "worker_id",
               "fencing_version", "expires_at"
        FROM "worker_lease"
        WHERE "task_id" = ${parsed.taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        ORDER BY "fencing_version" DESC
        LIMIT 1
        FOR UPDATE
      `;
      const lease = leases[0];
      if (lease === undefined) {
        throw new ForbiddenError("effect_denied", "the task has no lease fence");
      }
      if (
        lease.lease_id !== parsed.leaseId ||
        lease.fencing_version !== parsed.fencingVersion ||
        lease.worker_id !== identity.subjectId
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the lease fence is not the active latest worker generation",
        );
      }

      const approvals = await tx.$queryRaw<
        Array<{
          proposal_hash: string;
          principal_ref: string;
          expires_at: Date;
          consumed_at: Date | null;
        }>
      >`
        SELECT "proposal_hash", "principal_ref", "expires_at", "consumed_at"
        FROM "approval"
        WHERE "approval_id" = ${parsed.approvalId}::uuid
          AND "execution_id" = ${parsed.executionId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const approval = approvals[0];
      if (approval === undefined) {
        throw new NotFoundError();
      }
      if (
        approval.proposal_hash !== parsed.proposalDigest ||
        approval.principal_ref !== identity.ownerId
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the approval does not bind this exact proposal and principal",
        );
      }
      if (approval.consumed_at !== null) {
        throw new ConflictError("the approval has already been consumed");
      }

      // Read the committing transaction's database clock only now, after every
      // row lock, using the same `clock_timestamp()` authority as lease
      // acquisition: a request that waited on a lock measures freshness from the
      // instant it can commit, not from transaction start. Only the live policy
      // version comes from the synchronous host source, also sampled after the
      // locks.
      const now = await readDatabaseNow(tx);
      let livePolicyVersion: string;
      try {
        const sample = authority.sample();
        if (
          typeof sample.policyVersion !== "string" ||
          sample.policyVersion.length === 0
        ) {
          throw new PersistenceUnavailableError();
        }
        livePolicyVersion = sample.policyVersion;
      } catch (error) {
        if (error instanceof PersistenceServiceError) {
          throw error;
        }
        throw new PersistenceUnavailableError();
      }
      if (parsed.policyVersion !== livePolicyVersion) {
        throw new ForbiddenError(
          "effect_denied",
          "the proposed policy version is not the current live policy",
        );
      }
      if (effect.policy_version !== livePolicyVersion) {
        throw new ForbiddenError(
          "effect_denied",
          "the stored effect policy version is stale",
        );
      }
      if (run.deadline !== null && run.deadline.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the run deadline has passed");
      }
      if (lease.expires_at.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the lease fence has expired");
      }
      if (approval.expires_at.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the approval has expired");
      }

      const issuedAt = new Date(parsed.claim.issuedAt);
      const claimExpiresAt = new Date(parsed.claim.expiresAt);
      if (issuedAt.getTime() > now.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "the dispatch claim was issued ahead of the database clock",
        );
      }
      if (claimExpiresAt.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim has expired");
      }
      if (claimExpiresAt.getTime() <= issuedAt.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim expiry is not after issuance");
      }
      if (
        claimExpiresAt.getTime() - issuedAt.getTime() >
        MAX_EFFECT_CLAIM_SECONDS * 1_000
      ) {
        throw new ForbiddenError(
          "effect_denied",
          `the dispatch claim outlives its ${MAX_EFFECT_CLAIM_SECONDS}-second bound`,
        );
      }
      if (claimExpiresAt.getTime() > lease.expires_at.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the lease fence");
      }
      if (claimExpiresAt.getTime() > approval.expires_at.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the approval");
      }
      if (run.deadline !== null && claimExpiresAt.getTime() > run.deadline.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the run deadline");
      }

      const claimBinding: EffectClaimBinding = {
        claimId: parsed.claim.claimId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        effectId: parsed.effectId,
        runId: parsed.runId,
        taskId: parsed.taskId,
        executionId: parsed.executionId,
        invocationId: execution.invocation_id,
        approvalId: parsed.approvalId,
        attemptNumber: 1,
        proposalDigest: parsed.proposalDigest,
        policyVersion: livePolicyVersion,
        target: parsed.target,
        operation: parsed.operation,
        accountRef: parsed.accountRef ?? null,
        idempotencyRef: parsed.idempotencyRef,
        leaseId: lease.lease_id,
        fencingVersion: lease.fencing_version,
        workerId: identity.subjectId,
        issuedAt: issuedAt.toISOString(),
        expiresAt: claimExpiresAt.toISOString(),
      };
      const dispatchClaimHash = effectClaimDigest(claimBinding);
      if (dispatchClaimHash !== parsed.claim.dispatchClaimHash) {
        throw new ForbiddenError(
          "effect_denied",
          "the dispatch claim hash does not bind this exact scope and attempt",
        );
      }

      // The effect is pre-provisioned; authorize it with an exact compare-and-set
      // over its immutable tuple and version. A missing or differing row never
      // becomes authority from the caller's target/operation/approval data.
      const advanced = await tx.effect.updateMany({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          state: DbEffectState.PROPOSED,
          currentAttempt: parsed.expectedVersion,
          proposalDigest: parsed.proposalDigest,
          policyVersion: livePolicyVersion,
        },
        data: {
          state: DbEffectState.AUTHORIZED,
          currentAttempt: 1,
        },
      });
      if (advanced.count !== 1) {
        throw new ConflictError("effect version conflict");
      }

      // Consume the single-use approval with an exact predicate. It is under
      // the row lock above, so a zero-row result is a real authority change,
      // not a race to retry.
      const consumed = await tx.approval.updateMany({
        where: {
          approvalId: parsed.approvalId,
          executionId: parsed.executionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          proposalHash: parsed.proposalDigest,
          principalRef: identity.ownerId,
          consumedAt: null,
          expiresAt: { gt: now },
        },
        data: { consumedAt: now },
      });
      if (consumed.count !== 1) {
        throw new ConflictError("the approval could not be consumed exactly once");
      }

      await tx.effectAttempt.create({
        data: {
          attemptId: randomUUID(),
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: 1,
          invocationId: execution.invocation_id,
          dispatchClaimHash,
          createdAt: now,
        },
      });

      const aggregate = await tx.event.aggregate({
        _max: { sequence: true },
        where: { runId: parsed.runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const eventSequence =
        bigintToNumber(aggregate._max.sequence ?? 0n, "event sequence") + 1;
      await tx.event.create({
        data: {
          eventId: parsed.eventId,
          runId: parsed.runId,
          sessionId: run.session_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: BigInt(eventSequence),
          type: EFFECT_AUTHORIZED_EVENT_TYPE,
          schemaVersion: "1",
          occurredAt: now,
          actor: identity.subjectId,
          payloadRef: null,
        },
      });

      return {
        effectId: parsed.effectId,
        effectState: "AUTHORIZED" as const,
        attemptNumber: 1,
        invocationId: execution.invocation_id,
        executionId: parsed.executionId,
        approvalId: parsed.approvalId,
        approvalConsumedAt: now.toISOString(),
        dispatchClaimHash,
        claimId: parsed.claim.claimId,
        claimIssuedAt: issuedAt.toISOString(),
        claimExpiresAt: claimExpiresAt.toISOString(),
        policyVersion: livePolicyVersion,
        proposalDigest: parsed.proposalDigest,
        target: parsed.target,
        operation: parsed.operation,
        accountRef: parsed.accountRef ?? null,
        idempotencyRef: parsed.idempotencyRef,
        leaseId: lease.lease_id,
        fencingVersion: lease.fencing_version,
        workerId: identity.subjectId,
        eventId: parsed.eventId,
        eventSequence,
        committedVersion: 1,
        committedAt: now.toISOString(),
      };
    });
  }

  /**
   * Commit transaction B: redeem one persisted A claim and record outbound
   * intent.
   *
   * Transaction A proves authorization; it never proves execution. This method
   * reloads the persisted A claim, recomputes its canonical digest from the
   * stored rows and the presented claim material, re-samples the live policy
   * and the database clock *after* every row lock, requires the latest live
   * exact worker fence and an approval already consumed by A, then performs one
   * scoped `dispatched_at IS NULL` CAS, advances the effect to IN_PROGRESS,
   * inserts the durable outbound intent and appends one ordered event. A second
   * call, a concurrent duplicate or any late failure cannot produce a second
   * dispatch permit. It performs no external call and does not settle anything.
   */
  async redeemEffectClaim(
    identity: WorkloadIdentity,
    input: RedeemEffectClaimInput,
  ): Promise<StoredRedeemedEffectClaim> {
    const parsed = parseRedeemEffectClaim(input);
    if (parsed.attemptNumber !== 1) {
      // Later attempts need the verified pre-dispatch-failure retry authority
      // from a separate unit; this one redeems only the first attempt.
      throw new ConflictError("transaction B redeems only the first effect attempt");
    }
    if (parsed.workerId !== identity.subjectId) {
      throw new ForbiddenError(
        "effect_denied",
        "the claim worker is not the authenticated worker",
      );
    }
    const authority = this.#effectAuthority;
    if (authority === null) {
      throw new PersistenceUnavailableError(
        "no trusted effect authority is configured for this store",
      );
    }

    return this.write("effect claim redemption", async (tx) => {
      // Same stable order as transaction A so an admission and a redemption
      // for one run serialize on the run row first.
      const runs = await tx.$queryRaw<
        Array<{ session_id: string; state: string; deadline: Date | null }>
      >`
        SELECT "session_id"::text AS "session_id", "state"::text AS "state", "deadline"
        FROM "run"
        WHERE "run_id" = ${parsed.runId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const run = runs[0];
      if (run === undefined) {
        throw new NotFoundError();
      }
      if (!Object.hasOwn(RUN_STATE_TO_DB, run.state)) {
        throw new PersistenceUnavailableError();
      }
      if (isTerminalRunState(run.state as RunState)) {
        throw new ForbiddenError(
          "effect_denied",
          "a terminal run cannot redeem an effect claim",
        );
      }

      const tasks = await tx.$queryRaw<Array<{ run_id: string; status: string }>>`
        SELECT "run_id"::text AS "run_id", "status"::text AS "status"
        FROM "task"
        WHERE "task_id" = ${parsed.taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const task = tasks[0];
      if (task === undefined) {
        throw new NotFoundError();
      }
      if (task.run_id !== parsed.runId) {
        throw new ConflictError("the task belongs to a different run");
      }
      if (TERMINAL_TASK_STATUSES.has(task.status)) {
        throw new ForbiddenError(
          "effect_denied",
          `a task in state ${task.status} cannot redeem an effect claim`,
        );
      }

      const executions = await tx.$queryRaw<
        Array<{ invocation_id: string; status: string; account_ref: string | null }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "status"::text AS "status",
               "account_ref"::text AS "account_ref"
        FROM "tool_execution"
        WHERE "execution_id" = ${parsed.executionId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const execution = executions[0];
      if (execution === undefined) {
        throw new NotFoundError();
      }
      if (execution.status !== DbToolExecutionStatus.PROPOSED) {
        throw new ConflictError(
          `a tool execution in state ${execution.status} cannot redeem a claim`,
        );
      }
      if (execution.account_ref !== (parsed.accountRef ?? null)) {
        throw new ForbiddenError(
          "effect_denied",
          "the execution account does not match the authorized effect",
        );
      }
      if (execution.invocation_id !== parsed.invocationId) {
        throw new ConflictError("the claim invocation is not the execution's invocation");
      }

      const invocation = await tx.invocation.findFirst({
        where: {
          invocationId: execution.invocation_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
        select: { runId: true, taskId: true, kind: true },
      });
      if (invocation === null) {
        throw new ConflictError("the linked invocation is missing from this scope");
      }
      if (invocation.kind !== DbInvocationKind.TOOL) {
        throw new ConflictError("effect redemption requires a tool invocation");
      }
      if (invocation.runId !== parsed.runId || invocation.taskId !== parsed.taskId) {
        throw new ConflictError("the linked invocation belongs to a different run or task");
      }

      const effects = await tx.$queryRaw<
        Array<{
          run_id: string;
          task_id: string | null;
          proposal_digest: string;
          account_ref: string | null;
          target: string;
          operation: string;
          state: string;
          current_attempt: number;
          policy_version: string;
          idempotency_ref: string;
        }>
      >`
        SELECT "run_id"::text AS "run_id", "task_id"::text AS "task_id",
               "proposal_digest", "account_ref"::text AS "account_ref",
               "target", "operation", "state"::text AS "state",
               "current_attempt", "policy_version", "idempotency_ref"
        FROM "effect"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const effect = effects[0];
      if (effect === undefined) {
        throw new NotFoundError();
      }
      if (
        effect.run_id !== parsed.runId ||
        effect.task_id !== parsed.taskId ||
        effect.target !== parsed.target ||
        effect.operation !== parsed.operation ||
        effect.account_ref !== (parsed.accountRef ?? null) ||
        effect.proposal_digest !== parsed.proposalDigest ||
        effect.policy_version !== parsed.policyVersion ||
        effect.idempotency_ref !== parsed.idempotencyRef
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the effect binding does not match the authorized proposal",
        );
      }
      if (
        effect.state !== DbEffectState.AUTHORIZED ||
        effect.current_attempt !== parsed.attemptNumber
      ) {
        throw new ConflictError("effect state conflict");
      }

      const attempts = await tx.$queryRaw<
        Array<{
          invocation_id: string;
          dispatch_claim_hash: string;
          dispatched_at: Date | null;
        }>
      >`
        SELECT "invocation_id"::text AS "invocation_id",
               "dispatch_claim_hash", "dispatched_at"
        FROM "effect_attempt"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "attempt_number" = ${parsed.attemptNumber}
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const attempt = attempts[0];
      if (attempt === undefined) {
        throw new NotFoundError();
      }
      if (attempt.invocation_id !== parsed.invocationId) {
        throw new ConflictError("the persisted attempt invocation does not match the claim");
      }
      if (attempt.dispatched_at !== null) {
        throw new ConflictError("the claim has already been redeemed");
      }
      if (attempt.dispatch_claim_hash !== parsed.claim.dispatchClaimHash) {
        throw new ConflictError("the presented claim does not match the persisted claim");
      }

      const leases = await tx.$queryRaw<
        Array<{
          lease_id: string;
          worker_id: string;
          fencing_version: number;
          expires_at: Date;
        }>
      >`
        SELECT "lease_id"::text AS "lease_id", "worker_id"::text AS "worker_id",
               "fencing_version", "expires_at"
        FROM "worker_lease"
        WHERE "task_id" = ${parsed.taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        ORDER BY "fencing_version" DESC
        LIMIT 1
        FOR UPDATE
      `;
      const lease = leases[0];
      if (lease === undefined) {
        throw new ForbiddenError("effect_denied", "the task has no lease fence");
      }
      if (
        lease.lease_id !== parsed.leaseId ||
        lease.fencing_version !== parsed.fencingVersion ||
        lease.worker_id !== identity.subjectId ||
        lease.worker_id !== parsed.workerId
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the lease fence is not the active latest worker generation",
        );
      }

      const approvals = await tx.$queryRaw<
        Array<{
          proposal_hash: string;
          principal_ref: string;
          expires_at: Date;
          consumed_at: Date | null;
        }>
      >`
        SELECT "proposal_hash", "principal_ref", "expires_at", "consumed_at"
        FROM "approval"
        WHERE "approval_id" = ${parsed.approvalId}::uuid
          AND "execution_id" = ${parsed.executionId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const approval = approvals[0];
      if (approval === undefined) {
        throw new NotFoundError();
      }
      if (
        approval.proposal_hash !== parsed.proposalDigest ||
        approval.principal_ref !== identity.ownerId
      ) {
        throw new ForbiddenError(
          "effect_denied",
          "the approval does not bind this exact proposal and principal",
        );
      }
      // Transaction A must have consumed the approval; B never consumes one and
      // cannot redeem a claim that was never admitted.
      if (approval.consumed_at === null) {
        throw new ForbiddenError(
          "effect_denied",
          "the approval was not consumed by transaction A",
        );
      }

      // Read the committing transaction's database clock only after every lock,
      // then resample the trusted live policy. A request that waited on a lock
      // measures freshness from the instant it can commit.
      const now = await readDatabaseNow(tx);
      let livePolicyVersion: string;
      try {
        const sample = authority.sample();
        if (
          typeof sample.policyVersion !== "string" ||
          sample.policyVersion.length === 0
        ) {
          throw new PersistenceUnavailableError();
        }
        livePolicyVersion = sample.policyVersion;
      } catch (error) {
        if (error instanceof PersistenceServiceError) {
          throw error;
        }
        throw new PersistenceUnavailableError();
      }
      if (parsed.policyVersion !== livePolicyVersion) {
        throw new ForbiddenError(
          "effect_denied",
          "the proposed policy version is not the current live policy",
        );
      }
      if (effect.policy_version !== livePolicyVersion) {
        throw new ForbiddenError(
          "effect_denied",
          "the stored effect policy version is stale",
        );
      }

      const issuedAt = new Date(parsed.claim.issuedAt);
      const claimExpiresAt = new Date(parsed.claim.expiresAt);
      if (run.deadline !== null && run.deadline.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the run deadline has passed");
      }
      if (lease.expires_at.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the lease fence has expired");
      }
      if (approval.expires_at.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the approval has expired");
      }
      if (approval.consumed_at.getTime() > now.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "the approval consumption is ahead of the database clock",
        );
      }
      if (issuedAt.getTime() > now.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "the dispatch claim was issued ahead of the database clock",
        );
      }
      if (claimExpiresAt.getTime() <= now.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim has expired");
      }
      if (claimExpiresAt.getTime() <= issuedAt.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim expiry is not after issuance");
      }
      if (
        claimExpiresAt.getTime() - issuedAt.getTime() >
        MAX_EFFECT_CLAIM_SECONDS * 1_000
      ) {
        throw new ForbiddenError(
          "effect_denied",
          `the dispatch claim outlives its ${MAX_EFFECT_CLAIM_SECONDS}-second bound`,
        );
      }
      if (claimExpiresAt.getTime() > lease.expires_at.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the lease fence");
      }
      if (claimExpiresAt.getTime() > approval.expires_at.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the approval");
      }
      if (run.deadline !== null && claimExpiresAt.getTime() > run.deadline.getTime()) {
        throw new ForbiddenError("effect_denied", "the dispatch claim outlives the run deadline");
      }

      // Bind the exact persisted A claim: the canonical digest covers the claim
      // UUID/lifetime, scope, effect/attempt, run/task, execution/invocation,
      // approval, proposal, live policy, destination, idempotency reference and
      // the latest worker fence. A changed field cannot match the stored hash.
      const claimBinding: EffectClaimBinding = {
        claimId: parsed.claim.claimId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        effectId: parsed.effectId,
        runId: parsed.runId,
        taskId: parsed.taskId,
        executionId: parsed.executionId,
        invocationId: execution.invocation_id,
        approvalId: parsed.approvalId,
        attemptNumber: 1,
        proposalDigest: parsed.proposalDigest,
        policyVersion: livePolicyVersion,
        target: parsed.target,
        operation: parsed.operation,
        accountRef: parsed.accountRef ?? null,
        idempotencyRef: parsed.idempotencyRef,
        leaseId: lease.lease_id,
        fencingVersion: lease.fencing_version,
        workerId: identity.subjectId,
        issuedAt: issuedAt.toISOString(),
        expiresAt: claimExpiresAt.toISOString(),
      };
      const claimDigest = effectClaimDigest(claimBinding);
      if (claimDigest !== attempt.dispatch_claim_hash) {
        throw new ForbiddenError(
          "effect_denied",
          "the presented claim does not bind this exact scope and attempt",
        );
      }

      // One scoped redemption CAS. The attempt marker moves first; a concurrent
      // caller blocks on the effect row above and then sees a non-null marker
      // or a non-AUTHORIZED effect and cannot produce a second permit.
      const redeemed = await tx.effectAttempt.updateMany({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          dispatchClaimHash: claimDigest,
          dispatchedAt: null,
        },
        data: { dispatchedAt: now },
      });
      if (redeemed.count !== 1) {
        throw new ConflictError("the claim has already been redeemed");
      }

      const advanced = await tx.effect.updateMany({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          state: DbEffectState.AUTHORIZED,
          currentAttempt: parsed.attemptNumber,
          proposalDigest: parsed.proposalDigest,
          policyVersion: livePolicyVersion,
        },
        data: { state: DbEffectState.IN_PROGRESS },
      });
      if (advanced.count !== 1) {
        throw new ConflictError("effect state conflict");
      }

      const outboundIntent = {
        effectId: parsed.effectId,
        invocationId: execution.invocation_id,
        attemptNumber: parsed.attemptNumber,
        claimDigest,
        target: parsed.target,
        operation: parsed.operation,
        idempotencyRef: parsed.idempotencyRef,
        createdAt: now.toISOString(),
      };
      const intentDigest = effectOutboundIntentDigest(outboundIntent);
      await tx.effectOutboundIntent.create({
        data: {
          outboundIntentId: randomUUID(),
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          invocationId: execution.invocation_id,
          claimDigest,
          target: parsed.target,
          operation: parsed.operation,
          idempotencyRef: parsed.idempotencyRef,
          intentDigest,
          createdAt: now,
        },
      });

      const aggregate = await tx.event.aggregate({
        _max: { sequence: true },
        where: { runId: parsed.runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const eventSequence =
        bigintToNumber(aggregate._max.sequence ?? 0n, "event sequence") + 1;
      await tx.event.create({
        data: {
          eventId: parsed.eventId,
          runId: parsed.runId,
          sessionId: run.session_id,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: BigInt(eventSequence),
          type: EFFECT_REDEEMED_EVENT_TYPE,
          schemaVersion: "1",
          occurredAt: now,
          actor: identity.subjectId,
          payloadRef: null,
        },
      });

      return {
        effectId: parsed.effectId,
        effectState: "IN_PROGRESS" as const,
        attemptNumber: parsed.attemptNumber,
        invocationId: execution.invocation_id,
        executionId: parsed.executionId,
        approvalId: parsed.approvalId,
        claimId: parsed.claim.claimId,
        dispatchClaimHash: claimDigest,
        claimIssuedAt: issuedAt.toISOString(),
        claimExpiresAt: claimExpiresAt.toISOString(),
        policyVersion: livePolicyVersion,
        proposalDigest: parsed.proposalDigest,
        target: parsed.target,
        operation: parsed.operation,
        accountRef: parsed.accountRef ?? null,
        idempotencyRef: parsed.idempotencyRef,
        leaseId: lease.lease_id,
        fencingVersion: lease.fencing_version,
        workerId: identity.subjectId,
        dispatchedAt: now.toISOString(),
        outboundIntent: { ...outboundIntent, digest: intentDigest },
        eventId: parsed.eventId,
        eventSequence,
      };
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
  // The pg driver can emit this typed cause directly during a transaction.
  if (error instanceof Error && error.name === "DriverAdapterError") {
    const cause: unknown = error.cause;
    if (
      typeof cause === "object" && cause !== null &&
      "kind" in cause && cause.kind === "TransactionWriteConflict"
    ) {
      return "P2034";
    }
  }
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
