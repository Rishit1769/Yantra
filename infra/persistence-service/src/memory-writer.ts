/**
 * Private PostgreSQL writer for one already-protected admitted memory record
 * (dream_build.md 12.7, 14.1-14.5).
 *
 * The writer publishes metadata only: an opaque protected `content_ref` plus
 * bounded, host-produced lexical terms. It never receives, reads or hashes
 * protected payload text itself, and it never writes a snippet, embedding or
 * raw content column.
 *
 * Trust boundaries:
 *  - identity is the verified workload identity; owner and tenant are exact,
 *    never taken from the admitted record or the caller's request;
 *  - the caller supplies only the already-admitted record shape. It cannot
 *    supply a retention label/digest, lexemes, a projection digest or an epoch:
 *    those fields are rejected as unknown input and must come from the two
 *    independent host-owned ports;
 *  - `MemoryRetentionAuthority` decides the current retention label, the
 *    authoritative expiry and the evidence digest;
 *  - `MemoryLexicalProjectionAuthority` decides the bounded normalized terms
 *    and the source digest, and must echo the exact `memoryId`/`contentRef` it
 *    projected so a projection cannot be re-pointed;
 *  - inside one serializable transaction the writer locks the exact scope epoch
 *    row, samples the database clock and re-checks revocation first; only then
 *    does it ask the host for the current retention decision, authorize the
 *    explicit expiry, and only afterwards request any lexical projection. Both
 *    host responses must echo the exact record, scope and locked epoch, and the
 *    database clock is re-sampled after each host call so a grant that expires
 *    while a host port is awaited is denied before any evidence is applied.
 *    A retry re-authorizes inside its own attempt instead of reusing evidence
 *    sampled before the transaction. A stale epoch, an expired grant, a revoked
 *    record/scope or a conflicting replay fails closed.
 *
 * Both host ports are bounded, local and must not re-enter this writer or make
 * outbound requests; the writer holds the scope epoch lock across those calls.
 *
 * The module is deliberately not exported from `index.ts`. There is no route,
 * no capability, no hydration, no storage adapter and no migration change in
 * this unit; `keywordSearch` stays false and the default store remains
 * read-fail-closed.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import {
  MAX_MEMORY_SCOPE_REFS,
  type WorkloadIdentity,
  isEvidenceRef,
  isUuid,
} from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
  PersistenceUnavailableError,
  ValidationError,
} from "./errors.js";

/** Bounded full-text derivation limits (mirrored by the migration CHECKs). */
export const MAX_MEMORY_LEXEMES = 512;
export const MAX_MEMORY_LEXEME_BYTES = 8_192;
export const MAX_MEMORY_LEXEME_CHARS = 128;

/** PostgreSQL `integer` upper bound for an epoch assertion. */
const MAX_INT32 = 2_147_483_647;
const MAX_WRITE_ATTEMPTS = 3;

const IDENTITY_PATTERN = /^[a-z][a-z0-9_.-]{0,63}$/;
const DIGEST_PATTERN = /^[0-9a-f]{64}$/;
const CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;
const LEXEME_WHITESPACE_PATTERN = /\s/;

/** One already-admitted, already-protected memory record. */
export interface AdmittedMemoryPublication {
  readonly memoryId: string;
  readonly kind: string;
  readonly sensitivity: string;
  readonly contentRef: string;
  readonly sourceRefs: readonly string[];
  readonly confidence?: number | null;
  /** The producer's CAS assertion: must equal the locked current scope epoch. */
  readonly expectedEpoch: number;
}

/**
 * Host-owned retention/expiry evidence for the exact admitted record.
 *
 * The grant must echo the exact record identifier, the verified owner/tenant
 * scope and the epoch the host decided under, so a grant cannot be carried
 * across records, scopes or epochs. `expiresAt` is required: this portable
 * retained-record writer only publishes records with an explicit finite expiry.
 */
export interface MemoryRetentionGrant {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly retention: string;
  readonly expiresAt: string;
  readonly evidenceDigest: string;
}

export interface MemoryRetentionAuthority {
  authorizeRetention(
    identity: WorkloadIdentity,
    record: AdmittedMemoryPublication,
  ): Promise<MemoryRetentionGrant | null>;
}

/** Host-owned bounded lexical projection of the exact protected payload. */
export interface MemoryLexicalProjection {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly contentRef: string;
  readonly lexemes: readonly string[];
  readonly sourceDigest: string;
}

export interface MemoryLexicalProjectionAuthority {
  projectLexicalTerms(
    identity: WorkloadIdentity,
    record: AdmittedMemoryPublication,
  ): Promise<MemoryLexicalProjection | null>;
}

/** Minimal committed evidence returned to the caller; never terms or locators. */
export interface PublishedMemoryRecord {
  readonly memoryId: string;
  readonly kind: string;
  readonly sourceEpoch: number;
  readonly sourceDigest: string;
  readonly evidenceDigest: string;
  readonly createdAt: string;
  readonly replay: boolean;
}

export interface PostgresMemoryWriterOptions {
  readonly client: PrismaClient;
  readonly retentionAuthority: MemoryRetentionAuthority;
  readonly projectionAuthority: MemoryLexicalProjectionAuthority;
}

interface Scope {
  readonly ownerId: string;
  readonly tenantId: string;
}

interface NormalizedPublication {
  readonly memoryId: string;
  readonly kind: string;
  readonly sensitivity: string;
  readonly contentRef: string;
  readonly sourceRefs: readonly string[];
  readonly confidence: number | null;
  readonly expectedEpoch: number;
}

interface NormalizedRetention {
  readonly retention: string;
  readonly expiresAt: Date;
  readonly evidenceDigest: string;
}

interface NormalizedProjection {
  readonly lexemes: readonly string[];
  readonly sourceDigest: string;
  readonly totalBytes: number;
}

function unverifiable(): never {
  throw new PersistenceUnavailableError(
    "protected memory publication returned an unverifiable result",
  );
}

function denied(): never {
  throw new ForbiddenError("forbidden", "protected memory publication is not authorized");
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
    throw new ValidationError("protected memory publication scope is not verifiable");
  }
  if (!Array.isArray(identity.scopes) || !identity.scopes.includes("memory:write")) {
    throw new ForbiddenError("forbidden", "protected memory publication requires memory:write");
  }
  return { ownerId: identity.ownerId, tenantId: identity.tenantId };
}

/**
 * Validate the admitted record defensively and reject any caller-installed
 * trust field (lexemes, retention, digests, epoch evidence).
 */
function normalizePublication(input: AdmittedMemoryPublication): NormalizedPublication {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("admitted memory record is required");
  }
  const allowed = new Set([
    "memoryId",
    "kind",
    "sensitivity",
    "contentRef",
    "sourceRefs",
    "confidence",
    "expectedEpoch",
  ]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the admitted memory record carries an unsupported field");
    }
  }

  const { memoryId, kind, sensitivity, contentRef, sourceRefs, confidence, expectedEpoch } = input;
  if (!isUuid(memoryId)) {
    throw new ValidationError("memoryId must be a UUID");
  }
  if (typeof kind !== "string" || !IDENTITY_PATTERN.test(kind)) {
    throw new ValidationError("kind must be a bounded lowercase identifier");
  }
  if (typeof sensitivity !== "string" || !IDENTITY_PATTERN.test(sensitivity)) {
    throw new ValidationError("sensitivity must be a bounded lowercase identifier");
  }
  if (typeof contentRef !== "string" || !isEvidenceRef(contentRef)) {
    throw new ValidationError("contentRef must be a bounded opaque protected reference");
  }
  if (
    !Array.isArray(sourceRefs) ||
    sourceRefs.length === 0 ||
    sourceRefs.length > MAX_MEMORY_SCOPE_REFS ||
    sourceRefs.some((ref) => !isEvidenceRef(ref))
  ) {
    throw new ValidationError("sourceRefs is malformed or out of bounds");
  }
  if (
    confidence !== undefined &&
    confidence !== null &&
    (typeof confidence !== "number" ||
      !Number.isFinite(confidence) ||
      confidence < 0 ||
      confidence > 1)
  ) {
    throw new ValidationError("confidence must be a number between 0 and 1");
  }
  if (
    !Number.isSafeInteger(expectedEpoch) ||
    expectedEpoch < 0 ||
    expectedEpoch > MAX_INT32
  ) {
    throw new ValidationError("expectedEpoch must be an integer between 0 and 2147483647");
  }

  return {
    memoryId,
    kind,
    sensitivity,
    contentRef,
    sourceRefs: [...sourceRefs],
    confidence: confidence ?? null,
    expectedEpoch,
  };
}

function normalizeRetention(
  grant: MemoryRetentionGrant | null,
  record: NormalizedPublication,
  scope: Scope,
  epoch: number,
): NormalizedRetention {
  if (grant === null || typeof grant !== "object") {
    return denied();
  }
  const { memoryId, ownerId, tenantId, sourceEpoch, retention, expiresAt, evidenceDigest } = grant;
  if (
    memoryId !== record.memoryId ||
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId ||
    sourceEpoch !== epoch
  ) {
    return unverifiable();
  }
  if (typeof retention !== "string" || !IDENTITY_PATTERN.test(retention)) {
    return unverifiable();
  }
  if (typeof evidenceDigest !== "string" || !DIGEST_PATTERN.test(evidenceDigest)) {
    return unverifiable();
  }
  if (typeof expiresAt !== "string") {
    return unverifiable();
  }
  const parsed = Date.parse(expiresAt);
  if (Number.isNaN(parsed) || !Number.isFinite(parsed)) {
    return unverifiable();
  }
  return { retention, expiresAt: new Date(parsed), evidenceDigest };
}

function normalizeProjection(
  projection: MemoryLexicalProjection | null,
  record: NormalizedPublication,
  scope: Scope,
  epoch: number,
): NormalizedProjection {
  if (projection === null || typeof projection !== "object") {
    return denied();
  }
  const { memoryId, ownerId, tenantId, sourceEpoch, contentRef, lexemes, sourceDigest } = projection;
  if (
    memoryId !== record.memoryId ||
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId ||
    sourceEpoch !== epoch ||
    contentRef !== record.contentRef
  ) {
    return unverifiable();
  }
  if (typeof sourceDigest !== "string" || !DIGEST_PATTERN.test(sourceDigest)) {
    return unverifiable();
  }
  if (!Array.isArray(lexemes) || lexemes.length > MAX_MEMORY_LEXEMES) {
    return unverifiable();
  }
  let totalBytes = 0;
  for (const lexeme of lexemes) {
    if (
      typeof lexeme !== "string" ||
      lexeme.length === 0 ||
      lexeme.length > MAX_MEMORY_LEXEME_CHARS ||
      LEXEME_WHITESPACE_PATTERN.test(lexeme) ||
      CONTROL_PATTERN.test(lexeme)
    ) {
      return unverifiable();
    }
    totalBytes += Buffer.byteLength(lexeme, "utf8");
    if (totalBytes > MAX_MEMORY_LEXEME_BYTES) {
      return unverifiable();
    }
  }
  return { lexemes: [...lexemes], sourceDigest, totalBytes };
}

async function sampleClock(tx: Prisma.TransactionClient): Promise<Date> {
  const rows = await tx.$queryRaw<Array<{ at: Date }>>(
    Prisma.sql`SELECT clock_timestamp() AS "at"`,
  );
  const at = Array.isArray(rows) && rows.length === 1 ? rows[0]?.at : undefined;
  if (!(at instanceof Date) || !Number.isFinite(at.getTime())) {
    throw new PersistenceUnavailableError(
      "protected memory publication returned an unverifiable result",
    );
  }
  return at;
}

/** Deny a grant whose explicit expiry has passed on the database clock. */
async function assertNotExpired(
  tx: Prisma.TransactionClient,
  retention: NormalizedRetention,
): Promise<void> {
  const at = await sampleClock(tx);
  if (retention.expiresAt.getTime() <= at.getTime()) {
    throw new ConflictError("the memory record retention window has expired");
  }
}

function sameInstant(left: Date | null, right: Date | null): boolean {
  if (left === null || right === null) {
    return left === right;
  }
  return left.getTime() === right.getTime();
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

/**
 * Publish one admitted record at the exact locked scope epoch.
 *
 * Retries are bounded and only for serialization/unique conflicts. When the
 * retry observes a committed publication with the exact same evidence it
 * returns that row with `replay: true`; any differing committed shape is a
 * conflict, never an overwrite.
 */
export class PostgresMemoryRecordWriter {
  readonly #client: PrismaClient;
  readonly #retention: MemoryRetentionAuthority;
  readonly #projection: MemoryLexicalProjectionAuthority;

  constructor(options: PostgresMemoryWriterOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.retentionAuthority !== "object" ||
      options.retentionAuthority === null ||
      typeof options.retentionAuthority.authorizeRetention !== "function" ||
      typeof options.projectionAuthority !== "object" ||
      options.projectionAuthority === null ||
      typeof options.projectionAuthority.projectLexicalTerms !== "function"
    ) {
      throw new ValidationError("protected memory publication is not configured");
    }
    this.#client = options.client;
    this.#retention = options.retentionAuthority;
    this.#projection = options.projectionAuthority;
  }

  async publishMemoryRecord(
    identity: WorkloadIdentity,
    input: AdmittedMemoryPublication,
  ): Promise<PublishedMemoryRecord> {
    const scope = assertScope(identity);
    const record = normalizePublication(input);
    // Host decisions are sampled inside each locked attempt, never up front:
    // a pre-transaction grant could be unauthorized content or stale by the
    // time the transaction commits.
    return this.#write(identity, scope, record);
  }

  async #write(
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedPublication,
  ): Promise<PublishedMemoryRecord> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(
          async (tx) => this.#publishOnce(tx, identity, scope, record),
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

  async #publishOnce(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedPublication,
  ): Promise<PublishedMemoryRecord> {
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
      throw new PersistenceUnavailableError("protected memory publication is not provisioned");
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
        "protected memory publication returned an unverifiable result",
      );
    }
    const epoch = epochRow.epoch;
    const at = epochRow.at;

    if (epoch !== record.expectedEpoch) {
      throw new ConflictError("the memory record publication epoch is stale");
    }

    // Revoked identifiers fail closed even when the index/evidence rows are
    // absent, so a restored or re-pointed record cannot republish. The gate is
    // applied before any host port is asked to touch protected content.
    const revoked = await tx.$queryRaw<Array<{ revoked: boolean }>>(Prisma.sql`
      SELECT EXISTS (
        SELECT 1 FROM "memory_revocation" v
         WHERE v."owner_id" = ${scope.ownerId}::uuid
           AND v."tenant_id" = ${scope.tenantId}::uuid
           AND (v."memory_id" = ${record.memoryId}::uuid
             OR (v."memory_id" IS NULL AND v."source_epoch" >= ${epoch}::integer))
      ) AS "revoked"
    `);
    if (!Array.isArray(revoked) || revoked.length !== 1 || typeof revoked[0]?.revoked !== "boolean") {
      throw new PersistenceUnavailableError(
        "protected memory publication returned an unverifiable result",
      );
    }
    if (revoked[0].revoked) {
      throw new ForbiddenError("forbidden", "the memory record or scope is revoked");
    }

    // Current retention is decided only under the exact locked epoch, and it is
    // authorized before any lexical projection is requested.
    const retention = await this.#authorizeRetention(tx, identity, scope, record, epoch);
    if (retention.expiresAt.getTime() <= at.getTime()) {
      throw new ConflictError("the memory record retention window has expired");
    }

    const projection = await this.#project(tx, identity, scope, record, epoch, retention);

    const existing = await tx.memoryRecord.findFirst({
      where: { memoryId: record.memoryId, ownerId: scope.ownerId, tenantId: scope.tenantId },
      select: {
        memoryId: true,
        type: true,
        sensitivity: true,
        contentRef: true,
        retention: true,
        sourceRefs: true,
        confidence: true,
        createdAt: true,
      },
    });

    if (existing !== null) {
      return this.#replayOrConflict(tx, scope, record, retention, projection, epoch, existing);
    }

    const sameId = await tx.memoryRecord.findUnique({
      where: { memoryId: record.memoryId },
      select: { ownerId: true, tenantId: true },
    });
    if (sameId !== null && (sameId.ownerId !== scope.ownerId || sameId.tenantId !== scope.tenantId)) {
      // Another scope owns this identifier; publication must never adopt it.
      throw new ConflictError("the memory record conflicts with committed state");
    }

    const createdAt = at;
    const entryExpiresAt = retention.expiresAt;

    await tx.memoryRecord.create({
      data: {
        memoryId: record.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        type: record.kind,
        sourceRefs: [...record.sourceRefs],
        sensitivity: record.sensitivity,
        contentRef: record.contentRef,
        retention: retention.retention,
        confidence: record.confidence,
        createdAt,
        updatedAt: createdAt,
      },
    });
    await tx.memoryRetentionEvidence.create({
      data: {
        evidenceId: randomUuid(),
        memoryId: record.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        retention: retention.retention,
        expiresAt: retention.expiresAt,
        sourceEpoch: epoch,
        evidenceDigest: retention.evidenceDigest,
      },
    });
    await tx.memoryIndexEntry.create({
      data: {
        entryId: randomUuid(),
        memoryId: record.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        sourceEpoch: epoch,
        lexemes: [...projection.lexemes],
        termCount: projection.lexemes.length,
        sourceDigest: projection.sourceDigest,
        expiresAt: entryExpiresAt,
        createdAt,
      },
    });

    return {
      memoryId: record.memoryId,
      kind: record.kind,
      sourceEpoch: epoch,
      sourceDigest: projection.sourceDigest,
      evidenceDigest: retention.evidenceDigest,
      createdAt: createdAt.toISOString(),
      replay: false,
    };
  }

  /**
   * Ask the host for the current retention decision under the locked epoch and
   * re-sample the database clock after the call: a grant that expired while the
   * port was awaited is denied before any evidence is applied.
   */
  async #authorizeRetention(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedPublication,
    epoch: number,
  ): Promise<NormalizedRetention> {
    const grant = await this.#callAuthority(() =>
      this.#retention.authorizeRetention(identity, record),
    );
    const retention = normalizeRetention(grant, record, scope, epoch);
    await assertNotExpired(tx, retention);
    return retention;
  }

  /**
   * Only after retention is authorized does the writer request a lexical
   * projection of protected content; the database clock is re-sampled after
   * that call too, so a grant that expired while projection was awaited never
   * commits.
   */
  async #project(
    tx: Prisma.TransactionClient,
    identity: WorkloadIdentity,
    scope: Scope,
    record: NormalizedPublication,
    epoch: number,
    retention: NormalizedRetention,
  ): Promise<NormalizedProjection> {
    const projection = await this.#callAuthority(() =>
      this.#projection.projectLexicalTerms(identity, record),
    );
    const projected = normalizeProjection(projection, record, scope, epoch);
    await assertNotExpired(tx, retention);
    return projected;
  }

  async #callAuthority<T>(call: () => Promise<T>): Promise<T> {
    try {
      return await call();
    } catch {
      throw new PersistenceUnavailableError("protected memory publication is unavailable");
    }
  }

  /**
   * Exact replay: the committed record, evidence and index entry must match the
   * supplied evidence exactly. Anything else is a conflict and is never
   * overwritten.
   */
  async #replayOrConflict(
    tx: Prisma.TransactionClient,
    scope: Scope,
    record: NormalizedPublication,
    retention: NormalizedRetention,
    projection: NormalizedProjection,
    epoch: number,
    existing: {
      memoryId: string;
      type: string;
      sensitivity: string;
      contentRef: string;
      retention: string;
      sourceRefs: string[];
      confidence: number | null;
      createdAt: Date;
    },
  ): Promise<PublishedMemoryRecord> {
    const evidence = await tx.memoryRetentionEvidence.findFirst({
      where: {
        memoryId: record.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        sourceEpoch: epoch,
      },
      select: { retention: true, expiresAt: true, sourceEpoch: true, evidenceDigest: true },
    });
    const entry = await tx.memoryIndexEntry.findFirst({
      where: {
        memoryId: record.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        sourceEpoch: epoch,
      },
      select: { sourceDigest: true, lexemes: true, termCount: true, sourceEpoch: true },
    });
    if (evidence === null || entry === null) {
      throw new ConflictError("the memory record conflicts with committed state");
    }

    const exact =
      existing.type === record.kind &&
      existing.sensitivity === record.sensitivity &&
      existing.contentRef === record.contentRef &&
      existing.retention === retention.retention &&
      existing.confidence === record.confidence &&
      sameRefs(existing.sourceRefs, record.sourceRefs) &&
      evidence.retention === retention.retention &&
      sameInstant(evidence.expiresAt, retention.expiresAt) &&
      evidence.sourceEpoch === epoch &&
      evidence.evidenceDigest === retention.evidenceDigest &&
      entry.sourceEpoch === epoch &&
      entry.sourceDigest === projection.sourceDigest &&
      entry.termCount === projection.lexemes.length &&
      sameRefs(entry.lexemes, projection.lexemes);

    if (!exact) {
      throw new ConflictError("the memory record conflicts with committed state");
    }

    return {
      memoryId: record.memoryId,
      kind: existing.type,
      sourceEpoch: epoch,
      sourceDigest: projection.sourceDigest,
      evidenceDigest: retention.evidenceDigest,
      createdAt: existing.createdAt.toISOString(),
      replay: true,
    };
  }
}

function sameRefs(left: readonly string[], right: readonly string[]): boolean {
  if (left.length !== right.length) {
    return false;
  }
  for (let index = 0; index < left.length; index += 1) {
    if (left[index] !== right[index]) {
      return false;
    }
  }
  return true;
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
      return new ConflictError("the memory record conflicts with committed state");
    case "P2003":
      return new ConflictError("the memory record owner scope is not provisioned");
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError("protected memory publication is unavailable");
  }
}

function randomUuid(): string {
  return globalThis.crypto.randomUUID();
}
