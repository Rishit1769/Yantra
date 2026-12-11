/**
 * Private PostgreSQL revocation writer for one already-admitted protected
 * memory record (dream_build.md 12.7, 14.3-14.5).
 *
 * A revocation is permanent, scope-bound evidence: it appends one tombstone to
 * the append-only `memory_revocation` ledger, removes that record's derived
 * lexical index entry and retention evidence, and advances the single
 * authoritative `memory_index_epoch` row for the exact owner/tenant scope. It
 * never deletes or rewrites the protected payload, the record metadata or any
 * other record, and it never touches another scope.
 *
 * Trust boundaries:
 *  - identity is the verified workload identity; owner and tenant are exact,
 *    never taken from the admitted request;
 *  - the caller supplies only `memoryId`, the CAS assertion `expectedEpoch` and
 *    an idempotency `requestRef`. It cannot supply a reason, an owner/tenant, a
 *    tombstone id or an epoch field;
 *  - `MemoryDeletionAuthority` is the host-owned, independent deletion-policy
 *    port. It decides the policy `reason` for this exact principal and target
 *    and must echo the exact `memoryId`, `ownerId`, `tenantId`, `sourceEpoch`
 *    and `requestRef`, so a grant cannot be re-pointed at another record,
 *    scope, epoch or request;
 *  - inside one serializable transaction the writer locks the exact scope epoch
 *    row, samples the database clock, authorizes deletion, then appends the
 *    tombstone, removes the derived rows and bumps the epoch together. A stale
 *    epoch, a foreign or malformed grant or a conflicting replay fails closed.
 *
 * Replay and idempotency: the ledger is immutable. A second revocation of the
 * same record in the same scope with the same `requestRef` and `reason` is a
 * replay that writes nothing and returns the committed evidence; any different
 * shape is a `ConflictError`. A tombstone at an older epoch still matches the
 * record forever, so a later epoch bump cannot resurrect a revoked record id.
 *
 * A scope-wide tombstone (`memory_id IS NULL`) has its own writer here:
 * `PostgresMemoryScopeRevoker` appends one scope revocation for the exact
 * verified owner/tenant and advances that scope's epoch atomically. It is a
 * strictly distinct authority (`MemoryScopeRetentionAuthority`) from the
 * per-record `MemoryDeletionAuthority`, so a grant for one record can never be
 * reused to revoke a whole scope. The scope tombstone is recorded at the *new*
 * epoch, so an old-source re-projection at the bumped epoch is still denied
 * until a separately reviewed reopening appends current consent evidence.
 *
 * The epoch bump makes older-epoch derived rows temporarily unavailable until a
 * separately reviewed re-projection unit republishes them; record metadata is
 * untouched. Neither writer performs bulk SQL deletion: bounded physical
 * cleanup of derived rows and protected payload is a separate, pending unit.
 *
 * The module is deliberately not exported from `index.ts`. There is no route,
 * no capability, no migration, no Python storage and no physical payload
 * cleanup in this unit; `keywordSearch` stays false and the default store
 * remains read-fail-closed.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import { isEvidenceRef, isUuid, type WorkloadIdentity } from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
  PersistenceUnavailableError,
  ValidationError,
} from "./errors.js";

/** Mirrored by the migration CHECK on `memory_revocation."reason"`. */
export const MAX_REVOCATION_REASON_BYTES = 128;

/** PostgreSQL `integer` upper bound for an epoch assertion. */
const MAX_INT32 = 2_147_483_647;
const MAX_WRITE_ATTEMPTS = 3;
const CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;
const EPOCH_REASON = "record_revoked";
const SCOPE_EPOCH_REASON = "scope_revoked";

/** One already-admitted revocation request: exact target and CAS assertion. */
export interface AdmittedMemoryRevocation {
  readonly memoryId: string;
  readonly expectedEpoch: number;
  /** Host-visible idempotency/correlation reference for this deletion request. */
  readonly requestRef: string;
}

/**
 * Host-owned deletion-policy grant for the exact admitted request.
 *
 * It must echo the exact record, verified scope, epoch and request reference it
 * decided under, and it supplies the bounded policy reason stored on the
 * tombstone.
 */
export interface MemoryRevocationGrant {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
}

export interface MemoryDeletionAuthority {
  authorizeRevocation(
    identity: WorkloadIdentity,
    request: AdmittedMemoryRevocation,
  ): Promise<MemoryRevocationGrant | null>;
}

/** Minimal committed evidence returned to the caller; never policy text. */
export interface RevokedMemoryRecord {
  readonly memoryId: string;
  /** The scope epoch the permanent tombstone was recorded at. */
  readonly revokedEpoch: number;
  /** The current scope epoch after this operation. */
  readonly epoch: number;
  readonly revokedAt: string;
  readonly replay: boolean;
}

export interface PostgresMemoryRevocationOptions {
  readonly client: PrismaClient;
  readonly authority: MemoryDeletionAuthority;
}

interface Scope {
  readonly ownerId: string;
  readonly tenantId: string;
}

interface NormalizedRevocation {
  readonly memoryId: string;
  readonly expectedEpoch: number;
  readonly requestRef: string;
}

interface NormalizedGrant {
  readonly reason: string;
  readonly requestRef: string;
}

function unverifiable(): never {
  throw new PersistenceUnavailableError(
    "protected memory revocation returned an unverifiable result",
  );
}

function denied(): never {
  throw new ForbiddenError("forbidden", "protected memory revocation is not authorized");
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
    throw new ValidationError("protected memory revocation scope is not verifiable");
  }
  if (!Array.isArray(identity.scopes) || !identity.scopes.includes("memory:write")) {
    throw new ForbiddenError("forbidden", "protected memory revocation requires memory:write");
  }
  return { ownerId: identity.ownerId, tenantId: identity.tenantId };
}

/**
 * Validate the admitted request defensively and reject any caller-installed
 * trust field (reason, scope, tombstone id, epoch evidence).
 */
function normalizeRevocation(input: AdmittedMemoryRevocation): NormalizedRevocation {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("admitted memory revocation is required");
  }
  const allowed = new Set(["memoryId", "expectedEpoch", "requestRef"]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the admitted memory revocation carries an unsupported field");
    }
  }

  const { memoryId, expectedEpoch, requestRef } = input;
  if (!isUuid(memoryId)) {
    throw new ValidationError("memoryId must be a UUID");
  }
  if (
    !Number.isSafeInteger(expectedEpoch) ||
    expectedEpoch < 0 ||
    expectedEpoch > MAX_INT32
  ) {
    throw new ValidationError("expectedEpoch must be an integer between 0 and 2147483647");
  }
  if (typeof requestRef !== "string" || !isEvidenceRef(requestRef)) {
    throw new ValidationError("requestRef must be a bounded opaque reference");
  }
  return { memoryId, expectedEpoch, requestRef };
}

/**
 * Validate the host grant and bind it to the exact record, scope, admitted
 * epoch and admitted request reference. A malformed reason is an integrity
 * failure; a null grant is a denial.
 */
function normalizeGrant(
  grant: MemoryRevocationGrant | null,
  record: NormalizedRevocation,
  scope: Scope,
): NormalizedGrant {
  if (grant === null || typeof grant !== "object") {
    return denied();
  }
  const { memoryId, ownerId, tenantId, sourceEpoch, reason, requestRef } = grant;
  if (
    memoryId !== record.memoryId ||
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId ||
    sourceEpoch !== record.expectedEpoch ||
    requestRef !== record.requestRef
  ) {
    return unverifiable();
  }
  if (typeof reason !== "string") {
    return unverifiable();
  }
  const reasonBytes = Buffer.byteLength(reason, "utf8");
  if (reasonBytes === 0 || reasonBytes > MAX_REVOCATION_REASON_BYTES || CONTROL_PATTERN.test(reason)) {
    return unverifiable();
  }
  return { reason, requestRef };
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
      return new ConflictError("the memory record revocation conflicts with committed state");
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError("protected memory revocation is unavailable");
  }
}

/**
 * Append one permanent tombstone for one exact record, remove that record's
 * derived rows and advance the scope epoch atomically.
 *
 * Retries are bounded and only for serialization/unique conflicts, so a
 * concurrent duplicate revocation converges on the committed tombstone instead
 * of appending a second one.
 */
export class PostgresMemoryRecordRevoker {
  readonly #client: PrismaClient;
  readonly #authority: MemoryDeletionAuthority;

  constructor(options: PostgresMemoryRevocationOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.authority !== "object" ||
      options.authority === null ||
      typeof options.authority.authorizeRevocation !== "function"
    ) {
      throw new ValidationError("protected memory revocation is not configured");
    }
    this.#client = options.client;
    this.#authority = options.authority;
  }

  async revokeMemoryRecord(
    identity: WorkloadIdentity,
    input: AdmittedMemoryRevocation,
  ): Promise<RevokedMemoryRecord> {
    const scope = assertScope(identity);
    const record = normalizeRevocation(input);
    return this.#revoke(identity, scope, record);
  }

  async #revoke(
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedRevocation,
  ): Promise<RevokedMemoryRecord> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(
          async (tx) => this.#revokeOnce(tx, identity, scope, record),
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

  async #revokeOnce(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedRevocation,
  ): Promise<RevokedMemoryRecord> {
    // Lock the exact scope epoch row and sample the database clock before any
    // authority decision or evidence is applied.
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
      throw new PersistenceUnavailableError("protected memory revocation is not provisioned");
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
        "protected memory revocation returned an unverifiable result",
      );
    }
    const epoch = epochRow.epoch;
    const at = epochRow.at;

    const grant = await this.#callAuthority(() =>
      this.#authority.authorizeRevocation(identity, record),
    );
    const authorized = normalizeGrant(grant, record, scope);

    // The ledger is immutable: an existing tombstone for this exact record and
    // scope is replayed only when the request reference and policy reason match.
    const existing = await tx.memoryRevocation.findFirst({
      where: {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: record.memoryId,
      },
      select: { sourceEpoch: true, reason: true, requestRef: true, revokedAt: true },
    });

    if (existing !== null) {
      if (
        existing.sourceEpoch !== record.expectedEpoch ||
        existing.reason !== authorized.reason ||
        existing.requestRef !== authorized.requestRef
      ) {
        throw new ConflictError("the memory record revocation conflicts with committed state");
      }
      return {
        memoryId: record.memoryId,
        revokedEpoch: existing.sourceEpoch,
        epoch,
        revokedAt: existing.revokedAt.toISOString(),
        replay: true,
      };
    }

    if (epoch !== record.expectedEpoch) {
      throw new ConflictError("the memory record revocation epoch is stale");
    }
    if (epoch === MAX_INT32) {
      throw new ConflictError("the memory record revocation epoch cannot advance");
    }
    const activeScopeRevocation = await tx.memoryRevocation.findFirst({
      where: {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: null,
        sourceEpoch: { gte: epoch },
      },
      select: { sourceEpoch: true },
    });
    if (activeScopeRevocation !== null) {
      throw new ConflictError("the memory record scope is already revoked");
    }

    await tx.memoryRevocation.create({
      data: {
        revocationId: randomUuid(),
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: record.memoryId,
        sourceEpoch: epoch,
        reason: authorized.reason,
        requestRef: authorized.requestRef,
        revokedAt: at,
      },
    });

    // Remove this record's derived rows only; record metadata and the
    // protected external payload are untouched, as is every other record.
    await tx.memoryIndexEntry.deleteMany({
      where: { memoryId: record.memoryId, ownerId: scope.ownerId, tenantId: scope.tenantId },
    });
    await tx.memoryRetentionEvidence.deleteMany({
      where: { memoryId: record.memoryId, ownerId: scope.ownerId, tenantId: scope.tenantId },
    });

    // One authoritative epoch per exact scope: bumping it invalidates every
    // older-epoch derived row in this scope until re-projection republishes it.
    await tx.memoryIndexEpoch.update({
      where: { ownerId_tenantId: { ownerId: scope.ownerId, tenantId: scope.tenantId } },
      data: { epoch: { increment: 1 }, reason: EPOCH_REASON, updatedAt: at },
    });

    return {
      memoryId: record.memoryId,
      revokedEpoch: epoch,
      epoch: epoch + 1,
      revokedAt: at.toISOString(),
      replay: false,
    };
  }

  async #callAuthority<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch {
      throw new PersistenceUnavailableError("protected memory revocation is unavailable");
    }
  }
}

/**
 * One already-admitted whole-scope revocation request: a CAS assertion and an
 * idempotency reference only. There is deliberately no target id, scope, reason
 * or epoch evidence: the authority supplies evidence.
 */
export interface AdmittedMemoryScopeRevocation {
  readonly expectedEpoch: number;
  /** Host-visible idempotency/correlation reference for this scope revocation. */
  readonly requestRef: string;
}

/**
 * Host-owned whole-scope retention-policy grant for the exact admitted request.
 *
 * It is a separate type and a separate port from the per-record
 * {@link MemoryDeletionAuthority}. It must echo the exact verified owner/tenant
 * scope, the epoch it decided under and the admitted request reference, so a
 * grant cannot be re-pointed at another principal, epoch or request. It carries
 * the bounded policy `reason` recorded on the scope tombstone as evidence.
 */
export interface MemoryScopeRevocationGrant {
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
}

export interface MemoryScopeRetentionAuthority {
  authorizeScopeRevocation(
    identity: WorkloadIdentity,
    request: AdmittedMemoryScopeRevocation,
  ): Promise<MemoryScopeRevocationGrant | null>;
}

/** Minimal committed evidence for one whole-scope revocation. */
export interface RevokedMemoryScope {
  /** The epoch the scope was revoked *from* (the admitted CAS epoch). */
  readonly revokedEpoch: number;
  /** The current scope epoch after this operation (tombstone epoch). */
  readonly epoch: number;
  readonly revokedAt: string;
  readonly replay: boolean;
}

export interface PostgresMemoryScopeRevocationOptions {
  readonly client: PrismaClient;
  readonly authority: MemoryScopeRetentionAuthority;
}

interface NormalizedScopeRevocation {
  readonly expectedEpoch: number;
  readonly requestRef: string;
}

interface NormalizedScopeGrant {
  readonly reason: string;
  readonly requestRef: string;
}

/**
 * Validate the admitted scope request defensively and reject any caller-installed
 * trust field (scope, reason, tombstone id, epoch evidence).
 */
function normalizeScopeRevocation(input: AdmittedMemoryScopeRevocation): NormalizedScopeRevocation {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("admitted scope revocation is required");
  }
  const allowed = new Set(["expectedEpoch", "requestRef"]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the admitted scope revocation carries an unsupported field");
    }
  }

  const { expectedEpoch, requestRef } = input;
  if (
    !Number.isSafeInteger(expectedEpoch) ||
    expectedEpoch < 0 ||
    expectedEpoch > MAX_INT32
  ) {
    throw new ValidationError("expectedEpoch must be an integer between 0 and 2147483647");
  }
  if (typeof requestRef !== "string" || !isEvidenceRef(requestRef)) {
    throw new ValidationError("requestRef must be a bounded opaque reference");
  }
  return { expectedEpoch, requestRef };
}

/**
 * Validate the host whole-scope grant and bind it to the exact verified scope,
 * admitted epoch and admitted request reference. A null grant is a denial; a
 * malformed or mis-pointed grant is an integrity failure.
 */
function normalizeScopeGrant(
  grant: MemoryScopeRevocationGrant | null,
  request: NormalizedScopeRevocation,
  scope: Scope,
): NormalizedScopeGrant {
  if (grant === null || typeof grant !== "object") {
    return denied();
  }
  const { ownerId, tenantId, sourceEpoch, reason, requestRef } = grant;
  if (
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId ||
    sourceEpoch !== request.expectedEpoch ||
    requestRef !== request.requestRef
  ) {
    return unverifiable();
  }
  if (typeof reason !== "string") {
    return unverifiable();
  }
  const reasonBytes = Buffer.byteLength(reason, "utf8");
  if (reasonBytes === 0 || reasonBytes > MAX_REVOCATION_REASON_BYTES || CONTROL_PATTERN.test(reason)) {
    return unverifiable();
  }
  return { reason, requestRef };
}

/**
 * Append one permanent whole-scope tombstone and advance the scope epoch
 * atomically. The scope tombstone is recorded at the *new* epoch so a stale
 * old-source re-projection at the bumped epoch is still denied; only a separate,
 * explicitly authorized reopening may later append current consent evidence.
 *
 * Retries are bounded and only for serialization/unique conflicts, so a
 * concurrent duplicate revocation converges on the committed tombstone instead
 * of appending a second one.
 */
export class PostgresMemoryScopeRevoker {
  readonly #client: PrismaClient;
  readonly #authority: MemoryScopeRetentionAuthority;

  constructor(options: PostgresMemoryScopeRevocationOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.authority !== "object" ||
      options.authority === null ||
      typeof options.authority.authorizeScopeRevocation !== "function"
    ) {
      throw new ValidationError("protected memory scope revocation is not configured");
    }
    this.#client = options.client;
    this.#authority = options.authority;
  }

  async revokeMemoryScope(
    identity: WorkloadIdentity,
    input: AdmittedMemoryScopeRevocation,
  ): Promise<RevokedMemoryScope> {
    const scope = assertScope(identity);
    const request = normalizeScopeRevocation(input);
    return this.#revoke(identity, scope, request);
  }

  async #revoke(
    identity: WorkloadIdentity,
    scope: Scope,
    request: NormalizedScopeRevocation,
  ): Promise<RevokedMemoryScope> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(
          async (tx) => this.#revokeOnce(tx, identity, scope, request),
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

  async #revokeOnce(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    request: NormalizedScopeRevocation,
  ): Promise<RevokedMemoryScope> {
    // Lock the exact scope epoch row and sample the database clock before any
    // authority decision or evidence is applied.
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
      throw new PersistenceUnavailableError(
        "protected memory scope revocation is not provisioned",
      );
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
        "protected memory scope revocation returned an unverifiable result",
      );
    }
    const epoch = epochRow.epoch;
    const at = epochRow.at;

    const grant = await this.#callAuthority(() =>
      this.#authority.authorizeScopeRevocation(identity, request),
    );
    const authorized = normalizeScopeGrant(grant, request, scope);

    // Exact replay: the same idempotency reference resolves to the one committed
    // scope tombstone. The ledger is immutable and never overwritten.
    const existing = await tx.memoryRevocation.findFirst({
      where: {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: null,
        requestRef: authorized.requestRef,
      },
      select: { sourceEpoch: true, reason: true, revokedAt: true },
      orderBy: { revokedAt: "desc" },
    });

    if (existing !== null) {
      if (
        existing.sourceEpoch !== request.expectedEpoch + 1 ||
        existing.reason !== authorized.reason
      ) {
        throw new ConflictError("the memory scope revocation conflicts with committed state");
      }
      return {
        revokedEpoch: request.expectedEpoch,
        epoch,
        revokedAt: existing.revokedAt.toISOString(),
        replay: true,
      };
    }

    // A scope that is already revoked at or above the current epoch stays
    // revoked until a separately authorized reopening advances it past the
    // tombstone. A second, different revocation is a conflict, not a re-bump.
    const active = await tx.memoryRevocation.findFirst({
      where: {
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: null,
        sourceEpoch: { gte: epoch },
      },
      select: { sourceEpoch: true },
    });
    if (active !== null) {
      throw new ConflictError("the memory scope is already revoked");
    }

    if (epoch !== request.expectedEpoch) {
      throw new ConflictError("the memory scope revocation epoch is stale");
    }
    if (epoch === MAX_INT32) {
      throw new ConflictError("the memory scope revocation epoch cannot advance");
    }

    // The tombstone is written at the *new* epoch so the bumped epoch itself is
    // fenced: old-source re-projection is denied until authorized reopening.
    await tx.memoryRevocation.create({
      data: {
        revocationId: randomUuid(),
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        memoryId: null,
        sourceEpoch: epoch + 1,
        reason: authorized.reason,
        requestRef: authorized.requestRef,
        revokedAt: at,
      },
    });

    // One authoritative epoch per exact scope. No bulk row deletion: bounded
    // physical cleanup of derived rows and protected payload is separately
    // pending, and the epoch/tombstone fences make them unavailable now.
    await tx.memoryIndexEpoch.update({
      where: { ownerId_tenantId: { ownerId: scope.ownerId, tenantId: scope.tenantId } },
      data: { epoch: { increment: 1 }, reason: SCOPE_EPOCH_REASON, updatedAt: at },
    });

    return {
      revokedEpoch: epoch,
      epoch: epoch + 1,
      revokedAt: at.toISOString(),
      replay: false,
    };
  }

  async #callAuthority<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch {
      throw new PersistenceUnavailableError("protected memory scope revocation is unavailable");
    }
  }
}

function randomUuid(): string {
  return globalThis.crypto.randomUUID();
}
