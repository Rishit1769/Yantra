/**
 * Private PostgreSQL restore reconciliation for protected memory (§12.7,
 * §14.5, §12.8 restoration limits).
 *
 * A verified PostgreSQL restore is a *quarantined* point-in-time copy. Its
 * `memory_revocation` ledger and `memory_index_epoch` row are as old as the
 * backup, so revoked records can still be present, and a scope can be back at an
 * epoch that has since been revoked. This module is the narrow seam that applies
 * the *current* authoritative tombstone and scope-epoch evidence to one exact
 * verified owner/tenant scope before memory may be served.
 *
 * Trust boundaries:
 *  - the caller supplies a host-owned `MemoryRestoreIdentity` (restore id,
 *    backup digest, source schema version) and one typed evidence bundle. It
 *    cannot supply a "safe to serve" flag, a release switch or a capability;
 *  - `MemoryRestoreAuthority` is the host-owned, independent verifier. It must
 *    attest the canonical manifest digest for that exact restore identity and
 *    scope. An absent authority, a negative verdict, an exception, or a verdict
 *    for another bundle, restore identity or scope is a refusal, so well-formed
 *    SHA-256 strings are not trust;
 *  - `MemoryRestoreClock` is the host clock; evidence generated after it or
 *    already expired is refused;
 *  - inside one serializable transaction the module locks the exact scope epoch
 *    row, samples database time, reads the restored ledger, proves the evidence
 *    is a complete superset of every restored tombstone, then appends only the
 *    missing immutable tombstones and advances the epoch monotonically.
 *
 * Guarantees:
 *  - no record metadata, derived index entry, retention evidence or protected
 *    payload is deleted; physical cleanup remains a separate unit;
 *  - a record tombstone is permanent for that `memory_id`, and a scope tombstone
 *    at epoch `E` denies entries at or below `E`, so applying current evidence
 *    makes the restored records unavailable immediately;
 *  - an epoch regression, an incomplete or conflicting manifest, a duplicate
 *    key and a foreign/mismatched attestation all refuse and roll back, leaving
 *    the restored copy exactly as quarantined;
 *  - an identical replay is deterministic: it writes nothing and reports
 *    `changed: false`.
 *
 * The module is deliberately not exported from `index.ts`. There is no HTTP
 * route, capability announcement, release/unquarantine path, migration, Python
 * storage or deployment composition in this unit. `keywordSearch` stays false,
 * the default store stays read-fail-closed, and this module cannot make a
 * restored database serve memory; an authorized release remains separate.
 */

import { createHash } from "node:crypto";

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import { isEvidenceRef, isUuid } from "./contracts.js";
import {
  ConflictError,
  ForbiddenError,
  PayloadTooLargeError,
  PersistenceUnavailableError,
  ValidationError,
} from "./errors.js";

/** PostgreSQL `integer` upper bound for an epoch. */
const MAX_INT32 = 2_147_483_647;
const MAX_WRITE_ATTEMPTS = 3;
const MAX_REASON_BYTES = 128;
/**
 * Hard bound on the reconciliation working set: the caller-supplied manifest and
 * the restored ledger are each refused beyond this many tombstones. The bound
 * is checked before any array is iterated and before any row is read, so an
 * over-bound bundle or ledger is a typed limitation rather than a partial
 * application.
 */
export const MAX_MANIFEST_TOMBSTONES = 4_096;
const CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;
const DIGEST_PATTERN = /^[0-9a-f]{64}$/;
const EPOCH_REASON = "restore_reconciled";

/** Exact, host-owned identity of the restored copy this evidence belongs to. */
export interface MemoryRestoreIdentity {
  /** Opaque restore/attempt identifier chosen by the host. */
  readonly restoreId: string;
  /** SHA-256 of the verified backup the copy was restored from. */
  readonly backupDigest: string;
  /** Service schema version recorded for the backup. */
  readonly sourceSchemaVersion: number;
}

/** The exact verified owner/tenant scope being reconciled. */
export interface RestoredMemoryScope {
  readonly ownerId: string;
  readonly tenantId: string;
}

/** One permanently retained record tombstone. */
export interface RetainedMemoryRecordTombstone {
  readonly memoryId: string;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
  /** Canonical ISO-8601 UTC instant (`Date.prototype.toISOString`). */
  readonly revokedAt: string;
}

/** One retained whole-scope tombstone. */
export interface RetainedMemoryScopeTombstone {
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
  /** Canonical ISO-8601 UTC instant (`Date.prototype.toISOString`). */
  readonly revokedAt: string;
}

/**
 * The complete current authoritative memory ledger for one exact scope.
 *
 * `currentEpoch` is the live scope epoch, and no tombstone may sit above it.
 * `generatedAt`/`expiresAt` bound how long the host treats this bundle as
 * current. `provenanceSha256` must equal the restore identity's backup digest,
 * so evidence assembled for another backup cannot be admitted.
 */
export interface RetainedMemoryScopeEvidence {
  readonly provenanceSha256: string;
  readonly scope: RestoredMemoryScope;
  readonly currentEpoch: number;
  readonly generatedAt: string;
  readonly expiresAt: string;
  readonly recordTombstones: readonly RetainedMemoryRecordTombstone[];
  readonly scopeTombstones: readonly RetainedMemoryScopeTombstone[];
}

/**
 * A host verdict over the exact canonical manifest, restore identity and scope.
 * Every field is an echo of what the host actually verified.
 */
export interface MemoryRestoreAttestation {
  readonly manifestDigest: string;
  readonly restoreId: string;
  readonly backupDigest: string;
  readonly ownerId: string;
  readonly tenantId: string;
}

export interface MemoryRestoreAuthority {
  attest(input: {
    readonly manifestDigest: string;
    readonly identity: MemoryRestoreIdentity;
    readonly scope: RestoredMemoryScope;
  }): Promise<MemoryRestoreAttestation | null>;
}

/** Host-owned trusted clock for evidence validity. */
export interface MemoryRestoreClock {
  sample(): Date;
}

export interface PostgresMemoryRestoreReconciliationOptions {
  readonly client: PrismaClient;
  readonly authority: MemoryRestoreAuthority;
  readonly clock: MemoryRestoreClock;
}

/** Minimal committed result; never policy text, payload or locator. */
export interface MemoryReconciliationReport {
  readonly restoreId: string;
  readonly manifestDigest: string;
  readonly ownerId: string;
  readonly tenantId: string;
  /** Scope epoch before this reconciliation. */
  readonly previousEpoch: number;
  /** Authoritative scope epoch after this reconciliation. */
  readonly epoch: number;
  readonly insertedRecordTombstones: number;
  readonly insertedScopeTombstones: number;
  /** Total tombstones in the scope after the operation. */
  readonly recordTombstones: number;
  readonly scopeTombstones: number;
  readonly changed: boolean;
}

interface NormalizedIdentity {
  readonly restoreId: string;
  readonly backupDigest: string;
  readonly sourceSchemaVersion: number;
}

interface NormalizedRecordTombstone {
  readonly memoryId: string;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
  readonly revokedAt: Date;
  readonly revokedAtIso: string;
}

interface NormalizedScopeTombstone {
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string;
  readonly revokedAt: Date;
  readonly revokedAtIso: string;
}

interface NormalizedEvidence {
  readonly provenanceSha256: string;
  readonly scope: RestoredMemoryScope;
  readonly currentEpoch: number;
  readonly generatedAt: Date;
  readonly expiresAt: Date;
  readonly recordTombstones: readonly NormalizedRecordTombstone[];
  readonly scopeTombstones: readonly NormalizedScopeTombstone[];
}

interface ExistingTombstone {
  readonly memoryId: string | null;
  readonly sourceEpoch: number;
  readonly reason: string;
  readonly requestRef: string | null;
  readonly revokedAt: Date;
}

function unverifiable(): never {
  throw new PersistenceUnavailableError(
    "protected memory restore reconciliation returned an unverifiable result",
  );
}

function denied(): never {
  throw new ForbiddenError(
    "forbidden",
    "protected memory restore evidence is not authorized",
  );
}

function boundedInteger(value: unknown, field: string, min: number, max: number): number {
  if (!Number.isSafeInteger(value) || (value as number) < min || (value as number) > max) {
    throw new ValidationError(`${field} must be an integer between ${min} and ${max}`);
  }
  return value as number;
}

function canonicalInstant(value: unknown, field: string): Date {
  if (typeof value !== "string") {
    throw new ValidationError(`${field} must be a canonical UTC instant`);
  }
  const millis = Date.parse(value);
  if (!Number.isFinite(millis) || new Date(millis).toISOString() !== value) {
    throw new ValidationError(`${field} must be a canonical UTC instant`);
  }
  return new Date(millis);
}

function boundedReason(value: unknown, field: string): string {
  if (typeof value !== "string") {
    throw new ValidationError(`${field} must be a bounded policy reason`);
  }
  const bytes = Buffer.byteLength(value, "utf8");
  if (bytes === 0 || bytes > MAX_REASON_BYTES || CONTROL_PATTERN.test(value)) {
    throw new ValidationError(`${field} must be a bounded policy reason`);
  }
  return value;
}

function boundedRequestRef(value: unknown, field: string): string {
  if (typeof value !== "string" || !isEvidenceRef(value)) {
    throw new ValidationError(`${field} must be a bounded opaque reference`);
  }
  return value;
}

function normalizeIdentity(input: MemoryRestoreIdentity): NormalizedIdentity {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("restore identity is required");
  }
  const allowed = new Set(["restoreId", "backupDigest", "sourceSchemaVersion"]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the restore identity carries an unsupported field");
    }
  }
  const { restoreId, backupDigest, sourceSchemaVersion } = input;
  if (!isUuid(restoreId)) {
    throw new ValidationError("restoreId must be a UUID");
  }
  if (typeof backupDigest !== "string" || !DIGEST_PATTERN.test(backupDigest)) {
    throw new ValidationError("backupDigest must be a lowercase SHA-256 hex digest");
  }
  if (
    !Number.isSafeInteger(sourceSchemaVersion) ||
    sourceSchemaVersion < 1
  ) {
    throw new ValidationError("sourceSchemaVersion must be a positive integer");
  }
  return { restoreId, backupDigest, sourceSchemaVersion };
}

function normalizeScope(input: unknown): RestoredMemoryScope {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("restore scope is required");
  }
  const { ownerId, tenantId } = input as RestoredMemoryScope;
  if (!isUuid(ownerId) || !isUuid(tenantId)) {
    throw new ValidationError("restore scope is not verifiable");
  }
  return { ownerId, tenantId };
}

/**
 * Validate the evidence bundle defensively and require it to bind to the exact
 * restore identity. Structural failures are `ValidationError`; a provenance
 * mismatch is a refusal (`ConflictError`) because it means the bundle is for
 * another backup.
 */
function normalizeEvidence(
  identity: NormalizedIdentity,
  input: RetainedMemoryScopeEvidence,
): NormalizedEvidence {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("retained memory evidence is required");
  }
  const allowed = new Set([
    "provenanceSha256",
    "scope",
    "currentEpoch",
    "generatedAt",
    "expiresAt",
    "recordTombstones",
    "scopeTombstones",
  ]);
  for (const key of Object.keys(input)) {
    if (!allowed.has(key)) {
      throw new ValidationError("the retained memory evidence carries an unsupported field");
    }
  }

  const provenanceSha256 = input.provenanceSha256;
  if (typeof provenanceSha256 !== "string" || !DIGEST_PATTERN.test(provenanceSha256)) {
    throw new ValidationError("provenanceSha256 must be a lowercase SHA-256 hex digest");
  }
  if (provenanceSha256 !== identity.backupDigest) {
    throw new ConflictError(
      "retained memory evidence provenance does not match the restore identity",
    );
  }
  const scope = normalizeScope(input.scope);
  const currentEpoch = boundedInteger(input.currentEpoch, "currentEpoch", 0, MAX_INT32);
  const generatedAt = canonicalInstant(input.generatedAt, "generatedAt");
  const expiresAt = canonicalInstant(input.expiresAt, "expiresAt");
  if (expiresAt.getTime() <= generatedAt.getTime()) {
    throw new ValidationError("retained memory evidence expires at or before it was generated");
  }

  if (!Array.isArray(input.recordTombstones) || !Array.isArray(input.scopeTombstones)) {
    throw new ValidationError("retained memory evidence tombstones must be arrays");
  }

  const rawRecordTombstones = input.recordTombstones;
  const rawScopeTombstones = input.scopeTombstones;

  // Bound the working set before iterating a single element. A sparse array can
  // carry an enormous `length` cheaply, so this refusal must precede iteration.
  if (
    rawRecordTombstones.length > MAX_MANIFEST_TOMBSTONES ||
    rawScopeTombstones.length > MAX_MANIFEST_TOMBSTONES ||
    rawRecordTombstones.length + rawScopeTombstones.length > MAX_MANIFEST_TOMBSTONES
  ) {
    throw new PayloadTooLargeError(
      "retained memory evidence exceeds the bounded reconciliation working set",
    );
  }

  const recordTombstones: NormalizedRecordTombstone[] = [];
  const seenRecords = new Set<string>();
  for (const entry of rawRecordTombstones) {
    if (typeof entry !== "object" || entry === null) {
      throw new ValidationError("retained record tombstone is malformed");
    }
    const { memoryId, sourceEpoch, reason, requestRef, revokedAt } = entry;
    if (!isUuid(memoryId)) {
      throw new ValidationError("retained record tombstone memoryId must be a UUID");
    }
    if (seenRecords.has(memoryId)) {
      throw new ValidationError("retained memory evidence holds duplicate record tombstones");
    }
    seenRecords.add(memoryId);
    const epoch = boundedInteger(sourceEpoch, "record tombstone sourceEpoch", 0, MAX_INT32);
    if (epoch > currentEpoch) {
      throw new ValidationError("a record tombstone is newer than the evidence epoch");
    }
    const instant = canonicalInstant(revokedAt, "record tombstone revokedAt");
    if (instant.getTime() > generatedAt.getTime()) {
      throw new ValidationError(
        "a record tombstone was revoked after the evidence was generated",
      );
    }
    recordTombstones.push({
      memoryId,
      sourceEpoch: epoch,
      reason: boundedReason(reason, "record tombstone reason"),
      requestRef: boundedRequestRef(requestRef, "record tombstone requestRef"),
      revokedAt: instant,
      revokedAtIso: instant.toISOString(),
    });
  }

  const scopeTombstones: NormalizedScopeTombstone[] = [];
  const seenRequests = new Set<string>();
  const seenEpochs = new Set<number>();
  for (const entry of rawScopeTombstones) {
    if (typeof entry !== "object" || entry === null) {
      throw new ValidationError("retained scope tombstone is malformed");
    }
    const { sourceEpoch, reason, requestRef, revokedAt } = entry;
    const epoch = boundedInteger(sourceEpoch, "scope tombstone sourceEpoch", 0, MAX_INT32);
    if (epoch > currentEpoch) {
      throw new ValidationError("a scope tombstone is newer than the evidence epoch");
    }
    const request = boundedRequestRef(requestRef, "scope tombstone requestRef");
    if (seenRequests.has(request)) {
      throw new ValidationError("retained memory evidence holds duplicate scope tombstones");
    }
    if (seenEpochs.has(epoch)) {
      throw new ValidationError("retained memory evidence holds two scope tombstones at one epoch");
    }
    seenRequests.add(request);
    seenEpochs.add(epoch);
    const instant = canonicalInstant(revokedAt, "scope tombstone revokedAt");
    if (instant.getTime() > generatedAt.getTime()) {
      throw new ValidationError(
        "a scope tombstone was revoked after the evidence was generated",
      );
    }
    scopeTombstones.push({
      sourceEpoch: epoch,
      reason: boundedReason(reason, "scope tombstone reason"),
      requestRef: request,
      revokedAt: instant,
      revokedAtIso: instant.toISOString(),
    });
  }

  // Deterministic order so the manifest digest is stable regardless of how the
  // host assembled the arrays.
  recordTombstones.sort((left, right) => left.memoryId.localeCompare(right.memoryId));
  scopeTombstones.sort((left, right) => left.sourceEpoch - right.sourceEpoch);

  return {
    provenanceSha256,
    scope,
    currentEpoch,
    generatedAt,
    expiresAt,
    recordTombstones,
    scopeTombstones,
  };
}

/**
 * Canonical SHA-256 of one *already normalized* manifest, bound to the exact
 * restore identity and scope.
 *
 * The reconciler computes the digest it attests from exactly the normalized
 * values it validated, so a caller cannot mutate a raw input array between
 * validation and attestation and have the host sign a different bundle.
 */
function canonicalMemoryRestoreManifestDigest(
  identity: NormalizedIdentity,
  evidence: NormalizedEvidence,
): string {
  const parts: string[] = [
    "yantra-postgres-memory-restore-reconciliation",
    identity.restoreId,
    identity.backupDigest,
    String(identity.sourceSchemaVersion),
    evidence.provenanceSha256,
    evidence.scope.ownerId,
    evidence.scope.tenantId,
    String(evidence.currentEpoch),
    evidence.generatedAt.toISOString(),
    evidence.expiresAt.toISOString(),
  ];
  for (const tombstone of evidence.recordTombstones) {
    parts.push(
      "record",
      tombstone.memoryId,
      String(tombstone.sourceEpoch),
      tombstone.reason,
      tombstone.requestRef,
      tombstone.revokedAtIso,
    );
  }
  for (const tombstone of evidence.scopeTombstones) {
    parts.push(
      "scope",
      String(tombstone.sourceEpoch),
      tombstone.reason,
      tombstone.requestRef,
      tombstone.revokedAtIso,
    );
  }
  return createHash("sha256").update(parts.join("\u0000"), "utf8").digest("hex");
}

/**
 * Canonical SHA-256 of one manifest, bound to the exact restore identity and
 * scope. The host authority must attest this exact value; changing any field —
 * dropping a tombstone, lowering the epoch, moving a record to another scope —
 * changes the digest the host never signed.
 *
 * This normalizes its inputs exactly once and digests the normalized snapshot,
 * matching what the reconciler attests internally.
 */
export function memoryRestoreManifestDigest(
  identity: MemoryRestoreIdentity,
  evidence: RetainedMemoryScopeEvidence,
): string {
  const normalizedIdentity = normalizeIdentity(identity);
  const normalized = normalizeEvidence(normalizedIdentity, evidence);
  return canonicalMemoryRestoreManifestDigest(normalizedIdentity, normalized);
}

function normalizeAttestation(
  attestation: MemoryRestoreAttestation | null,
  identity: NormalizedIdentity,
  scope: RestoredMemoryScope,
  manifestDigest: string,
): void {
  if (attestation === null || typeof attestation !== "object") {
    return denied();
  }
  const { manifestDigest: digest, restoreId, backupDigest, ownerId, tenantId } = attestation;
  if (
    digest !== manifestDigest ||
    restoreId !== identity.restoreId ||
    backupDigest !== identity.backupDigest ||
    ownerId !== scope.ownerId ||
    tenantId !== scope.tenantId
  ) {
    return unverifiable();
  }
}

/**
 * Refuse evidence that is not current on the supplied trusted instant: it may
 * not be generated after the clock, and it may not already be expired. Called
 * before the awaited attestation, again after it, and once more at the last
 * safe boundary before any write so evidence cannot go stale while awaited.
 */
function assertEvidenceFresh(now: Date, evidence: NormalizedEvidence): void {
  if (evidence.generatedAt.getTime() > now.getTime()) {
    throw new ConflictError("retained memory evidence was generated after the trusted clock");
  }
  if (now.getTime() >= evidence.expiresAt.getTime()) {
    throw new ConflictError("retained memory evidence has expired");
  }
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
      return new ConflictError(
        "the memory restore reconciliation conflicts with committed state",
      );
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError(
        "protected memory restore reconciliation is unavailable",
      );
  }
}

/**
 * Apply the exact current record and scope tombstone evidence to one restored
 * scope and advance its epoch monotonically.
 *
 * One serializable transaction per attempt, bounded to three retries for
 * serialization/unique conflicts. A semantic refusal (stale, incomplete,
 * conflicting or foreign evidence) is never retried.
 */
export class PostgresMemoryRestoreReconciler {
  readonly #client: PrismaClient;
  readonly #authority: MemoryRestoreAuthority;
  readonly #clock: MemoryRestoreClock;

  constructor(options: PostgresMemoryRestoreReconciliationOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.authority !== "object" ||
      options.authority === null ||
      typeof options.authority.attest !== "function" ||
      typeof options.clock !== "object" ||
      options.clock === null ||
      typeof options.clock.sample !== "function"
    ) {
      throw new ValidationError("protected memory restore reconciliation is not configured");
    }
    this.#client = options.client;
    this.#authority = options.authority;
    this.#clock = options.clock;
  }

  /** Sample the host clock once, failing closed on any unusable instant. */
  #sampleClock(): Date {
    let now: Date;
    try {
      now = this.#clock.sample();
    } catch {
      throw new PersistenceUnavailableError(
        "protected memory restore reconciliation clock is unavailable",
      );
    }
    if (!(now instanceof Date) || !Number.isFinite(now.getTime())) {
      return unverifiable();
    }
    return now;
  }

  async reconcileMemoryScope(
    identity: MemoryRestoreIdentity,
    evidence: RetainedMemoryScopeEvidence,
  ): Promise<MemoryReconciliationReport> {
    const normalizedIdentity = normalizeIdentity(identity);
    const normalized = normalizeEvidence(normalizedIdentity, evidence);
    // Attest exactly the normalized snapshot; never reread the caller's mutable
    // input arrays after validation.
    const manifestDigest = canonicalMemoryRestoreManifestDigest(normalizedIdentity, normalized);
    return this.#reconcile(normalizedIdentity, normalized, manifestDigest);
  }

  async #reconcile(
    identity: NormalizedIdentity,
    evidence: NormalizedEvidence,
    manifestDigest: string,
  ): Promise<MemoryReconciliationReport> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(
          async (tx) => this.#reconcileOnce(tx, identity, evidence, manifestDigest),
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

  async #reconcileOnce(
    tx: Prisma.TransactionClient,
    identity: NormalizedIdentity,
    evidence: NormalizedEvidence,
    manifestDigest: string,
  ): Promise<MemoryReconciliationReport> {
    const scope = evidence.scope;

    // Lock the exact scope epoch row and sample the database clock before any
    // trusted input is applied.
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
        "protected memory restore reconciliation scope is not provisioned",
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
        "protected memory restore reconciliation returned an unverifiable result",
      );
    }
    const previousEpoch = epochRow.epoch;
    const at = epochRow.at;

    // Evidence validity is judged on the host-controlled clock, sampled only
    // after the scope lock is held.
    assertEvidenceFresh(this.#sampleClock(), evidence);

    // Independent host verification of the exact manifest, identity and scope.
    let attestation: MemoryRestoreAttestation | null;
    try {
      attestation = await this.#authority.attest({
        manifestDigest,
        identity: {
          restoreId: identity.restoreId,
          backupDigest: identity.backupDigest,
          sourceSchemaVersion: identity.sourceSchemaVersion,
        },
        scope,
      });
    } catch {
      throw new PersistenceUnavailableError(
        "protected memory restore reconciliation is unavailable",
      );
    }
    normalizeAttestation(attestation, identity, scope, manifestDigest);

    // The attestation is awaited, so re-sample the trusted clock: evidence that
    // expired while the host was deciding must not be applied.
    assertEvidenceFresh(this.#sampleClock(), evidence);

    const existing = await tx.memoryRevocation.findMany({
      where: { ownerId: scope.ownerId, tenantId: scope.tenantId },
      select: {
        memoryId: true,
        sourceEpoch: true,
        reason: true,
        requestRef: true,
        revokedAt: true,
      },
      // Over-limit sentinel: a complete superset must fit the bounded working
      // set, so refuse rather than apply a truncated ledger.
      take: MAX_MANIFEST_TOMBSTONES + 1,
    });
    if (!Array.isArray(existing) || existing.length > MAX_MANIFEST_TOMBSTONES) {
      throw new PayloadTooLargeError(
        "the restored memory ledger exceeds the bounded reconciliation working set",
      );
    }
    const rows: ExistingTombstone[] = existing.map((row) => ({
      memoryId: row.memoryId,
      sourceEpoch: row.sourceEpoch,
      reason: row.reason,
      requestRef: row.requestRef,
      revokedAt: row.revokedAt,
    }));

    // The manifest must be a complete superset of the restored ledger: a
    // restored tombstone the evidence omits means the evidence is stale or
    // incomplete, and nothing may be applied.
    const evidenceRecords = new Map(
      evidence.recordTombstones.map((tombstone) => [tombstone.memoryId, tombstone]),
    );
    const evidenceScopes = new Map(
      evidence.scopeTombstones.map((tombstone) => [tombstone.requestRef, tombstone]),
    );

    let existingRecords = 0;
    let existingScopes = 0;
    for (const row of rows) {
      if (row.memoryId === null) {
        existingScopes += 1;
        if (row.requestRef === null) {
          throw new ConflictError(
            "a restored scope tombstone cannot be matched to the retained evidence",
          );
        }
        const match = evidenceScopes.get(row.requestRef);
        if (match === undefined) {
          throw new ConflictError("retained memory evidence is incomplete for the restored scope");
        }
        if (
          match.sourceEpoch !== row.sourceEpoch ||
          match.reason !== row.reason ||
          match.revokedAtIso !== row.revokedAt.toISOString()
        ) {
          throw new ConflictError(
            "retained memory evidence conflicts with a restored scope tombstone",
          );
        }
      } else {
        existingRecords += 1;
        const match = evidenceRecords.get(row.memoryId);
        if (match === undefined) {
          throw new ConflictError("retained memory evidence is incomplete for the restored scope");
        }
        if (
          match.sourceEpoch !== row.sourceEpoch ||
          match.reason !== row.reason ||
          match.requestRef !== row.requestRef ||
          match.revokedAtIso !== row.revokedAt.toISOString()
        ) {
          throw new ConflictError(
            "retained memory evidence conflicts with a restored record tombstone",
          );
        }
      }
    }

    if (previousEpoch > evidence.currentEpoch) {
      throw new ConflictError("the restored memory scope epoch regresses against the current ledger");
    }

    const newRecords = evidence.recordTombstones.filter(
      (tombstone) => !rows.some((row) => row.memoryId === tombstone.memoryId),
    );
    const newScopes = evidence.scopeTombstones.filter(
      (tombstone) =>
        !rows.some(
          (row) => row.memoryId === null && row.requestRef === tombstone.requestRef,
        ),
    );

    // A different scope tombstone at an epoch the restored ledger already uses
    // is contradictory evidence, not a second revocation.
    for (const tombstone of newScopes) {
      if (
        rows.some(
          (row) => row.memoryId === null && row.sourceEpoch === tombstone.sourceEpoch,
        )
      ) {
        throw new ConflictError(
          "retained memory evidence conflicts with a restored scope epoch",
        );
      }
    }

    // Last safe boundary: nothing has been written yet, so re-sample the trusted
    // clock once more and refuse evidence that went stale during the reads.
    assertEvidenceFresh(this.#sampleClock(), evidence);

    for (const tombstone of newRecords) {
      await tx.memoryRevocation.create({
        data: {
          revocationId: randomUuid(),
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          memoryId: tombstone.memoryId,
          sourceEpoch: tombstone.sourceEpoch,
          reason: tombstone.reason,
          requestRef: tombstone.requestRef,
          revokedAt: tombstone.revokedAt,
        },
      });
    }
    for (const tombstone of newScopes) {
      await tx.memoryRevocation.create({
        data: {
          revocationId: randomUuid(),
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          memoryId: null,
          sourceEpoch: tombstone.sourceEpoch,
          reason: tombstone.reason,
          requestRef: tombstone.requestRef,
          revokedAt: tombstone.revokedAt,
        },
      });
    }

    if (previousEpoch !== evidence.currentEpoch) {
      await tx.memoryIndexEpoch.update({
        where: { ownerId_tenantId: { ownerId: scope.ownerId, tenantId: scope.tenantId } },
        data: { epoch: evidence.currentEpoch, reason: EPOCH_REASON, updatedAt: at },
      });
    }

    return {
      restoreId: identity.restoreId,
      manifestDigest,
      ownerId: scope.ownerId,
      tenantId: scope.tenantId,
      previousEpoch,
      epoch: evidence.currentEpoch,
      insertedRecordTombstones: newRecords.length,
      insertedScopeTombstones: newScopes.length,
      recordTombstones: existingRecords + newRecords.length,
      scopeTombstones: existingScopes + newScopes.length,
      changed:
        newRecords.length > 0 ||
        newScopes.length > 0 ||
        previousEpoch !== evidence.currentEpoch,
    };
  }
}

function randomUuid(): string {
  return globalThis.crypto.randomUUID();
}
