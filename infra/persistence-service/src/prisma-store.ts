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
import { EffectEvidenceKind as DbEffectEvidenceKind } from "../prisma/generated/enums.js";
import type {
  AcquireWorkerLeaseInput,
  AppendEventInput,
  AppendMessageInput,
  AuthorizeCoordinationEffectInput,
  AuthorizeEffectAttemptInput,
  CancelCoordinationTaskInput,
  ClaimCoordinationTaskInput,
  CoordinationCancelResult,
  CoordinationClaimResult,
  CoordinationCode,
  CoordinationEffectRecord,
  CoordinationEffectResult,
  CoordinationExpireResult,
  CoordinationLeaseResult,
  CoordinationLeaseState,
  CoordinationLeaseView,
  CoordinationReconcileResult,
  CoordinationSettleResult,
  CoordinationTaskDefinition,
  CoordinationTaskRecord,
  CoordinationTaskStatus,
  CreateRunInput,
  CreateSessionInput,
  EffectClaimBinding,
  EffectBatchContinuationInput,
  EffectEvidenceKind,
  EffectOutcome,
  ExecutionOutcome,
  ExpireCoordinationInput,
  MessageRole,
  ProvenanceSource,
  ReconcileCoordinationEffectInput,
  RecordCoordinationEffectOutcomeInput,
  RecordEffectEvidenceInput,
  RecordExecutionOutcomeInput,
  RedeemEffectClaimInput,
  RegisterCoordinationTaskInput,
  RenewCoordinationLeaseInput,
  RunState,
  RunTransitionInput,
  RunTransitionResult,
  SettleCoordinationTaskInput,
  SettleEffectAttemptInput,
  StoredAuthorizedEffectAttempt,
  StoredCheckpoint,
  StoredEffectEvidence,
  StoredEffectSettlement,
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
  EFFECT_OUTCOME_EFFECT_STATE,
  EFFECT_OUTCOME_EVIDENCE,
  EFFECT_REDEEMED_EVENT_TYPE,
  EFFECT_SETTLED_EVENT_TYPE,
  MAX_EFFECT_CLAIM_SECONDS,
  RUN_STATES,
  effectClaimDigest,
  effectEvidenceDigest,
  effectOutboundIntentDigest,
  effectSettlementReceiptDigest,
  effectSettlementRequestDigest,
  executionEvidenceDigest,
  executionOutcomeDigest,
  isTerminalRunState,
  parseAuthorizeEffectAttempt,
  parseCoordinationTaskDefinition,
  parseRecordEffectEvidence,
  parseRedeemEffectClaim,
  parseSettleEffectAttempt,
  runTransitionDigest,
} from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
  NotFoundError,
  PersistenceServiceError,
  PersistenceUnavailableError,
} from "./errors.js";
import type {
  CoordinationLeaseStore,
  EffectAuthorizationStore,
  EventPage,
  MessagePage,
  PersistenceStore,
} from "./store.js";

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

/** Wire settlement dispositions map to the stored ReceiptState/EffectState. */
const EFFECT_OUTCOME_TO_DB_STATE: Record<EffectOutcome, DbEffectState> = {
  accepted: DbEffectState.ACCEPTED,
  confirmed: DbEffectState.CONFIRMED,
  partial: DbEffectState.PARTIAL,
  failed: DbEffectState.FAILED,
  unknown: DbEffectState.UNKNOWN,
};

const EFFECT_OUTCOME_TO_RECEIPT: Record<EffectOutcome, DbReceiptState> = {
  accepted: DbReceiptState.ACCEPTED,
  confirmed: DbReceiptState.CONFIRMED,
  partial: DbReceiptState.PARTIAL,
  failed: DbReceiptState.FAILED,
  unknown: DbReceiptState.UNKNOWN,
};

const DB_RECEIPT_TO_EFFECT_OUTCOME: Record<DbReceiptState, EffectOutcome> = {
  ACCEPTED: "accepted",
  CONFIRMED: "confirmed",
  PARTIAL: "partial",
  FAILED: "failed",
  UNKNOWN: "unknown",
};

const EFFECT_EVIDENCE_TO_DB: Record<EffectEvidenceKind, DbEffectEvidenceKind> = {
  provider_acknowledged: DbEffectEvidenceKind.PROVIDER_ACKNOWLEDGED,
  provider_confirmed: DbEffectEvidenceKind.PROVIDER_CONFIRMED,
  provider_rejected: DbEffectEvidenceKind.PROVIDER_REJECTED,
  pre_dispatch_failed: DbEffectEvidenceKind.PRE_DISPATCH_FAILED,
  dispatch_uncertain: DbEffectEvidenceKind.DISPATCH_UNCERTAIN,
};

const DB_EFFECT_EVIDENCE_TO_WIRE: Record<DbEffectEvidenceKind, EffectEvidenceKind> = {
  PROVIDER_ACKNOWLEDGED: "provider_acknowledged",
  PROVIDER_CONFIRMED: "provider_confirmed",
  PROVIDER_REJECTED: "provider_rejected",
  PRE_DISPATCH_FAILED: "pre_dispatch_failed",
  DISPATCH_UNCERTAIN: "dispatch_uncertain",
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

export class PrismaPersistenceStore
  implements PersistenceStore, EffectAuthorizationStore, CoordinationLeaseStore
{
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

  /**
   * Record one write-once piece of host-owned evidence for a redeemed effect
   * attempt (between transactions B and C).
   *
   * This is a host-only seam: it is absent from the `PersistenceStore`
   * interface, the HTTP handler and the route table, so no transport can mint
   * evidence. The store derives the canonical evidence digest itself; a caller
   * cannot supply a digest or a trust flag. Evidence is refused unless the
   * effect is `IN_PROGRESS`, the attempt is the current redeemed attempt with a
   * committed outbound intent, and the observation instant lies between that
   * intent and the database clock read after the locks. A second evidence row
   * for the same attempt is a conflict.
   */
  async recordEffectEvidence(
    identity: WorkloadIdentity,
    input: RecordEffectEvidenceInput,
  ): Promise<StoredEffectEvidence> {
    const parsed = parseRecordEffectEvidence(input);
    return this.write("effect evidence", async (tx) => {
      const effects = await tx.$queryRaw<
        Array<{
          run_id: string;
          state: string;
          current_attempt: number;
          proposal_digest: string;
        }>
      >`
        SELECT "run_id"::text AS "run_id", "state"::text AS "state",
               "current_attempt", "proposal_digest"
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
        String(effect.state).toUpperCase() !== DbEffectState.IN_PROGRESS ||
        effect.current_attempt !== parsed.attemptNumber
      ) {
        throw new ConflictError("effect state conflict");
      }

      const attempts = await tx.$queryRaw<
        Array<{ invocation_id: string; dispatched_at: Date | null; outcome: string | null }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "dispatched_at",
               "outcome"::text AS "outcome"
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
        throw new ConflictError("the evidence invocation does not own this attempt");
      }
      if (attempt.dispatched_at === null) {
        throw new ConflictError("effect evidence requires a redeemed claim");
      }
      if (attempt.outcome !== null) {
        throw new ConflictError("the attempt is already settled");
      }

      const intents = await tx.$queryRaw<Array<{ invocation_id: string; created_at: Date }>>`
        SELECT "invocation_id"::text AS "invocation_id", "created_at"
        FROM "effect_outbound_intent"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "attempt_number" = ${parsed.attemptNumber}
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const intent = intents[0];
      if (intent === undefined) {
        throw new ConflictError("effect evidence requires a committed outbound intent");
      }
      if (intent.invocation_id !== parsed.invocationId) {
        throw new ConflictError("the outbound intent does not belong to this attempt");
      }

      const observedAt = new Date(parsed.observedAt);
      const now = await readDatabaseNow(tx);
      if (observedAt.getTime() < intent.created_at.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "evidence predates the committed outbound intent",
        );
      }
      if (observedAt.getTime() > now.getTime()) {
        throw new ForbiddenError("effect_denied", "evidence is ahead of the database clock");
      }

      const existing = await tx.effectEvidence.findFirst({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
        },
        select: { evidenceId: true },
      });
      if (existing !== null) {
        throw new ConflictError("effect evidence is already recorded for this attempt");
      }

      const providerReference = parsed.providerReference ?? null;
      const evidenceDigest = effectEvidenceDigest(identity, {
        effectId: parsed.effectId,
        attemptNumber: parsed.attemptNumber,
        invocationId: parsed.invocationId,
        kind: parsed.kind,
        evidenceRef: parsed.evidenceRef,
        providerReference,
        observedAt: observedAt.toISOString(),
      });
      const row = await tx.effectEvidence.create({
        data: {
          evidenceId: randomUUID(),
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          invocationId: parsed.invocationId,
          kind: EFFECT_EVIDENCE_TO_DB[parsed.kind],
          evidenceRef: parsed.evidenceRef,
          evidenceDigest,
          providerReference,
          observedAt,
          recorderRef: parsed.recorderRef,
        },
      });
      return {
        evidenceId: row.evidenceId,
        effectId: row.effectId,
        attemptNumber: row.attemptNumber,
        invocationId: row.invocationId,
        kind: parsed.kind,
        evidenceRef: row.evidenceRef,
        evidenceDigest: row.evidenceDigest,
        providerReference: row.providerReference,
        observedAt: row.observedAt.toISOString(),
        recorderRef: row.recorderRef,
        recordedAt: row.recordedAt.toISOString(),
      };
    });
  }

  /**
   * Commit transaction C: receipt, attempt/effect settlement, one ordered event
   * and the batch cursor/CAS in a single SERIALIZABLE transaction.
   *
   * The receipt is built from the persisted B outbound intent and a durable,
   * host-owned evidence row; the caller supplies no trust flag. A byte-identical
   * retry of an already-committed settlement returns that result with
   * `replayed: true`; any changed receipt, claim or continuation is a conflict.
   * Evidence commits even under a stale policy, but the batch cursor only
   * advances while the effect's original policy binding is still live and the
   * outcome is `accepted` or `confirmed`; `partial`, `failed` and `unknown`
   * never advance the cursor.
   */
  async settleEffectAttempt(
    identity: WorkloadIdentity,
    input: SettleEffectAttemptInput,
  ): Promise<StoredEffectSettlement> {
    const parsed = parseSettleEffectAttempt(input);
    const authority = this.#effectAuthority;
    if (authority === null) {
      throw new PersistenceUnavailableError(
        "no trusted effect authority is configured for this store",
      );
    }

    return this.write("effect settlement", async (tx) => {
      // Same lock order as transactions A and B: run first, then effect,
      // attempt, outbound intent and evidence.
      const runs = await tx.$queryRaw<Array<{ session_id: string }>>`
        SELECT "session_id"::text AS "session_id"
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

      const effects = await tx.$queryRaw<
        Array<{
          run_id: string;
          task_id: string | null;
          proposal_digest: string;
          account_ref: string | null;
          target: string;
          operation: string;
          policy_version: string;
          idempotency_ref: string;
          state: string;
          current_attempt: number;
        }>
      >`
        SELECT "run_id"::text AS "run_id", "task_id"::text AS "task_id",
               "proposal_digest", "account_ref"::text AS "account_ref",
               "target", "operation", "policy_version", "idempotency_ref",
               "state"::text AS "state", "current_attempt"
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
      if (effect.run_id !== parsed.runId || effect.task_id !== parsed.taskId) {
        throw new ForbiddenError(
          "effect_denied",
          "the settlement binding does not match the recorded effect",
        );
      }

      const attempts = await tx.$queryRaw<
        Array<{
          invocation_id: string;
          dispatch_claim_hash: string;
          dispatched_at: Date | null;
          outcome: string | null;
        }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "dispatch_claim_hash",
               "dispatched_at", "outcome"::text AS "outcome"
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
        throw new ConflictError("the attempt invocation does not match the settlement");
      }
      if (attempt.dispatch_claim_hash !== parsed.claimDigest) {
        throw new ConflictError("the settlement claim does not match the recorded attempt");
      }
      if (attempt.dispatched_at === null) {
        throw new ConflictError("the settlement requires a redeemed claim");
      }

      const intents = await tx.$queryRaw<
        Array<{
          invocation_id: string;
          claim_digest: string;
          target: string;
          operation: string;
          idempotency_ref: string | null;
          intent_digest: string;
          created_at: Date;
        }>
      >`
        SELECT "invocation_id"::text AS "invocation_id", "claim_digest",
               "target", "operation", "idempotency_ref", "intent_digest",
               "created_at"
        FROM "effect_outbound_intent"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "attempt_number" = ${parsed.attemptNumber}
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const intent = intents[0];
      if (intent === undefined) {
        throw new ConflictError("the settlement requires a committed outbound intent");
      }
      if (
        intent.invocation_id !== parsed.invocationId ||
        intent.claim_digest !== parsed.claimDigest
      ) {
        throw new ConflictError("the settlement requires a committed outbound intent");
      }
      // Integrity check: the stored intent digest must still describe the row.
      const recomputedIntentDigest = effectOutboundIntentDigest({
        effectId: parsed.effectId,
        invocationId: intent.invocation_id,
        attemptNumber: parsed.attemptNumber,
        claimDigest: intent.claim_digest,
        target: intent.target,
        operation: intent.operation,
        idempotencyRef: intent.idempotency_ref,
        createdAt: intent.created_at.toISOString(),
      });
      if (recomputedIntentDigest !== intent.intent_digest) {
        throw new PersistenceUnavailableError("the committed outbound intent is invalid");
      }

      const evidenceRows = await tx.$queryRaw<
        Array<{
          evidence_id: string;
          invocation_id: string;
          kind: string;
          evidence_ref: string;
          evidence_digest: string;
          provider_reference: string | null;
          observed_at: Date;
        }>
      >`
        SELECT "evidence_id"::text AS "evidence_id",
               "invocation_id"::text AS "invocation_id", "kind"::text AS "kind",
               "evidence_ref", "evidence_digest",
               "provider_reference", "observed_at"
        FROM "effect_evidence"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "attempt_number" = ${parsed.attemptNumber}
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const evidenceRow = evidenceRows[0];
      if (evidenceRow === undefined) {
        throw new ConflictError(
          "settlement requires matching host-owned evidence for this exact attempt",
        );
      }
      if (evidenceRow.invocation_id !== parsed.invocationId) {
        throw new ConflictError("the evidence invocation does not match the settlement");
      }
      const storedKind = String(evidenceRow.kind).toUpperCase();
      const evidenceKind = Object.hasOwn(DB_EFFECT_EVIDENCE_TO_WIRE, storedKind)
        ? DB_EFFECT_EVIDENCE_TO_WIRE[storedKind as DbEffectEvidenceKind]
        : undefined;
      if (evidenceKind === undefined) {
        throw new PersistenceUnavailableError("the stored effect evidence kind is invalid");
      }
      if (!EFFECT_OUTCOME_EVIDENCE[parsed.outcome].includes(evidenceKind)) {
        throw new ConflictError("the stored evidence does not support the requested outcome");
      }

      const receiptDigest = effectSettlementReceiptDigest({
        effectId: parsed.effectId,
        invocationId: parsed.invocationId,
        attemptNumber: parsed.attemptNumber,
        claimDigest: parsed.claimDigest,
        outcome: parsed.outcome,
        evidence: {
          kind: evidenceKind,
          evidenceDigest: evidenceRow.evidence_digest,
          observedAt: evidenceRow.observed_at.toISOString(),
          providerReference: evidenceRow.provider_reference,
        },
        uncertaintyReason: parsed.uncertaintyReason ?? null,
        settledAt: parsed.settledAt,
      });
      const requestDigest = effectSettlementRequestDigest(
        identity,
        parsed,
        {
          target: effect.target,
          operation: effect.operation,
          accountRef: effect.account_ref,
          policyVersion: effect.policy_version,
          idempotencyRef: effect.idempotency_ref,
        },
        receiptDigest,
      );

      const settlements = await tx.$queryRaw<
        Array<{
          settlement_id: string;
          outcome: string;
          evidence_id: string;
          receipt_digest: string;
          request_digest: string;
          event_sequence: number;
          cursor: number;
          settled_at: Date;
          created_at: Date;
        }>
      >`
        SELECT "settlement_id"::text AS "settlement_id", "outcome"::text AS "outcome",
               "evidence_id"::text AS "evidence_id", "receipt_digest",
               "request_digest", "event_sequence", "cursor", "settled_at",
               "created_at"
        FROM "effect_settlement"
        WHERE "effect_id" = ${parsed.effectId}::uuid
          AND "attempt_number" = ${parsed.attemptNumber}
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
      const existing = settlements[0];
      if (existing !== undefined) {
        const storedOutcomeLabel = String(existing.outcome).toUpperCase();
        const storedOutcome = Object.hasOwn(DB_RECEIPT_TO_EFFECT_OUTCOME, storedOutcomeLabel)
          ? DB_RECEIPT_TO_EFFECT_OUTCOME[storedOutcomeLabel as DbReceiptState]
          : undefined;
        if (storedOutcome === undefined) {
          throw new PersistenceUnavailableError("the stored settlement outcome is invalid");
        }
        const storedReceiptDigest = effectSettlementReceiptDigest({
          effectId: parsed.effectId,
          invocationId: parsed.invocationId,
          attemptNumber: parsed.attemptNumber,
          claimDigest: parsed.claimDigest,
          outcome: storedOutcome,
          evidence: {
            kind: evidenceKind,
            evidenceDigest: evidenceRow.evidence_digest,
            observedAt: evidenceRow.observed_at.toISOString(),
            providerReference: evidenceRow.provider_reference,
          },
          uncertaintyReason: parsed.uncertaintyReason ?? null,
          settledAt: existing.settled_at.toISOString(),
        });
        if (
          storedReceiptDigest !== existing.receipt_digest ||
          existing.receipt_digest !== receiptDigest ||
          existing.request_digest !== requestDigest
        ) {
          throw new ConflictError("a different settlement is already recorded for this attempt");
        }
        // A committed settlement is only valid with its exact observation; a
        // missing or re-pointed observation means the journal is inconsistent.
        const observations = await tx.$queryRaw<
          Array<{
            kind: string;
            evidence_digest: string;
            observed_at: Date;
            provider_reference: string | null;
            trusted_executor: boolean;
            uncertainty_reason: string | null;
          }>
        >`
          SELECT "kind"::text AS "kind", "evidence_digest", "observed_at",
                 "provider_reference", "trusted_executor", "uncertainty_reason"
          FROM "effect_observation"
          WHERE "effect_id" = ${parsed.effectId}::uuid
            AND "attempt_number" = ${parsed.attemptNumber}
            AND "owner_id" = ${identity.ownerId}::uuid
            AND "tenant_id" = ${identity.tenantId}::uuid
          FOR UPDATE
        `;
        const observation = observations[0];
        if (observation === undefined) {
          throw new PersistenceUnavailableError(
            "the committed settlement is missing its observation",
          );
        }
        const observationKind = String(observation.kind).toUpperCase();
        if (
          observationKind !== storedKind ||
          observation.evidence_digest !== evidenceRow.evidence_digest ||
          observation.observed_at.getTime() !== evidenceRow.observed_at.getTime() ||
          observation.provider_reference !== evidenceRow.provider_reference ||
          observation.trusted_executor !== true ||
          observation.uncertainty_reason !== (parsed.uncertaintyReason ?? null)
        ) {
          throw new PersistenceUnavailableError(
            "the committed observation does not match the settlement",
          );
        }
        return {
          effectId: parsed.effectId,
          effectState: EFFECT_OUTCOME_EFFECT_STATE[storedOutcome],
          attemptNumber: parsed.attemptNumber,
          invocationId: parsed.invocationId,
          outcome: storedOutcome,
          evidence: {
            kind: evidenceKind,
            evidenceRef: evidenceRow.evidence_ref,
            evidenceDigest: evidenceRow.evidence_digest,
            providerReference: evidenceRow.provider_reference,
            observedAt: evidenceRow.observed_at.toISOString(),
          },
          uncertaintyReason: parsed.uncertaintyReason ?? null,
          settledAt: existing.settled_at.toISOString(),
          receiptDigest: existing.receipt_digest,
          requestDigest: existing.request_digest,
          eventId: parsed.eventId,
          eventSequence: existing.event_sequence,
          cursor: existing.cursor,
          committedAt: existing.created_at.toISOString(),
          replayed: true,
        };
      }

      if (
        String(effect.state).toUpperCase() !== DbEffectState.IN_PROGRESS ||
        effect.current_attempt !== parsed.attemptNumber
      ) {
        throw new ConflictError("effect state conflict");
      }
      if (attempt.outcome !== null) {
        throw new ConflictError("attempt state conflict");
      }

      const settledAt = new Date(parsed.settledAt);
      const now = await readDatabaseNow(tx);
      if (settledAt.getTime() < evidenceRow.observed_at.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "settlement time cannot precede the observed evidence",
        );
      }
      if (settledAt.getTime() > now.getTime()) {
        throw new ForbiddenError("effect_denied", "settlement time is ahead of the database clock");
      }
      if (evidenceRow.observed_at.getTime() > now.getTime()) {
        throw new ForbiddenError("effect_denied", "evidence is ahead of the database clock");
      }
      if (evidenceRow.observed_at.getTime() < intent.created_at.getTime()) {
        throw new ForbiddenError(
          "effect_denied",
          "evidence predates the committed outbound intent",
        );
      }

      let livePolicyVersion: string;
      try {
        const sample = authority.sample();
        if (typeof sample.policyVersion !== "string" || sample.policyVersion.length === 0) {
          throw new PersistenceUnavailableError();
        }
        livePolicyVersion = sample.policyVersion;
      } catch (error) {
        if (error instanceof PersistenceServiceError) {
          throw error;
        }
        throw new PersistenceUnavailableError();
      }
      // A stale policy freezes the cursor but never discards evidence that
      // already occurred: the receipt commits under the original binding.
      const liveAuthority = effect.policy_version === livePolicyVersion;
      const advancesCursor =
        parsed.outcome === "accepted" || parsed.outcome === "confirmed";

      let cursor: number;
      if (liveAuthority && advancesCursor && parsed.continuation !== undefined) {
        cursor = await advanceBatchContinuation(
          tx,
          identity,
          parsed.continuation,
          parsed.runId,
          effect.proposal_digest,
          now,
        );
      } else {
        cursor = await readCommittedBatchCursor(tx, identity, parsed.runId);
      }

      const settledEffectState = EFFECT_OUTCOME_TO_DB_STATE[parsed.outcome];
      const attemptUpdate = await tx.effectAttempt.updateMany({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          invocationId: parsed.invocationId,
          dispatchClaimHash: parsed.claimDigest,
          dispatchedAt: { not: null },
          outcome: null,
        },
        data: {
          outcome: EFFECT_OUTCOME_TO_RECEIPT[parsed.outcome],
          settledAt,
          receiptRef: evidenceRow.evidence_digest,
        },
      });
      if (attemptUpdate.count !== 1) {
        throw new ConflictError("attempt state conflict");
      }

      const effectUpdate = await tx.effect.updateMany({
        where: {
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          state: DbEffectState.IN_PROGRESS,
          currentAttempt: parsed.attemptNumber,
          proposalDigest: effect.proposal_digest,
          policyVersion: effect.policy_version,
        },
        data: { state: settledEffectState },
      });
      if (effectUpdate.count !== 1) {
        throw new ConflictError("effect state conflict");
      }

      // Persist the minimal scoped observation in the same transaction. A
      // rollback after this point (a forced event conflict, for example)
      // leaves no observation behind; an exact replay returns above without
      // writing a second one.
      await tx.effectObservation.create({
        data: {
          observationId: randomUUID(),
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          kind: EFFECT_EVIDENCE_TO_DB[evidenceKind],
          evidenceDigest: evidenceRow.evidence_digest,
          observedAt: evidenceRow.observed_at,
          providerReference: evidenceRow.provider_reference,
          trustedExecutor: true,
          uncertaintyReason: parsed.uncertaintyReason ?? null,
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
          type: EFFECT_SETTLED_EVENT_TYPE,
          schemaVersion: "1",
          occurredAt: now,
          actor: identity.subjectId,
          payloadRef: receiptDigest,
        },
      });

      await tx.effectSettlement.create({
        data: {
          settlementId: randomUUID(),
          effectId: parsed.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          attemptNumber: parsed.attemptNumber,
          invocationId: parsed.invocationId,
          claimDigest: parsed.claimDigest,
          outcome: EFFECT_OUTCOME_TO_RECEIPT[parsed.outcome],
          evidenceId: evidenceRow.evidence_id,
          receiptDigest,
          requestDigest,
          eventSequence,
          cursor,
          settledAt,
        },
      });

      return {
        effectId: parsed.effectId,
        effectState: EFFECT_OUTCOME_EFFECT_STATE[parsed.outcome],
        attemptNumber: parsed.attemptNumber,
        invocationId: parsed.invocationId,
        outcome: parsed.outcome,
        evidence: {
          kind: evidenceKind,
          evidenceRef: evidenceRow.evidence_ref,
          evidenceDigest: evidenceRow.evidence_digest,
          providerReference: evidenceRow.provider_reference,
          observedAt: evidenceRow.observed_at.toISOString(),
        },
        uncertaintyReason: parsed.uncertaintyReason ?? null,
        settledAt: settledAt.toISOString(),
        receiptDigest,
        requestDigest,
        eventId: parsed.eventId,
        eventSequence,
        cursor,
        committedAt: now.toISOString(),
        replayed: false,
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

  // -- distributed coordination (dream_build.md 26.2, 26.5) ---------------

  async registerTask(
    identity: WorkloadIdentity,
    input: RegisterCoordinationTaskInput,
  ): Promise<CoordinationTaskRecord> {
    if (input.definition.ownerId !== identity.ownerId) {
      throw new ForbiddenError(
        "identity_mismatch",
        "definition.ownerId does not match the authenticated identity",
      );
    }
    const row = await this.write("coordination task", (tx) =>
      tx.coordinationTask.create({
        data: {
          taskId: input.definition.taskId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          definition: input.definition as unknown as Prisma.InputJsonValue,
          fence: 0,
          status: "pending",
          createdAt: input.now,
          updatedAt: input.now,
        },
      }),
    );
    return toCoordinationTaskRecord(row, null);
  }

  async getTask(
    identity: WorkloadIdentity,
    taskId: string,
  ): Promise<CoordinationTaskRecord | null> {
    return this.run(async () => {
      const task = await this.#client.coordinationTask.findFirst({
        where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      if (task === null) {
        return null;
      }
      const lease = await this.#client.coordinationLease.findFirst({
        where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        orderBy: { fence: "desc" },
      });
      return toCoordinationTaskRecord(task, lease);
    });
  }

  async listEffects(
    identity: WorkloadIdentity,
    taskId: string,
  ): Promise<readonly CoordinationEffectRecord[]> {
    return this.run(async () => {
      const effects = await this.#client.coordinationEffect.findMany({
        where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        orderBy: [{ authorizedAt: "asc" }, { effectId: "asc" }],
      });
      return effects.map(toCoordinationEffectRecord);
    });
  }

  async claim(
    identity: WorkloadIdentity,
    taskId: string,
    input: ClaimCoordinationTaskInput,
  ): Promise<CoordinationClaimResult> {
    return this.write("coordination claim", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, lease: null };
      }
      let { task, latest, effects } = state;
      if (task.status === "completed" || task.status === "cancelled") {
        return {
          code: "task_not_claimable",
          task: toCoordinationTaskRecord(task, latest),
          lease: null,
        };
      }
      if (latest !== null && latest.state === "active") {
        if (latest.expiresAt > input.now) {
          return {
            code: "duplicate_claim",
            task: toCoordinationTaskRecord(task, latest),
            lease: null,
          };
        }
        const expired = await this.expireCoordinationTask(tx, identity, task, latest, input.now);
        task = expired.task;
        latest = expired.lease;
        effects = await tx.coordinationEffect.findMany({
          where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
          orderBy: [{ authorizedAt: "asc" }, { effectId: "asc" }],
        });
      }
      const definition = parseCoordinationTaskDefinition(task.definition);
      if (
        task.status === "reconciliation_required" ||
        effects.some((effect) => effect.state === "outcome_unknown")
      ) {
        return {
          code: "blocked_unknown_effect",
          task: toCoordinationTaskRecord(task, latest),
          lease: null,
        };
      }
      if (task.status !== "pending") {
        return {
          code: "task_not_claimable",
          task: toCoordinationTaskRecord(task, latest),
          lease: null,
        };
      }
      if (input.now >= definition.deadline) {
        return {
          code: "deadline_exceeded",
          task: toCoordinationTaskRecord(task, latest),
          lease: null,
        };
      }
      const fence = task.fence + 1;
      const expiresAt = Math.min(input.now + input.leaseTtl, definition.deadline);
      const leaseRow = await tx.coordinationLease.create({
        data: {
          leaseId: input.leaseId,
          taskId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          workerId: input.workerId,
          fence,
          state: "active",
          claimedAt: input.now,
          expiresAt,
          createdAt: input.now,
        },
      });
      const updated = await tx.coordinationTask.update({
        where: { taskId },
        data: { fence, status: "leased", updatedAt: input.now },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(updated, leaseRow),
        lease: toCoordinationLeaseView(leaseRow),
      };
    });
  }

  async renew(
    identity: WorkloadIdentity,
    taskId: string,
    input: RenewCoordinationLeaseInput,
  ): Promise<CoordinationLeaseResult> {
    return this.write("coordination renew", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, lease: null };
      }
      let { task, latest } = state;
      const rejected = await this.rejectIfNotLive(
        tx,
        identity,
        task,
        latest,
        { leaseId: input.leaseId, fence: input.fence, now: input.now },
      );
      if (rejected !== null) {
        return {
          code: rejected.code,
          task: toCoordinationTaskRecord(rejected.task, rejected.lease),
          lease: null,
        };
      }
      if (latest === null) {
        return {
          code: "stale_fence",
          task: toCoordinationTaskRecord(task, null),
          lease: null,
        };
      }
      const definition = parseCoordinationTaskDefinition(task.definition);
      if (input.now >= definition.deadline) {
        const expired = await this.expireCoordinationTask(tx, identity, task, latest, input.now);
        return {
          code: "deadline_exceeded",
          task: toCoordinationTaskRecord(expired.task, expired.lease),
          lease: null,
        };
      }
      const expiresAt = Math.min(input.now + input.leaseTtl, definition.deadline);
      const renewed = await tx.coordinationLease.update({
        where: { leaseId: latest.leaseId },
        data: { expiresAt },
      });
      const updated = await tx.coordinationTask.update({
        where: { taskId },
        data: { updatedAt: input.now },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(updated, renewed),
        lease: toCoordinationLeaseView(renewed),
      };
    });
  }

  async authorizeEffect(
    identity: WorkloadIdentity,
    taskId: string,
    input: AuthorizeCoordinationEffectInput,
  ): Promise<CoordinationEffectResult> {
    return this.write("coordination effect authorize", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, effect: null };
      }
      const { task, latest } = state;
      const rejected = await this.rejectIfNotLive(
        tx,
        identity,
        task,
        latest,
        { leaseId: input.leaseId, fence: input.fence, now: input.now },
      );
      if (rejected !== null) {
        return {
          code: rejected.code,
          task: toCoordinationTaskRecord(rejected.task, rejected.lease),
          effect: null,
        };
      }
      const definition = parseCoordinationTaskDefinition(task.definition);
      if (input.now >= definition.deadline) {
        const expired = await this.expireCoordinationTask(tx, identity, task, latest, input.now);
        return {
          code: "deadline_exceeded",
          task: toCoordinationTaskRecord(expired.task, expired.lease),
          effect: null,
        };
      }
      const existing = await tx.coordinationEffect.findFirst({
        where: {
          taskId,
          effectId: input.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      });
      if (existing !== null) {
        return {
          code: "duplicate_effect",
          task: toCoordinationTaskRecord(task, latest),
          effect: null,
        };
      }
      const effect = await tx.coordinationEffect.create({
        data: {
          effectId: input.effectId,
          taskId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          leaseId: input.leaseId,
          fence: input.fence,
          state: "in_flight",
          authorizedAt: input.now,
          createdAt: input.now,
        },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(task, latest),
        effect: toCoordinationEffectRecord(effect),
      };
    });
  }

  async recordEffectOutcome(
    identity: WorkloadIdentity,
    taskId: string,
    input: RecordCoordinationEffectOutcomeInput,
  ): Promise<CoordinationEffectResult> {
    return this.write("coordination effect outcome", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, effect: null };
      }
      const { task, latest } = state;
      const rejected = await this.rejectIfNotLive(
        tx,
        identity,
        task,
        latest,
        { leaseId: input.leaseId, fence: input.fence, now: input.now },
      );
      if (rejected !== null) {
        return {
          code: rejected.code,
          task: toCoordinationTaskRecord(rejected.task, rejected.lease),
          effect: null,
        };
      }
      const effect = await tx.coordinationEffect.findFirst({
        where: {
          taskId,
          effectId: input.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      });
      if (effect === null) {
        return {
          code: "effect_not_found",
          task: toCoordinationTaskRecord(task, latest),
          effect: null,
        };
      }
      if (effect.leaseId !== input.leaseId || effect.fence !== input.fence) {
        return {
          code: "stale_fence",
          task: toCoordinationTaskRecord(task, latest),
          effect: null,
        };
      }
      if (effect.state !== "in_flight") {
        return {
          code: "effect_not_in_flight",
          task: toCoordinationTaskRecord(task, latest),
          effect: toCoordinationEffectRecord(effect),
        };
      }
      const terminal = input.outcome === "succeeded" ? "succeeded" : "failed";
      const updatedEffect = await tx.coordinationEffect.update({
        where: { taskId_effectId: { taskId, effectId: input.effectId } },
        data: { state: terminal, resolvedAt: input.now },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(task, latest),
        effect: toCoordinationEffectRecord(updatedEffect),
      };
    });
  }

  async settle(
    identity: WorkloadIdentity,
    taskId: string,
    input: SettleCoordinationTaskInput,
  ): Promise<CoordinationSettleResult> {
    return this.write("coordination settle", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, unknownEffects: [] };
      }
      const { task, latest, effects } = state;
      const rejected = await this.rejectIfNotLive(
        tx,
        identity,
        task,
        latest,
        { leaseId: input.leaseId, fence: input.fence, now: input.now },
      );
      if (rejected !== null) {
        return {
          code: rejected.code,
          task: toCoordinationTaskRecord(rejected.task, rejected.lease),
          unknownEffects: [],
        };
      }
      if (latest === null) {
        return {
          code: "stale_fence",
          task: toCoordinationTaskRecord(task, null),
          unknownEffects: [],
        };
      }
      const inFlight = effects.filter((effect) => effect.state === "in_flight");
      const unknown: CoordinationEffectRecord[] = [];
      for (const effect of inFlight) {
        const marked = await tx.coordinationEffect.update({
          where: { taskId_effectId: { taskId, effectId: effect.effectId } },
          data: { state: "outcome_unknown" },
        });
        unknown.push(toCoordinationEffectRecord(marked));
      }
      if (inFlight.length > 0) {
        const released = await tx.coordinationLease.update({
          where: { leaseId: latest.leaseId },
          data: { state: "released" },
        });
        const updated = await tx.coordinationTask.update({
          where: { taskId },
          data: { status: "reconciliation_required", updatedAt: input.now },
        });
        return {
          code: "in_flight_effects",
          task: toCoordinationTaskRecord(updated, released),
          unknownEffects: unknown,
        };
      }
      if (effects.some((effect) => effect.state === "outcome_unknown")) {
        return {
          code: "blocked_unknown_effect",
          task: toCoordinationTaskRecord(task, latest),
          unknownEffects: [],
        };
      }
      const released = await tx.coordinationLease.update({
        where: { leaseId: latest.leaseId },
        data: { state: "released" },
      });
      const updated = await tx.coordinationTask.update({
        where: { taskId },
        data: {
          status: "completed",
          resultDigest: input.resultDigest,
          updatedAt: input.now,
        },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(updated, released),
        unknownEffects: [],
      };
    });
  }

  async cancel(
    identity: WorkloadIdentity,
    taskId: string,
    input: CancelCoordinationTaskInput,
  ): Promise<CoordinationCancelResult> {
    return this.write("coordination cancel", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, cancelledLease: null };
      }
      const { task, latest, effects } = state;
      if (task.status === "cancelled") {
        return {
          code: "ok",
          task: toCoordinationTaskRecord(task, latest),
          cancelledLease: null,
        };
      }
      let cancelledLease: CoordinationLeaseRow | null = null;
      if (latest !== null && latest.state === "active") {
        cancelledLease = await tx.coordinationLease.update({
          where: { leaseId: latest.leaseId },
          data: { state: "cancelled" },
        });
      }
      for (const effect of effects) {
        if (effect.state === "in_flight") {
          await tx.coordinationEffect.update({
            where: { taskId_effectId: { taskId, effectId: effect.effectId } },
            data: { state: "outcome_unknown" },
          });
        }
      }
      const updated = await tx.coordinationTask.update({
        where: { taskId },
        data: { status: "cancelled", updatedAt: input.now },
      });
      return {
        code: "ok",
        task: toCoordinationTaskRecord(updated, cancelledLease ?? latest),
        cancelledLease:
          cancelledLease === null ? null : toCoordinationLeaseView(cancelledLease),
      };
    });
  }

  async expire(
    identity: WorkloadIdentity,
    input: ExpireCoordinationInput,
  ): Promise<CoordinationExpireResult> {
    return this.write("coordination expire", async (tx) => {
      const candidates = await tx.coordinationLease.findMany({
        where: {
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          state: "active",
          expiresAt: { lte: input.now },
        },
        orderBy: [{ taskId: "asc" }, { fence: "desc" }],
      });
      const seenTasks = new Set<string>();
      const expiredLeases: ReturnType<typeof toCoordinationLeaseView>[] = [];
      const unknownEffects: CoordinationEffectRecord[] = [];
      const tasks: CoordinationTaskRecord[] = [];
      for (const candidate of candidates) {
        if (seenTasks.has(candidate.taskId)) {
          continue;
        }
        seenTasks.add(candidate.taskId);
        // Lock the task row before re-validating and expiring, matching every
        // other coordination CAS transaction.
        await tx.$queryRaw`
          SELECT "task_id" FROM "coordination_task"
          WHERE "task_id" = ${candidate.taskId}::uuid
            AND "owner_id" = ${identity.ownerId}::uuid
            AND "tenant_id" = ${identity.tenantId}::uuid
          FOR UPDATE
        `;
        const state = await this.coordinationState(tx, identity, candidate.taskId, false);
        if (state === null || state.latest === null) {
          continue;
        }
        const current = state.latest;
        if (current.state !== "active" || current.expiresAt > input.now) {
          continue;
        }
        const expired = await this.expireCoordinationTask(
          tx,
          identity,
          state.task,
          current,
          input.now,
        );
        if (expired.lease === null) {
          continue;
        }
        expiredLeases.push(toCoordinationLeaseView(expired.lease));
        for (const effect of expired.unknown) {
          unknownEffects.push(toCoordinationEffectRecord(effect));
        }
        tasks.push(toCoordinationTaskRecord(expired.task, expired.lease));
      }
      return { expiredLeases, unknownEffects, tasks };
    });
  }

  async reconcileEffect(
    identity: WorkloadIdentity,
    taskId: string,
    input: ReconcileCoordinationEffectInput,
  ): Promise<CoordinationReconcileResult> {
    return this.write("coordination reconcile", async (tx) => {
      const state = await this.coordinationState(tx, identity, taskId, true);
      if (state === null) {
        return { code: "task_not_found", task: null, effect: null };
      }
      const { task, latest } = state;
      const effect = await tx.coordinationEffect.findFirst({
        where: {
          taskId,
          effectId: input.effectId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
        },
      });
      if (effect === null) {
        return {
          code: "effect_not_found",
          task: toCoordinationTaskRecord(task, latest),
          effect: null,
        };
      }
      if (effect.state !== "outcome_unknown") {
        return {
          code: "effect_not_unknown",
          task: toCoordinationTaskRecord(task, latest),
          effect: toCoordinationEffectRecord(effect),
        };
      }
      const updatedEffect = await tx.coordinationEffect.update({
        where: { taskId_effectId: { taskId, effectId: input.effectId } },
        data: { state: input.resolution, resolvedAt: input.now },
      });
      let updatedTask = task;
      if (task.status === "reconciliation_required") {
        const remaining = await tx.coordinationEffect.count({
          where: {
            taskId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            state: "outcome_unknown",
          },
        });
        if (remaining === 0) {
          updatedTask = await tx.coordinationTask.update({
            where: { taskId },
            data: { status: "pending", updatedAt: input.now },
          });
        }
      }
      return {
        code: "ok",
        task: toCoordinationTaskRecord(updatedTask, latest),
        effect: toCoordinationEffectRecord(updatedEffect),
      };
    });
  }

  private async coordinationState(
    tx: Transaction,
    identity: WorkloadIdentity,
    taskId: string,
    lock: boolean,
  ): Promise<{
    task: CoordinationTaskRow;
    latest: CoordinationLeaseRow | null;
    effects: CoordinationEffectRow[];
  } | null> {
    if (lock) {
      await tx.$queryRaw`
        SELECT "task_id" FROM "coordination_task"
        WHERE "task_id" = ${taskId}::uuid
          AND "owner_id" = ${identity.ownerId}::uuid
          AND "tenant_id" = ${identity.tenantId}::uuid
        FOR UPDATE
      `;
    }
    const task = await tx.coordinationTask.findFirst({
      where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
    });
    if (task === null) {
      return null;
    }
    const leases = await tx.coordinationLease.findMany({
      where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      orderBy: { fence: "asc" },
    });
    const effects = await tx.coordinationEffect.findMany({
      where: { taskId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      orderBy: [{ authorizedAt: "asc" }, { effectId: "asc" }],
    });
    return {
      task,
      latest: leases.length === 0 ? null : leases[leases.length - 1]!,
      effects,
    };
  }

  private async rejectIfNotLive(
    tx: Transaction,
    identity: WorkloadIdentity,
    task: CoordinationTaskRow,
    latest: CoordinationLeaseRow | null,
    presented: { leaseId: string; fence: number; now: number },
  ): Promise<{
    code: CoordinationCode;
    task: CoordinationTaskRow;
    lease: CoordinationLeaseRow | null;
  } | null> {
    if (task.status === "cancelled") {
      return { code: "task_cancelled", task, lease: latest };
    }
    if (task.status === "completed") {
      return { code: "task_not_claimable", task, lease: latest };
    }
    if (task.fence !== presented.fence || latest === null || latest.leaseId !== presented.leaseId) {
      return { code: "stale_fence", task, lease: latest };
    }
    if (latest.state === "expired") {
      return { code: "lease_expired", task, lease: latest };
    }
    if (latest.state !== "active") {
      return { code: "stale_fence", task, lease: latest };
    }
    if (presented.now >= latest.expiresAt) {
      const expired = await this.expireCoordinationTask(
        tx,
        identity,
        task,
        latest,
        presented.now,
      );
      return { code: "lease_expired", task: expired.task, lease: expired.lease };
    }
    if (task.status !== "leased") {
      return { code: "stale_fence", task, lease: latest };
    }
    return null;
  }

  private async expireCoordinationTask(
    tx: Transaction,
    identity: WorkloadIdentity,
    task: CoordinationTaskRow,
    lease: CoordinationLeaseRow | null,
    now: number,
  ): Promise<{
    task: CoordinationTaskRow;
    lease: CoordinationLeaseRow | null;
    unknown: CoordinationEffectRow[];
  }> {
    if (lease === null || lease.state !== "active") {
      return { task, lease, unknown: [] };
    }
    const expiredLease = await tx.coordinationLease.update({
      where: { leaseId: lease.leaseId },
      data: { state: "expired" },
    });
    const inFlight = await tx.coordinationEffect.findMany({
      where: {
        taskId: task.taskId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        state: "in_flight",
      },
      orderBy: [{ authorizedAt: "asc" }, { effectId: "asc" }],
    });
    const unknown: CoordinationEffectRow[] = [];
    for (const effect of inFlight) {
      const marked = await tx.coordinationEffect.update({
        where: { taskId_effectId: { taskId: task.taskId, effectId: effect.effectId } },
        data: { state: "outcome_unknown" },
      });
      unknown.push(marked);
    }
    const remainingUnknown = await tx.coordinationEffect.count({
      where: {
        taskId: task.taskId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        state: "outcome_unknown",
      },
    });
    const status: CoordinationTaskStatus =
      remainingUnknown > 0 ? "reconciliation_required" : "pending";
    const updatedTask = await tx.coordinationTask.update({
      where: { taskId: task.taskId },
      data: { status, updatedAt: now },
    });
    return { task: updatedTask, lease: expiredLease, unknown };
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

interface CoordinationTaskRow {
  taskId: string;
  ownerId: string;
  tenantId: string;
  definition: Prisma.JsonValue;
  fence: number;
  status: string;
  resultDigest: string | null;
  createdAt: number;
  updatedAt: number;
}

interface CoordinationLeaseRow {
  leaseId: string;
  taskId: string;
  ownerId: string;
  tenantId: string;
  workerId: string;
  fence: number;
  state: string;
  claimedAt: number;
  expiresAt: number;
  createdAt: number;
}

interface CoordinationEffectRow {
  effectId: string;
  taskId: string;
  ownerId: string;
  tenantId: string;
  leaseId: string;
  fence: number;
  state: string;
  authorizedAt: number;
  resolvedAt: number | null;
  createdAt: number;
}

function toCoordinationLeaseView(row: CoordinationLeaseRow): CoordinationLeaseView {
  return {
    leaseId: row.leaseId,
    taskId: row.taskId,
    workerId: row.workerId,
    fence: row.fence,
    state: row.state as CoordinationLeaseState,
    claimedAt: row.claimedAt,
    expiresAt: row.expiresAt,
  };
}

function toCoordinationEffectRecord(row: CoordinationEffectRow): CoordinationEffectRecord {
  return {
    effectId: row.effectId,
    taskId: row.taskId,
    leaseId: row.leaseId,
    fence: row.fence,
    state: row.state as CoordinationEffectRecord["state"],
    authorizedAt: row.authorizedAt,
    resolvedAt: row.resolvedAt,
  };
}

function toCoordinationTaskRecord(
  row: CoordinationTaskRow,
  latest: CoordinationLeaseRow | null,
): CoordinationTaskRecord {
  const definition: CoordinationTaskDefinition = parseCoordinationTaskDefinition(row.definition);
  return {
    taskId: row.taskId,
    definition,
    fence: row.fence,
    status: row.status as CoordinationTaskStatus,
    lease: latest === null ? null : toCoordinationLeaseView(latest),
    resultDigest: row.resultDigest,
    createdAt: row.createdAt,
    updatedAt: row.updatedAt,
  };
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

/** Read the committed batch position for a run without changing it. */
async function readCommittedBatchCursor(
  tx: Transaction,
  identity: WorkloadIdentity,
  runId: string,
): Promise<number> {
  const rows = await tx.$queryRaw<Array<{ next_position: number }>>`
    SELECT "next_position"
    FROM "batch_continuation"
    WHERE "run_id" = ${runId}::uuid
      AND "owner_id" = ${identity.ownerId}::uuid
      AND "tenant_id" = ${identity.tenantId}::uuid
  `;
  if (rows.length > 1) {
    throw new PersistenceUnavailableError("ambiguous batch continuation for this run");
  }
  return rows[0]?.next_position ?? 0;
}

function storedProposalDigests(value: Prisma.JsonValue): readonly string[] | null {
  const decoded = typeof value === "string" ? (JSON.parse(value) as unknown) : value;
  if (!Array.isArray(decoded)) {
    return null;
  }
  return decoded.every((item) => typeof item === "string") ? (decoded as string[]) : null;
}

/**
 * Consume exactly one batch slot bound to the settled effect's proposal.
 *
 * The cursor may move only from its committed position to the next one, and the
 * proposal digest recorded at the prior position must equal the proposal digest
 * of the effect actually settled. A jump, a repeated position, a different
 * batch or a digest for a different proposal is a typed conflict.
 */
async function advanceBatchContinuation(
  tx: Transaction,
  identity: WorkloadIdentity,
  continuation: EffectBatchContinuationInput,
  effectRunId: string,
  settledProposalDigest: string,
  now: Date,
): Promise<number> {
  if (continuation.runId !== effectRunId) {
    throw new ForbiddenError(
      "effect_denied",
      "the batch continuation belongs to a different run",
    );
  }
  const rows = await tx.$queryRaw<
    Array<{
      continuation_id: string;
      response_digest: string;
      proposal_list: Prisma.JsonValue;
      next_position: number;
    }>
  >`
    SELECT "continuation_id"::text AS "continuation_id", "response_digest",
           "proposal_list", "next_position"
    FROM "batch_continuation"
    WHERE "run_id" = ${continuation.runId}::uuid
      AND "owner_id" = ${identity.ownerId}::uuid
      AND "tenant_id" = ${identity.tenantId}::uuid
    FOR UPDATE
  `;
  if (rows.length > 1) {
    throw new PersistenceUnavailableError("ambiguous batch continuation for this run");
  }
  const prior = rows[0];
  let priorPosition = 0;
  if (prior !== undefined) {
    if (prior.response_digest !== continuation.responseDigest) {
      throw new ConflictError("the batch continuation does not match the recorded batch");
    }
    const storedDigests = storedProposalDigests(prior.proposal_list);
    if (
      storedDigests === null ||
      storedDigests.length !== continuation.proposalDigests.length ||
      storedDigests.some((digest, index) => digest !== continuation.proposalDigests[index])
    ) {
      throw new ConflictError("the batch continuation does not match the recorded batch");
    }
    priorPosition = prior.next_position;
  }
  if (continuation.nextPosition !== priorPosition + 1) {
    throw new ConflictError("the batch cursor must advance exactly one slot");
  }
  if (priorPosition >= continuation.proposalDigests.length) {
    throw new ConflictError("the batch cursor position is not recorded in the batch");
  }
  if (continuation.proposalDigests[priorPosition] !== settledProposalDigest) {
    throw new ConflictError("the batch slot does not match the settled effect");
  }

  const pendingApproval = continuation.pendingApprovalId ?? null;
  if (prior === undefined) {
    await tx.batchContinuation.create({
      data: {
        continuationId: randomUUID(),
        runId: continuation.runId,
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        responseDigest: continuation.responseDigest,
        proposalList: [...continuation.proposalDigests],
        nextPosition: continuation.nextPosition,
        pendingApproval,
        updatedAt: now,
      },
    });
    return continuation.nextPosition;
  }

  const updated = await tx.batchContinuation.updateMany({
    where: {
      continuationId: prior.continuation_id,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      responseDigest: continuation.responseDigest,
      nextPosition: priorPosition,
    },
    data: {
      proposalList: [...continuation.proposalDigests],
      nextPosition: continuation.nextPosition,
      pendingApproval,
      updatedAt: now,
    },
  });
  if (updated.count !== 1) {
    throw new ConflictError("the batch cursor is stale");
  }
  return continuation.nextPosition;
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
