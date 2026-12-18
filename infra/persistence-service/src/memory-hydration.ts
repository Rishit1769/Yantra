/**
 * Private protected-memory hydration adapter (dream_build.md 12.6-12.7,
 * 14.2-14.5, 14.5).
 *
 * `PostgresMemoryCandidateQuery` answers *which* records one verified scope may
 * retrieve and how strongly they match. It never returns content. This module
 * is the sibling step: it composes that exact candidate evidence with an
 * explicitly host-owned protected-content resolver and a host-owned
 * purpose/destination authority, then re-verifies every candidate against the
 * live epoch, retention evidence and revocation ledger before *and* after the
 * bounded content fetch.
 *
 * Authority boundaries:
 *  - the caller supplies a typed `MemorySearchInput` only; there is no field,
 *    override or fallback that lets a request name its own purpose, destination,
 *    owner, tenant or candidate set;
 *  - `MemoryHydrationAuthority` is supplied by the host and decides, per
 *    verified identity and current candidate evidence, the purpose, destination
 *    and exact authorized candidate ids. It is consulted again after the
 *    awaited resolver calls for the exact set about to be released; a denial or
 *    a changed grant is a `ForbiddenError` and no content leaves the adapter;
 *  - `ProtectedMemoryContentResolver` is supplied by the host and receives an
 *    exact, already-authorized request built from candidate evidence (never
 *    from request text). Its output must re-state the exact
 *    `(memoryId, ownerId, tenantId, sourceEpoch, sourceDigest)` tuple or the
 *    whole result fails closed;
 *  - the module reads no `content_ref`, opens no protected storage itself, makes
 *    no network request and returns no term, locator, owner/tenant, payload
 *    beyond the bounded snippet or raw error.
 *
 * This module keeps `PostgresMemorySearchStore` unexported from `index.ts`;
 * {@link PostgresProtectedMemorySearchStore} is the only exported opt-in
 * composition. It implements the admitted memory-search port so a deployment
 * can inject it without changing the route contract: host serving admission is
 * required before adapter work and confirmed again after awaited payload
 * hydration but *before* the exact hydration renewal and final database
 * re-check, so a revocation or expiry that happens while the serving authority
 * is awaited is observed by the final live evidence check. The HTTP handler
 * verifies and minimizes the returned result synchronously, with no further
 * awaited serving callback after exact evidence has been checked. Until that
 * opt-in is composed, `keywordSearch` stays false and
 * `POST /v1/memory/search` fails closed.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import {
  MAX_MEMORY_PURPOSE_CHARS,
  MAX_MEMORY_SCOPE_REFS,
  MAX_MEMORY_SNIPPET_CHARS,
  MEMORY_SNIPPET_CHARS_PER_TOKEN,
  type MemorySearchInput,
  type StoredMemorySearchHit,
  type StoredMemorySearchResult,
  type WorkloadIdentity,
  isEvidenceRef,
  isUuid,
} from "./contracts.js";
import { ForbiddenError, PersistenceUnavailableError, ValidationError } from "./errors.js";
import { PostgresMemoryCandidateQuery, type MemoryCandidate } from "./memory-candidate-query.js";
import {
  isMemorySearchBackendIdentity,
  type AdmittedMemorySearchStore,
  type MemorySearchStore,
  type MemoryServingAdmission,
  type MemoryServingAuthority,
} from "./store.js";

/**
 * Hard ceiling on the protected text one resolver call may return, in UTF-16
 * code units and in UTF-8 bytes. The adapter only ever emits
 * `MAX_MEMORY_SNIPPET_CHARS` per hit and the request token budget overall; the
 * ceilings exist so a resolver cannot hand back an unbounded corpus buffer.
 * The byte ceiling is the operative bound: a multibyte string can stay under
 * the character ceiling while exceeding the byte ceiling.
 */
export const MAX_HYDRATION_CONTENT_CHARS = 16_384;
export const MAX_HYDRATION_CONTENT_BYTES = 16_384;

const PURPOSE_CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;
const CONTENT_CONTROL_PATTERN = /[\u0000-\u001f\u007f]+/g;
const WHITESPACE_PATTERN = /\s+/g;

/**
 * Exact, already-authorized request handed to the host-owned protected content
 * resolver. Every field is candidate evidence or host policy evidence; none is
 * caller text.
 */
export interface ProtectedMemoryContentRequest {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly sourceDigest: string;
  readonly evidenceDigest: string;
  readonly purpose: string;
  readonly destination: string;
}

/**
 * What a protected content resolver returns for one request. `content` is
 * protected payload text, never a `content_ref`, locator or metadata blob; the
 * adapter bounds it into a snippet and re-checks the identity tuple afterwards.
 * The envelope must restate the exact evidence it was asked for, including
 * `evidenceDigest`, `purpose` and `destination`; a mismatch fails closed.
 */
export interface ProtectedMemoryContent {
  readonly memoryId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly sourceEpoch: number;
  readonly sourceDigest: string;
  readonly evidenceDigest: string;
  readonly purpose: string;
  readonly destination: string;
  readonly content: string;
}

/**
 * Host-owned protected storage seam. Returns `null` when the record is no
 * longer available (deleted, tombstoned, storage gone); throwing is treated as
 * an unavailable backend and fails the whole result closed.
 */
export interface ProtectedMemoryContentResolver {
  resolveProtectedContent(
    request: ProtectedMemoryContentRequest,
  ): Promise<ProtectedMemoryContent | null>;
}

/**
 * Host-owned authority for one bounded query. It is consulted for every
 * candidate set, including an empty one, so the host decides both the declared
 * purpose/destination and the exact authorized subset. A `null` result denies
 * the request before any content is fetched.
 */
export interface MemoryHydrationAuthorization {
  readonly purpose: string;
  readonly destination: string;
  readonly memoryIds: readonly string[];
}

export interface MemoryHydrationAuthority {
  authorizeHydration(
    identity: WorkloadIdentity,
    candidates: readonly MemoryCandidate[],
  ): Promise<MemoryHydrationAuthorization | null>;
}

export interface PostgresMemoryHydrationOptions {
  readonly client: PrismaClient;
  readonly authority: MemoryHydrationAuthority;
  readonly resolver: ProtectedMemoryContentResolver;
}

interface HydrationScope {
  readonly ownerId: string;
  readonly tenantId: string;
}

interface RecheckRow {
  memory_id: string;
  source_epoch: number;
  source_digest: string;
  evidence_digest: string;
  retention_expires_at: Date | null;
  confidence: number | null;
  source_refs: string[];
}

interface RecheckedCandidate {
  readonly memoryId: string;
  readonly sourceEpoch: number;
  readonly sourceDigest: string;
  readonly evidenceDigest: string;
  readonly retentionExpiresAt: string | null;
  readonly confidence: number | null;
  readonly sourceRefs: readonly string[];
}

function unverifiable(): never {
  throw new PersistenceUnavailableError(
    "protected memory hydration returned an unverifiable result",
  );
}

function unavailable(): never {
  throw new PersistenceUnavailableError("protected memory hydration is unavailable");
}

function assertScope(identity: WorkloadIdentity): HydrationScope {
  if (
    typeof identity !== "object" ||
    identity === null ||
    typeof identity.ownerId !== "string" ||
    typeof identity.tenantId !== "string" ||
    !isUuid(identity.ownerId) ||
    !isUuid(identity.tenantId)
  ) {
    throw new ValidationError("protected memory scope is not verifiable");
  }
  if (!Array.isArray(identity.scopes) || !identity.scopes.includes("memory:read")) {
    throw new ForbiddenError("forbidden", "protected memory hydration requires memory:read");
  }
  return { ownerId: identity.ownerId, tenantId: identity.tenantId };
}

/**
 * Validate the host authority's answer. A purpose/destination that is out of
 * bounds, or an authorized id that is not one of the exact live candidates, is
 * an integrity failure: it is never silenced into a partial result and never
 * echoed.
 */
function normalizeAuthorization(
  authorization: MemoryHydrationAuthorization | null,
  candidates: readonly MemoryCandidate[],
): { purpose: string; destination: string; memoryIds: ReadonlySet<string> } {
  if (authorization === null || typeof authorization !== "object") {
    throw new ForbiddenError(
      "forbidden",
      "protected memory hydration is not authorized for the requested purpose and destination",
    );
  }
  const { purpose, destination, memoryIds } = authorization;
  if (
    typeof purpose !== "string" ||
    purpose.trim().length === 0 ||
    purpose.length > MAX_MEMORY_PURPOSE_CHARS ||
    PURPOSE_CONTROL_PATTERN.test(purpose)
  ) {
    return unverifiable();
  }
  if (typeof destination !== "string" || !isEvidenceRef(destination)) {
    return unverifiable();
  }
  if (!Array.isArray(memoryIds) || memoryIds.length > candidates.length) {
    return unverifiable();
  }
  const candidateIds = new Set(candidates.map((candidate) => candidate.memoryId));
  const authorized = new Set<string>();
  for (const memoryId of memoryIds) {
    if (!isUuid(memoryId) || !candidateIds.has(memoryId) || authorized.has(memoryId)) {
      return unverifiable();
    }
    authorized.add(memoryId);
  }
  return { purpose, destination, memoryIds: authorized };
}

/**
 * Re-authorize the exact set that is about to be released, after the awaited
 * resolver calls and before any hit leaves the adapter.
 *
 * The host must still allow the same purpose and destination, and its grant
 * must still cover every hydrated candidate id. A revoked id, a changed
 * purpose/destination, a malformed renewal or a host denial fails the whole
 * result closed: content resolved under a policy that has since changed is
 * never released.
 */
function assertReleaseAuthorization(
  renewal: MemoryHydrationAuthorization | null,
  hydrated: readonly MemoryCandidate[],
  first: { readonly purpose: string; readonly destination: string },
): void {
  if (renewal === null || typeof renewal !== "object") {
    throw new ForbiddenError(
      "forbidden",
      "protected memory hydration is no longer authorized for the requested purpose and destination",
    );
  }
  const grant = normalizeAuthorization(renewal, hydrated);
  if (grant.purpose !== first.purpose || grant.destination !== first.destination) {
    throw new ForbiddenError(
      "forbidden",
      "protected memory hydration is no longer authorized for the requested purpose and destination",
    );
  }
  for (const candidate of hydrated) {
    if (!grant.memoryIds.has(candidate.memoryId)) {
      throw new ForbiddenError(
        "forbidden",
        "protected memory hydration is no longer authorized for the requested purpose and destination",
      );
    }
  }
}

function toRechecked(row: RecheckRow): RecheckedCandidate {
  if (
    !row ||
    !isUuid(row.memory_id) ||
    !Number.isSafeInteger(row.source_epoch) ||
    row.source_epoch < 0 ||
    typeof row.source_digest !== "string" ||
    typeof row.evidence_digest !== "string" ||
    (row.retention_expires_at !== null &&
      (!(row.retention_expires_at instanceof Date) ||
        !Number.isFinite(row.retention_expires_at.getTime()))) ||
    !Array.isArray(row.source_refs) ||
    row.source_refs.length > MAX_MEMORY_SCOPE_REFS
  ) {
    return unverifiable();
  }
  const sourceRefs: string[] = [];
  for (const ref of row.source_refs) {
    if (!isEvidenceRef(ref)) {
      return unverifiable();
    }
    sourceRefs.push(ref);
  }
  if (
    row.confidence !== null &&
    (typeof row.confidence !== "number" ||
      !Number.isFinite(row.confidence) ||
      row.confidence < 0 ||
      row.confidence > 1)
  ) {
    return unverifiable();
  }
  return {
    memoryId: row.memory_id,
    sourceEpoch: row.source_epoch,
    sourceDigest: row.source_digest,
    evidenceDigest: row.evidence_digest,
    retentionExpiresAt: row.retention_expires_at === null
      ? null
      : row.retention_expires_at.toISOString(),
    confidence: row.confidence,
    sourceRefs,
  };
}

/** Deterministic bounded excerpt: control characters collapse to spaces. */
function boundedSnippet(content: string, limit: number): string {
  const normalized = content
    .replace(CONTENT_CONTROL_PATTERN, " ")
    .replace(WHITESPACE_PATTERN, " ")
    .trim();
  let end = Math.min(normalized.length, limit);
  const last = normalized.charCodeAt(end - 1);
  if (end < normalized.length && last >= 0xd800 && last <= 0xdbff) {
    end -= 1;
  }
  return normalized.slice(0, end).trimEnd();
}

/**
 * Internal release-time hook supplied by the opt-in serving composition. It is
 * awaited after protected payload hydration and before the exact hydration
 * renewal and final database re-check, so any revocation observed during the
 * await is caught by the live evidence re-check before a hit is built.
 */
interface PostgresMemoryHydrationHooks {
  readonly confirmReleaseServing?: (identity: WorkloadIdentity) => Promise<void>;
}

/**
 * Composes candidate selection, host authority, protected resolution and a
 * before/after live re-check into the existing `MemorySearchStore` result.
 *
 * Denial semantics:
 *  - authority denial, an out-of-scope authorized id, a resolver failure or a
 *    resolver response that misstates the exact candidate identity/epoch/digest
 *    fails the whole result with a generic error (never partial, never echoed);
 *  - a candidate that loses its epoch, retention evidence or tombstone-free
 *    state, or whose digest changes, between selection and the pre-check or
 *    between the fetch and the post-check, is dropped;
 *  - a resolver `null` (record no longer available) drops that candidate.
 */
export class PostgresMemorySearchStore implements MemorySearchStore {
  readonly #client: PrismaClient;
  readonly #query: PostgresMemoryCandidateQuery;
  readonly #authority: MemoryHydrationAuthority;
  readonly #resolver: ProtectedMemoryContentResolver;
  readonly #confirmReleaseServing: ((identity: WorkloadIdentity) => Promise<void>) | null;

  constructor(options: PostgresMemoryHydrationOptions, hooks: PostgresMemoryHydrationHooks = {}) {
    if (
      typeof options !== "object" ||
      options === null ||
      typeof options.authority !== "object" ||
      options.authority === null ||
      typeof options.authority.authorizeHydration !== "function" ||
      typeof options.resolver !== "object" ||
      options.resolver === null ||
      typeof options.resolver.resolveProtectedContent !== "function"
    ) {
      throw new ValidationError("protected memory hydration is not configured");
    }
    const confirmReleaseServing = hooks.confirmReleaseServing ?? null;
    if (confirmReleaseServing !== null && typeof confirmReleaseServing !== "function") {
      throw new ValidationError("protected memory hydration is not configured");
    }
    this.#client = options.client;
    this.#query = new PostgresMemoryCandidateQuery(options.client);
    this.#authority = options.authority;
    this.#resolver = options.resolver;
    this.#confirmReleaseServing = confirmReleaseServing;
  }

  async searchMemory(
    identity: WorkloadIdentity,
    input: MemorySearchInput,
  ): Promise<StoredMemorySearchResult> {
    const scope = assertScope(identity);
    const candidates = await this.#query.selectCandidates(identity, input);

    let authorization: MemoryHydrationAuthorization | null;
    try {
      authorization = await this.#authority.authorizeHydration(identity, candidates);
    } catch {
      return unavailable();
    }
    const grant = normalizeAuthorization(authorization, candidates);

    const authorized = candidates.filter((candidate) => grant.memoryIds.has(candidate.memoryId));
    if (authorized.length === 0) {
      return { hits: [], purpose: grant.purpose };
    }

    const before = await this.#recheck(scope, authorized.map((candidate) => candidate.memoryId));
    const retained: MemoryCandidate[] = [];
    for (const candidate of authorized) {
      const current = before.get(candidate.memoryId);
      if (
        current === undefined ||
        current.sourceEpoch !== candidate.sourceEpoch ||
        current.sourceDigest !== candidate.sourceDigest ||
        current.evidenceDigest !== candidate.evidenceDigest
      ) {
        // Stale, deleted, re-pointed or newly revoked between selection and
        // hydration: deny this candidate, keep the rest.
        continue;
      }
      retained.push(candidate);
    }
    if (retained.length === 0) {
      return { hits: [], purpose: grant.purpose };
    }

    const resolved = new Map<string, string>();
    for (const candidate of retained) {
      let content: ProtectedMemoryContent | null;
      try {
        content = await this.#resolver.resolveProtectedContent({
          memoryId: candidate.memoryId,
          ownerId: scope.ownerId,
          tenantId: scope.tenantId,
          sourceEpoch: candidate.sourceEpoch,
          sourceDigest: candidate.sourceDigest,
          evidenceDigest: candidate.evidenceDigest,
          purpose: grant.purpose,
          destination: grant.destination,
        });
      } catch {
        return unavailable();
      }
      if (content === null) {
        // The record is no longer available to the protected store; it stays
        // denied rather than surfacing stale metadata.
        continue;
      }
      if (
        typeof content !== "object" ||
        !isUuid(content.memoryId) ||
        content.memoryId !== candidate.memoryId ||
        content.ownerId !== scope.ownerId ||
        content.tenantId !== scope.tenantId ||
        content.sourceEpoch !== candidate.sourceEpoch ||
        content.sourceDigest !== candidate.sourceDigest ||
        content.evidenceDigest !== candidate.evidenceDigest ||
        content.purpose !== grant.purpose ||
        content.destination !== grant.destination ||
        typeof content.content !== "string" ||
        content.content.length > MAX_HYDRATION_CONTENT_CHARS ||
        Buffer.byteLength(content.content, "utf8") > MAX_HYDRATION_CONTENT_BYTES ||
        // A bare locator-shaped token is never content.
        isEvidenceRef(content.content.trim())
      ) {
        // A resolver that returns foreign, stale, re-purposed or locator-shaped
        // content is a scope bug, not a per-record denial: fail the whole
        // result closed.
        return unverifiable();
      }
      resolved.set(candidate.memoryId, content.content);
    }
    if (resolved.size === 0) {
      return { hits: [], purpose: grant.purpose };
    }

    // Confirmed serving admission is awaited *before* the exact renewal and
    // final database re-check below. A revocation or expiry that happens while
    // the host authority is awaited is therefore observed by the exact live
    // evidence re-check before any hit is built, rather than after it.
    if (this.#confirmReleaseServing !== null) {
      await this.#confirmReleaseServing(identity);
    }

    // Policy must still allow the exact purpose, destination and every record
    // that is about to be released. This re-authorization runs after the
    // awaited resolver calls, so a revoked/mutated grant cannot emit content.
    const hydrated = retained.filter((candidate) => resolved.has(candidate.memoryId));
    let renewal: MemoryHydrationAuthorization | null;
    try {
      renewal = await this.#authority.authorizeHydration(identity, hydrated);
    } catch {
      return unavailable();
    }
    assertReleaseAuthorization(renewal, hydrated, grant);

    const after = await this.#recheck(scope, [...resolved.keys()]);
    const now = Date.now();
    const hits: StoredMemorySearchHit[] = [];
    let snippetChars = 0;
    const snippetBudget = input.tokenBudget * MEMORY_SNIPPET_CHARS_PER_TOKEN;

    for (const candidate of retained) {
      const content = resolved.get(candidate.memoryId);
      if (content === undefined) {
        continue;
      }
      const current = after.get(candidate.memoryId);
      if (
        current === undefined ||
        current.sourceEpoch !== candidate.sourceEpoch ||
        current.sourceDigest !== candidate.sourceDigest ||
        current.evidenceDigest !== candidate.evidenceDigest
      ) {
        // Epoch bump, tombstone or evidence change during hydration: deny.
        continue;
      }
      if (current.retentionExpiresAt !== null) {
        const expiresAt = Date.parse(current.retentionExpiresAt);
        if (Number.isNaN(expiresAt) || expiresAt <= now) {
          continue;
        }
      }

      const remaining = snippetBudget - snippetChars;
      if (remaining <= 0) {
        break;
      }
      const snippet = boundedSnippet(content, Math.min(MAX_MEMORY_SNIPPET_CHARS, remaining));
      snippetChars += snippet.length;

      hits.push({
        recordId: candidate.memoryId,
        ownerId: scope.ownerId,
        tenantId: scope.tenantId,
        score: candidate.score,
        scoreType: "keyword",
        sourceRefs: current.sourceRefs,
        snippet,
        confidence: current.confidence,
        retentionActive: true,
        expiresAt: current.retentionExpiresAt,
      });
    }

    return { hits, purpose: grant.purpose };
  }

  /**
   * Re-check the exact candidate set against the live schema with one database
   * clock sample: still at the current epoch, still with matching retention
   * evidence, still inside both expiry fences and still free of any applicable
   * record or scope-wide tombstone. Missing rows are simply absent from the
   * map, which the caller treats as denial.
   */
  async #recheck(
    scope: HydrationScope,
    memoryIds: readonly string[],
  ): Promise<Map<string, RecheckedCandidate>> {
    let rows: RecheckRow[];
    try {
      rows = await this.#client.$queryRaw<RecheckRow[]>(Prisma.sql`
        WITH "clock" AS (
          SELECT clock_timestamp() AS "at"
        )
        SELECT e."memory_id",
               e."source_epoch",
               e."source_digest",
               r."evidence_digest",
               r."expires_at" AS "retention_expires_at",
               m."confidence",
               m."source_refs"
          FROM "memory_index_epoch" ep
          JOIN "memory_index_entry" e
            ON e."owner_id" = ep."owner_id"
           AND e."tenant_id" = ep."tenant_id"
           AND e."source_epoch" = ep."epoch"
          JOIN "memory_record" m
            ON m."memory_id" = e."memory_id"
           AND m."owner_id" = e."owner_id"
           AND m."tenant_id" = e."tenant_id"
          JOIN "memory_retention_evidence" r
            ON r."memory_id" = e."memory_id"
           AND r."owner_id" = e."owner_id"
           AND r."tenant_id" = e."tenant_id"
           AND r."source_epoch" = e."source_epoch"
           AND r."retention" = m."retention"
          CROSS JOIN "clock" c
         WHERE e."owner_id" = ${scope.ownerId}::uuid
           AND e."tenant_id" = ${scope.tenantId}::uuid
           AND e."memory_id" = ANY(${memoryIds}::uuid[])
           AND e."expires_at" > c."at"
           AND (r."expires_at" IS NULL OR r."expires_at" > c."at")
           AND NOT EXISTS (
             SELECT 1 FROM "memory_revocation" v
              WHERE v."owner_id" = e."owner_id"
                AND v."tenant_id" = e."tenant_id"
                AND (
                  v."memory_id" = e."memory_id"
                  OR (v."memory_id" IS NULL AND v."source_epoch" >= e."source_epoch")
                )
           )
      `);
    } catch {
      return unavailable();
    }

    if (!Array.isArray(rows) || rows.length > memoryIds.length) {
      return unverifiable();
    }

    const current = new Map<string, RecheckedCandidate>();
    for (const row of rows) {
      const rechecked = toRechecked(row);
      if (current.has(rechecked.memoryId)) {
        return unverifiable();
      }
      current.set(rechecked.memoryId, rechecked);
    }
    return current;
  }
}

export interface PostgresProtectedMemorySearchOptions extends PostgresMemoryHydrationOptions {
  /**
   * Bounded opaque identity assigned by the trusted host to the exact database
   * or restored incarnation serving protected memory. It must be rotated on
   * restore or replacement and is never derived from a URL, credential or
   * caller input. Required; there is no default.
   */
  readonly backendIdentity: string;

  /**
   * Host-owned current serving admission for the exact backend and verified
   * owner/tenant. Required; there is no default and no request-supplied proof.
   */
  readonly servingAuthority: MemoryServingAuthority;
}

/**
 * Opt-in composition of the established `MemorySearchStore` port with the
 * protected PostgreSQL keyword adapter and a trusted host serving authority.
 *
 * This is the only exported memory-search composition. Construction fails
 * closed unless the existing hydration authority/resolver, a bounded opaque
 * configured backend identity and a distinct serving authority are supplied;
 * there is no default backend identity. `searchMemory` confirms current
 * admission before any candidate query or content access and confirms it again
 * after awaited payload hydration but before the adapter's exact hydration
 * renewal and final database re-check. Any revocation or expiry that happens
 * during the awaited confirmation is observed by that final live evidence
 * re-check before a hit is built. The HTTP handler verifies and minimizes the
 * result synchronously, with no further awaited serving callback after exact
 * evidence has been checked. The composition cannot release restore
 * quarantine, change policy, add a default, fetch externally or use a vector
 * strategy.
 */
export class PostgresProtectedMemorySearchStore implements AdmittedMemorySearchStore {
  readonly #backendIdentity: string;
  readonly #search: PostgresMemorySearchStore;
  readonly #servingAuthority: MemoryServingAuthority;

  constructor(options: PostgresProtectedMemorySearchOptions) {
    if (
      typeof options !== "object" ||
      options === null ||
      !isMemorySearchBackendIdentity(options.backendIdentity) ||
      typeof options.servingAuthority !== "object" ||
      options.servingAuthority === null ||
      typeof options.servingAuthority.admitMemoryServing !== "function"
    ) {
      throw new ValidationError("protected memory serving admission is not configured");
    }
    this.#backendIdentity = options.backendIdentity;
    this.#servingAuthority = options.servingAuthority;
    this.#search = new PostgresMemorySearchStore(options, {
      confirmReleaseServing: (identity) => this.confirmMemoryServing(identity),
    });
  }

  get memorySearchBackend(): string {
    return this.#backendIdentity;
  }

  /**
   * Confirm current host admission for the exact backend and authenticated
   * owner/tenant. Missing, denied, malformed or errored admission fails closed
   * and never echoes the scope or backend detail.
   */
  async confirmMemoryServing(identity: WorkloadIdentity): Promise<void> {
    const scope = assertScope(identity);
    let admission: MemoryServingAdmission | null;
    try {
      admission = await this.#servingAuthority.admitMemoryServing(
        identity,
        this.#backendIdentity,
      );
    } catch {
      throw new PersistenceUnavailableError(
        "protected memory serving admission is unavailable",
      );
    }
    if (admission === null) {
      throw new ForbiddenError(
        "forbidden",
        "protected memory serving is not admitted for this scope and backend",
      );
    }
    if (
      typeof admission !== "object" ||
      admission.backend !== this.#backendIdentity ||
      admission.ownerId !== scope.ownerId ||
      admission.tenantId !== scope.tenantId
    ) {
      throw new PersistenceUnavailableError(
        "protected memory serving admission returned an unverifiable result",
      );
    }
  }

  async searchMemory(
    identity: WorkloadIdentity,
    input: MemorySearchInput,
  ): Promise<StoredMemorySearchResult> {
    // Serving admission precedes every candidate query and protected fetch.
    await this.confirmMemoryServing(identity);
    // The adapter awaits the same serving confirmation after payload hydration
    // but before its exact hydration renewal and final database re-check, so a
    // revocation during either await cannot return a stale snippet.
    return this.#search.searchMemory(identity, input);
  }
}
