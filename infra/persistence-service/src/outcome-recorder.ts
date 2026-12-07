/**
 * Host-owned trusted outcome recorder.
 *
 * This is the *only* seam that can establish confirmed success for a tool
 * execution. It is deliberately not reachable from the outcome HTTP route: the
 * host process constructs it with its own database client and passes the
 * already-verified owner/tenant scope, execution, linked TOOL invocation and a
 * bounded evidence reference. The recorder validates the scoped rows itself,
 * derives the canonical evidence digest, and writes one write-once
 * `execution_evidence` row.
 *
 * Settlement then independently re-reads that durable row, revalidates the
 * scope/execution/invocation/ref/state binding and only then CASes the execution
 * to SUCCEEDED. `accepted`, `partial`, `failed` and `unknown` evidence rows do
 * not authorize success. No raw payload, callback or provider call happens in
 * this module or inside the settlement transaction.
 */

import { randomUUID } from "node:crypto";

import type { PrismaClient } from "../prisma/generated/client.js";
import { ReceiptState as DbReceiptState } from "../prisma/generated/enums.js";
import type {
  RecordConfirmedExecutionEvidenceInput,
  StoredExecutionEvidence,
  WorkloadIdentity,
} from "./contracts.js";
import {
  executionEvidenceDigest,
  requireRecorderRef,
  requireUuid,
  isEvidenceRef,
} from "./contracts.js";
import {
  ConflictError,
  NotFoundError,
  PersistenceServiceError,
  PersistenceUnavailableError,
  ValidationError,
} from "./errors.js";

/** Validate the recorder payload before any database access. */
function parseConfirmedEvidence(
  input: RecordConfirmedExecutionEvidenceInput,
): RecordConfirmedExecutionEvidenceInput {
  const executionId = requireUuid(input.executionId, "executionId");
  const invocationId = requireUuid(input.invocationId, "invocationId");
  if (!isEvidenceRef(input.evidenceRef)) {
    throw new ValidationError("evidenceRef must be a bounded scheme-prefixed reference");
  }
  return {
    executionId,
    invocationId,
    evidenceRef: input.evidenceRef,
    recorderRef: requireRecorderRef(input.recorderRef, "recorderRef"),
  };
}

/**
 * Record one independently validated, confirmed outcome for an exact
 * owner/tenant tool execution. Absent and foreign are the same not-found error;
 * a non-TOOL invocation, a mismatched invocation, a non-dispatched execution
 * and an execution that already has evidence all conflict without writing.
 */
export class TrustedOutcomeRecorder {
  readonly #client: PrismaClient;

  constructor(client: PrismaClient) {
    this.#client = client;
  }

  async recordConfirmedEvidence(
    identity: WorkloadIdentity,
    input: RecordConfirmedExecutionEvidenceInput,
  ): Promise<StoredExecutionEvidence> {
    const parsed = parseConfirmedEvidence(input);
    try {
      return await this.#client.$transaction(async (tx) => {
        const executions = await tx.$queryRaw<
          Array<{ invocation_id: string; status: string }>
        >`
          SELECT "invocation_id"::text AS "invocation_id", "status"::text AS "status"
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
        if (execution.invocation_id !== parsed.invocationId) {
          throw new ConflictError("the evidence invocation does not own this execution");
        }
        if (execution.status !== "DISPATCHED") {
          throw new ConflictError(
            `a tool execution in state ${execution.status} cannot receive new evidence`,
          );
        }

        const invocation = await tx.invocation.findFirst({
          where: {
            invocationId: parsed.invocationId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
          },
          select: { kind: true },
        });
        if (invocation === null) {
          throw new ConflictError("the linked invocation is missing from this scope");
        }
        if (invocation.kind !== "TOOL") {
          throw new ConflictError("trusted evidence requires a tool invocation");
        }

        const evidenceDigest = executionEvidenceDigest(identity, {
          executionId: parsed.executionId,
          invocationId: parsed.invocationId,
          evidenceRef: parsed.evidenceRef,
          state: "confirmed",
        });
        const row = await tx.executionEvidence.create({
          data: {
            evidenceId: randomUUID(),
            executionId: parsed.executionId,
            invocationId: parsed.invocationId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
            evidenceRef: parsed.evidenceRef,
            evidenceDigest,
            state: DbReceiptState.CONFIRMED,
            recorderRef: parsed.recorderRef,
          },
        });
        return {
          evidenceId: row.evidenceId,
          executionId: row.executionId,
          invocationId: row.invocationId,
          evidenceRef: row.evidenceRef,
          evidenceDigest: row.evidenceDigest,
          state: "confirmed" as const,
          recorderRef: row.recorderRef,
          recordedAt: row.recordedAt.toISOString(),
        };
      });
    } catch (error) {
      if (error instanceof PersistenceServiceError) {
        throw error;
      }
      const code =
        typeof error === "object" && error !== null && "code" in error
          ? (error as { code?: unknown }).code
          : undefined;
      if (code === "P2002") {
        throw new ConflictError("confirmed evidence already exists for this execution");
      }
      if (code === "P2003") {
        throw new ConflictError("the execution owner scope is not provisioned");
      }
      throw new PersistenceUnavailableError();
    }
  }
}
