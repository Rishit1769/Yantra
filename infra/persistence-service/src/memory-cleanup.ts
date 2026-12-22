/**
 * Private bounded PostgreSQL cleanup writer for one exact already-revoked
 * protected memory record (dream_build.md 12.7, 14.3-14.5).
 *
 * A cleanup transaction erases only the derived rows that belong to one
 * record/scope tuple: that record's derived lexical index entries and the
 * directly linked retention/expiry evidence rows (both are child rows of
 * `memory_record` in the current schema). It never deletes or mutates the
 * record metadata, the protected payload locator, the append-only
 * `memory_revocation` tombstone ledger or the scope `memory_index_epoch` row.
 *
 * Trust boundaries:
 *  - identity is the verified workload identity carrying `memory:write`;
 *    owner and tenant are exact and never taken from the admitted request;
 *  - the caller supplies only `memoryId` and an idempotency `requestRef`. It
 *    cannot name a scope, tombstone identity, epoch, reason, locator or
 *    content;
 *  - `MemoryCleanupAuthority` is the host-owned cleanup-policy port. It must
 *    echo the exact record, verified scope, exact current record tombstone
 *    (`revocationId` and `revokedEpoch`) and admitted request reference, so a
 *    grant cannot be re-pointed at another record, scope, tombstone or request;
 *  - inside one serializable transaction the cleaner locks the exact scope
 *    epoch row in the same order as the revocation writer, samples the database
 *    clock, consults the live authority, verifies the exact current permanent
 *    record tombstone and record metadata, deletes only this record's derived
 *    rows and then independently verifies the postcondition before committing.
 *
 * Idempotency is state-based: no migration or receipt table is introduced, so
 * a repeated call deletes nothing and returns the same bounded tombstone
 * evidence with `replay: true`. A missing/foreign/mis-pointed grant, a missing
 * tombstone, a non-revoked record or a failed postcondition fails closed and
 * rolls back every delete. Future stale or new publication for the removed
 * record is still denied by the preserved permanent tombstone and epoch fence;
 * this transaction does not schedule or perform physical disk erasure, touch
 * external protected storage or clean any other record or scope.
 *
 * The module is deliberately not exported from `index.ts`. There is no route,
 * no capability and no migration change in this unit.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import { isEvidenceRef, isUuid, type WorkloadIdentity } from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
  PersistenceUnavailableError,
  ValidationError,
} from "./errors.js";

/** PostgreSQL `integer` upper bound for an epoch assertion. */
const MAX_INT32 = 2_147_483_647;
const MAX_WRITE_ATTEMPTS = 3;

/** One already-admitted cleanup request: exact target and idempotency ref. */
export interface AdmittedMemoryCleanup {
  readonly memoryId: string;
  /** Host-visible idempotency/correlation reference for this cleanup request. */
  readonly requestRef: string;
}

/**
 * Host-owned cleanup-policy grant for the exact admitted request.
 *
 * It must echo the exact record, verified scope, exact current record tombstone
 * identity/epoch and admitted request reference it decided under.
 */
export interface MemoryCleanupGrant {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly revocationId: string;
  readonly revokedEpoch: number;
  readonly requestRef: string;
}

export interface MemoryCleanupAuthority {
  authorizeCleanup(
    identity: WorkloadIdentity,
    request: AdmittedMemoryCleanup,
  ): Promise<MemoryCleanupGrant | null>;
}

/** Minimal bounded deletion evidence; never content, locator or policy text. */
export interface CleanedMemoryRecord {
  readonly memoryId: string;
  readonly revocationId: string;
  readonly revokedEpoch: number;
  readonly epoch: number;
  readonly revokedAt: string;
  readonly deletedIndexEntries: number;
  readonly deletedRetentionEvidence: number;
  readonly replay: boolean;
}

export interface PostgresMemoryCleanupOptions {
  readonly client: PrismaClient;
  readonly authority: MemoryCleanupAuthority;
}

interface Scope {
  readonly ownerId: string;
  readonly tenantId: string;
}

interface NormalizedCleanup {
  readonly memoryId: string;
  readonly requestRef: string;
}

interface NormalizedGrant {
  readonly revocationId: string;
  readonly revokedEpoch: number;
}

function unverifiable(): never {
  throw new PersistenceUnavailableError(
    "protected memory cleanup returned an unverifiable result",
  );
}

function denied(): never {
  throw new ForbiddenError("forbidden", "protected memory cleanup is not authorized");
}

function assertScope(identity: WorkloadIdentity): Scope {
  if (
    typeof identity !== "object" ||
    identity === null ||
    typeof identity.ownerId !== "string" ||
    typeof identity.tenantId !== "string" ||
    !isUuid(identity.ownerId) ||
    !isUuid(identity.tenantId)
  ) {
    throw new ValidationError("protected memory cleanup scope is not verifiable");
  }
  if (!Array.isArray(identity.scopes) || !identity.scopes.includes("memory:write")) {
    throw new ForbiddenError("forbidden", "protected memory cleanup requires memory:write");
  }
  return { ownerId: identity.ownerId, tenantId: identity.tenantId };
}

/**
 * Validate the admitted cleanup request defensively and reject any
 * caller-installed trust field (scope, tombstone id, epoch, epoch evidence).
 */
function normalizeCleanup(input: AdmittedMemoryCleanup): NormalizedCleanup {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("admitted memory cleanup is required");
  }
  const allowed = new Set(["memoryId", "requestRef"]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the admitted memory cleanup carries an unsupported field");
    }
  }
  const { memoryId, requestRef } = input;
  if (!isUuid(memoryId)) {
    throw new ValidationError("memoryId must be a UUID");
  }
  if (typeof requestRef !== "string" || !isEvidenceRef(requestRef)) {
    throw new ValidationError("requestRef must be a bounded opaque reference");
  }
  return { memoryId, requestRef };
}

/**
 * Validate the host grant and bind it to the exact record, scope, admitted
 * request and a bounded tombstone identity/epoch. A null grant is a denial; a
 * malformed or mis-pointed grant is an integrity failure.
 */
function normalizeGrant(
  grant: MemoryCleanupGrant | null,
  request: NormalizedCleanup,
  scope: Scope,
): NormalizedGrant {
  if (grant === null || typeof grant !== "object") {
    return denied();
  }
  const { memoryId, ownerId, tenantId, revocationId, revokedEpoch, requestRef } = grant;
  if (
    memoryId !== request.memoryId ||
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId ||
    requestRef !== request.requestRef
  ) {
    return unverifiable();
  }
  if (
    !isUuid(revocationId) ||
    !Number.isSafeInteger(revokedEpoch) ||
    revokedEpoch < 0 ||
    revokedEpoch > MAX_INT32
  ) {
    return unverifiable();
  }
  return { revocationId, revokedEpoch };
}

function prismaCode(error: unknown): string | undefined {
  if (error instanceof Error && error.name === "DriverAdapterError") {
    const cause: unknown = error.cause;
    if (
      typeof cause === "object" &&
      cause !== null &&
      "kind" in cause &&
      cause.kind === "TransactionWriteConflict"
    ) {
      return "P2034";
    }
  }
  if (error instanceof Prisma.PrismaClientKnownRequestError) {
    if (error.code === "P2010") {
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

function isServiceError(error: unknown): boolean {
  return (
    typeof error === "object" &&
    error !== null &&
    typeof (error as { status?: unknown }).status === "number" &&
    typeof (error as { code?: unknown }).code === "string"
  );
}

function mapWriteError(error: unknown): PersistenceUnavailableError | ConflictError {
  switch (prismaCode(error)) {
    case "P2002":
    case "P2003":
      return new ConflictError("the memory cleanup conflicts with committed state");
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError("protected memory cleanup is unavailable");
  }
}

interface TombstoneRow {
  readonly revocationId: string;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string | null;
  readonly revokedAt: Date;
}

interface PostconditionRow {
  readonly indexEntries: number;
  readonly retentionEvidence: number;
  readonly tombstones: number;
  readonly records: number;
  readonly epoch: number;
  readonly tombstoneId: string | null;
  readonly tombstoneEpoch: number | null;
  readonly tombstoneReason: string | null;
  readonly tombstoneRequestRef: string | null;
  readonly tombstoneRevokedAt: Date | null;
}

/**
 * Delete one already-revoked record's derived lexical/retention rows in one
 * bounded serializable transaction and return idempotent deletion evidence.
 *
 * Retries are bounded and only for serialization conflicts, so concurrent
 * cleanups converge without deleting any other row.
 */
export class PostgresMemoryCleanup {
  readonly #client: PrismaClient;
  readonly #authority: MemoryCleanupAuthority;

  constructor(options: PostgresMemoryCleanupOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.authority !== "object" ||
      options.authority === null ||
      typeof options.authority.authorizeCleanup !== "function"
    ) {
      throw new ValidationError("protected memory cleanup is not configured");
    }
    this.#client = options.client;
    this.#authority = options.authority;
  }

  async cleanupMemoryRecord(
    identity: WorkloadIdentity,
    input: AdmittedMemoryCleanup,
  ): Promise<CleanedMemoryRecord> {
    const scope = assertScope(identity);
    const request = normalizeCleanup(input);
    return this.#cleanup(identity, scope, request);
  }

  async #cleanup(
    identity: WorkloadIdentity,
    scope: Scope,
    request: NormalizedCleanup,
  ): Promise<CleanedMemoryRecord> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(
          async (tx) => this.#cleanupOnce(tx, identity, scope, request),
          { isolationLevel: Prisma.TransactionIsolationLevel.Serializable },
        );
      } catch (error) {
        if (isServiceError(error)) {
          throw error;
        }
        attempt += 1;
        const code = prismaCode(error);
        const retryable = code === "P2034" || code === "P2002" || code === "P2003";
        if (!retryable || attempt >= MAX_WRITE_ATTEMPTS) {
          throw mapWriteError(error);
        }
        await new Promise((resolve) => setTimeout(resolve, 5 * attempt));
      }
    }
  }

  async #cleanupOnce(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    request: NormalizedCleanup,
  ): Promise<CleanedMemoryRecord> {
    // Same lock order as the revocation writer: lock the exact scope epoch row
    // and sample the database clock before any authority decision or mutation.
    const locked = await tx.$queryRaw<Array<{ epoch: number; at: Date }>>(Prisma.sql`
      WITH "scope" AS (
        SELECT "epoch" FROM "memory_index_epoch"
         WHERE "owner_id" = ${scope.ownerId}::uuid
           AND "tenant_id" = ${scope.tenantId}::uuid
         FOR UPDATE
      )
      SELECT s."epoch", clock_timestamp() AS "at" FROM "scope" s
    `);
    if (!Array.isArray(locked) || locked.length !== 1) {
      throw new PersistenceUnavailableError("protected memory cleanup is not provisioned");
    }
    const epochRow = locked[0];
    if (
      epochRow === undefined ||
      !Number.isSafeInteger(epochRow.epoch) ||
      epochRow.epoch < 0 ||
      !(epochRow.at instanceof Date) ||
      !Number.isFinite(epochRow.at.getTime())
    ) {
      throw new PersistenceUnavailableError(
        "protected memory cleanup returned an unverifiable result",
      );
    }
    const epoch = epochRow.epoch;

    const grant = await this.#callAuthority(() =>
      this.#authority.authorizeCleanup(identity, request),
    );
    const authorized = normalizeGrant(grant, request, scope);

    // The record must still exist in the exact verified scope; cleanup never
    // deletes record metadata or the protected payload locator.
    const record = await tx.memoryRecord.findFirst({
      where: {
        memoryId: request.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
      },
      select: { memoryId: true },
    });
    if (record === null) {
      throw new ForbiddenError(
        "forbidden",
        "protected memory cleanup requires an existing revoked record",
      );
    }

    // Verify the exact current permanent record tombstone. A record without a
    // record-scoped tombstone is never cleanup-eligible.
    const tombstone = await tx.memoryRevocation.findFirst({
      where: {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: request.memoryId,
      },
      orderBy: [{ revokedAt: "desc" }, { sourceEpoch: "desc" }],
      select: {
        revocationId: true,
        sourceEpoch: true,
        reason: true,
        requestRef: true,
        revokedAt: true,
      },
    });
    if (tombstone === null) {
      throw new ForbiddenError(
        "forbidden",
        "protected memory cleanup requires an existing permanent record tombstone",
      );
    }
    if (
      !isUuid(tombstone.revocationId) ||
      !Number.isSafeInteger(tombstone.sourceEpoch) ||
      tombstone.sourceEpoch < 0 ||
      typeof tombstone.reason !== "string" ||
      (tombstone.requestRef !== null && typeof tombstone.requestRef !== "string") ||
      !(tombstone.revokedAt instanceof Date) ||
      !Number.isFinite(tombstone.revokedAt.getTime()) ||
      tombstone.sourceEpoch > epoch ||
      tombstone.revocationId !== authorized.revocationId ||
      tombstone.sourceEpoch !== authorized.revokedEpoch
    ) {
      return unverifiable();
    }
    const preserved = tombstone;

    // Delete only this exact record's directly linked derived rows in the
    // verified scope. Record metadata, tombstones, epoch and every other record
    // (including foreign scopes) are untouched.
    const deletedIndex = await tx.memoryIndexEntry.deleteMany({
      where: {
        memoryId: request.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
      },
    });
    const deletedEvidence = await tx.memoryRetentionEvidence.deleteMany({
      where: {
        memoryId: request.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
      },
    });
    if (
      !Number.isSafeInteger(deletedIndex.count) ||
      deletedIndex.count < 0 ||
      !Number.isSafeInteger(deletedEvidence.count) ||
      deletedEvidence.count < 0
    ) {
      return unverifiable();
    }

    // Independently verify the postcondition with a fresh database read before
    // commit: no derived rows remain for this exact record/scope, the exact
    // tombstone is preserved unchanged, the record metadata still exists and
    // the scope epoch was not advanced.
    const verified = await tx.$queryRaw<PostconditionRow[]>(Prisma.sql`
      SELECT
        (SELECT count(*) FROM "memory_index_entry"
          WHERE "memory_id" = ${request.memoryId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid)::int AS "indexEntries",
        (SELECT count(*) FROM "memory_retention_evidence"
          WHERE "memory_id" = ${request.memoryId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid)::int AS "retentionEvidence",
        (SELECT count(*) FROM "memory_revocation"
          WHERE "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid)::int AS "tombstones",
        (SELECT count(*) FROM "memory_record"
          WHERE "memory_id" = ${request.memoryId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid)::int AS "records",
        (SELECT "epoch" FROM "memory_index_epoch"
          WHERE "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid)::int AS "epoch",
        (SELECT "revocation_id" FROM "memory_revocation"
          WHERE "revocation_id" = ${authorized.revocationId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid
            AND "source_epoch" = ${authorized.revokedEpoch}::int
          LIMIT 1) AS "tombstoneId",
        (SELECT "source_epoch" FROM "memory_revocation"
          WHERE "revocation_id" = ${authorized.revocationId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid
          LIMIT 1)::int AS "tombstoneEpoch",
        (SELECT "reason" FROM "memory_revocation"
          WHERE "revocation_id" = ${authorized.revocationId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid
          LIMIT 1) AS "tombstoneReason",
        (SELECT "request_ref" FROM "memory_revocation"
          WHERE "revocation_id" = ${authorized.revocationId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid
          LIMIT 1) AS "tombstoneRequestRef",
        (SELECT "revoked_at" FROM "memory_revocation"
          WHERE "revocation_id" = ${authorized.revocationId}::uuid
            AND "owner_id" = ${scope.ownerId}::uuid
            AND "tenant_id" = ${scope.tenantId}::uuid
            AND "memory_id" = ${request.memoryId}::uuid
          LIMIT 1) AS "tombstoneRevokedAt"
    `);
    if (!Array.isArray(verified) || verified.length !== 1) {
      return unverifiable();
    }
    const row = verified[0];
    if (
      row === undefined ||
      row.indexEntries !== 0 ||
      row.retentionEvidence !== 0 ||
      row.tombstones < 1 ||
      row.records !== 1 ||
      row.epoch !== epoch ||
      row.tombstoneId !== preserved.revocationId ||
      row.tombstoneEpoch !== preserved.sourceEpoch ||
      row.tombstoneReason !== preserved.reason ||
      row.tombstoneRequestRef !== preserved.requestRef ||
      !(row.tombstoneRevokedAt instanceof Date) ||
      row.tombstoneRevokedAt.getTime() !== preserved.revokedAt.getTime()
    ) {
      return unverifiable();
    }

    return {
      memoryId: request.memoryId,
      revocationId: preserved.revocationId,
      revokedEpoch: preserved.sourceEpoch,
      epoch,
      revokedAt: preserved.revokedAt.toISOString(),
      deletedIndexEntries: deletedIndex.count,
      deletedRetentionEvidence: deletedEvidence.count,
      replay: deletedIndex.count === 0 && deletedEvidence.count === 0,
    };
  }

  async #callAuthority<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch {
      throw new PersistenceUnavailableError("protected memory cleanup is unavailable");
    }
  }
}
