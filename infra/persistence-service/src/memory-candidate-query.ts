/**
 * Private PostgreSQL keyword *candidate* selection for protected memory
 * (dream_build.md 14.2-14.3, 14.5; 12.6-12.7).
 *
 * This module is deliberately not exported from `index.ts`. It is not a route,
 * a capability, a hydration path or a public API: it only resolves the
 * *authorized candidate set* — bounded record ids plus ranking and non-sensitive
 * evidence — for a later, separately reviewed trusted-hydration adapter. Until
 * that adapter exists, `keywordSearch` stays false and `POST /v1/memory/search`
 * keeps failing closed.
 *
 * Guarantees enforced by the single statement below:
 *  - identity comes from the verified credential, never from the request body;
 *  - the owner/tenant scope is an exact match on every joined row, and the
 *    record must exist at that exact (memory, owner, tenant) tuple;
 *  - the index entry must be written at the *current* authoritative epoch and
 *    must carry retention evidence for that exact epoch (absent evidence, a
 *    legacy row or an unrestorable backup is unavailable, not empty-but-served);
 *  - both expiry fences (index-entry defensive expiry and authoritative
 *    retention expiry) are compared against a single database clock sample;
 *  - any current applicable tombstone denies the candidate: a record-scoped
 *    tombstone matches its `memory_id` permanently at any epoch, and a
 *    scope-wide tombstone matches entries at or below its `source_epoch`;
 *  - only parameterized values reach the statement; the keyword query is
 *    normalized by PostgreSQL's pinned `pg_catalog.simple` parser, so no term,
 *    snippet, `content_ref` or payload is ever rendered into SQL text, returned
 *    or logged;
 *  - the result is deterministic for a fixed database clock (score, then
 *    created_at, then a stable id tie-break) and bounded by both `maxResults`
 *    and the caller's token budget.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import {
  MAX_MEMORY_KINDS,
  MAX_MEMORY_QUERY_CHARS,
  MAX_MEMORY_RESULTS,
  MAX_MEMORY_SCOPE_REFS,
  MAX_MEMORY_TOKEN_BUDGET,
  MIN_MEMORY_TOKEN_BUDGET,
  type MemorySearchInput,
  type WorkloadIdentity,
  isUuid,
} from "./contracts.js";
import { ForbiddenError, PersistenceUnavailableError, ValidationError } from "./errors.js";

/**
 * One authorized keyword candidate. It carries no term, snippet, locator,
 * payload, owner or tenant: hydration is a separate trusted step that must
 * re-verify current scope, provenance and revocation.
 */
export interface MemoryCandidate {
  readonly memoryId: string;
  readonly kind: string;
  readonly score: number;
  readonly scoreType: "keyword";
  readonly confidence: number | null;
  readonly sourceEpoch: number;
  readonly sourceDigest: string;
  readonly evidenceDigest: string;
  readonly createdAt: string;
  readonly retentionExpiresAt: string | null;
}

interface CandidateRow {
  memory_id: string;
  kind: string;
  confidence: number | null;
  source_epoch: number;
  source_digest: string;
  evidence_digest: string;
  retention_expires_at: Date | null;
  created_at: Date;
  score: number;
}

const MEMORY_KIND_PATTERN = /^[a-z][a-z0-9_.-]{0,63}$/;
const EVIDENCE_REF_PATTERN = /^[a-z][a-z0-9+.-]{0,31}:[^\s\u0000-\u001f\u007f]{1,255}$/;
const QUERY_CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;

/** Recency half-life used by the deterministic ranking (30 days). */
const RECENCY_HALF_LIFE_SECONDS = 2_592_000;

interface NormalizedCandidateQuery {
  readonly query: string;
  readonly allowedKinds: readonly string[] | null;
  readonly scopeRefs: readonly string[] | null;
  readonly after: string | null;
  readonly before: string | null;
  readonly limit: number;
}

function boundedInteger(value: unknown, field: string, min: number, max: number): number {
  if (!Number.isSafeInteger(value) || (value as number) < min || (value as number) > max) {
    throw new ValidationError(`${field} must be an integer between ${min} and ${max}`);
  }
  return value as number;
}

/**
 * Validate a typed keyword query defensively even though the HTTP layer already
 * parsed it: this seam can also be driven directly by a future adapter, and a
 * malformed value must fail before any statement executes.
 *
 * The candidate cap is the smaller of `maxResults` and `tokenBudget`: one
 * candidate cannot be hydrated for less than a single token, so a budget below
 * the requested result count can only shrink the candidate set. The absolute
 * ceiling is `MAX_MEMORY_RESULTS`.
 */
function normalizeCandidateQuery(input: MemorySearchInput): NormalizedCandidateQuery {
  if (typeof input !== "object" || input === null) {
    throw new ValidationError("memory candidate query is required");
  }
  if (input.searchStrategy !== "keyword") {
    throw new ValidationError("memory candidate query accepts only the keyword strategy");
  }

  const rawQuery = input.query;
  if (
    typeof rawQuery !== "string" ||
    rawQuery.trim().length === 0 ||
    rawQuery.length > MAX_MEMORY_QUERY_CHARS ||
    QUERY_CONTROL_PATTERN.test(rawQuery)
  ) {
    throw new ValidationError("memory candidate query is malformed or out of bounds");
  }

  const allowedKinds = input.allowedKinds ?? null;
  if (allowedKinds !== null) {
    if (
      !Array.isArray(allowedKinds) ||
      allowedKinds.length === 0 ||
      allowedKinds.length > MAX_MEMORY_KINDS ||
      allowedKinds.some((kind) => typeof kind !== "string" || !MEMORY_KIND_PATTERN.test(kind))
    ) {
      throw new ValidationError("allowedKinds is malformed or out of bounds");
    }
  }

  const scopeRefs = input.scopeRefs ?? null;
  if (scopeRefs !== null) {
    if (
      !Array.isArray(scopeRefs) ||
      scopeRefs.length === 0 ||
      scopeRefs.length > MAX_MEMORY_SCOPE_REFS ||
      scopeRefs.some((ref) => typeof ref !== "string" || !EVIDENCE_REF_PATTERN.test(ref))
    ) {
      throw new ValidationError("scopeRefs is malformed or out of bounds");
    }
  }

  const timeFilter = input.timeFilter;
  let after: string | null = null;
  let before: string | null = null;
  if (timeFilter !== undefined) {
    if (typeof timeFilter !== "object" || timeFilter === null) {
      throw new ValidationError("timeFilter is malformed");
    }
    if (timeFilter.after !== undefined) {
      if (typeof timeFilter.after !== "string" || Number.isNaN(Date.parse(timeFilter.after))) {
        throw new ValidationError("timeFilter.after is malformed");
      }
      after = new Date(timeFilter.after).toISOString();
    }
    if (timeFilter.before !== undefined) {
      if (typeof timeFilter.before !== "string" || Number.isNaN(Date.parse(timeFilter.before))) {
        throw new ValidationError("timeFilter.before is malformed");
      }
      before = new Date(timeFilter.before).toISOString();
    }
    if (after === null && before === null) {
      throw new ValidationError("timeFilter must declare after and/or before");
    }
    if (after !== null && before !== null && Date.parse(after) > Date.parse(before)) {
      throw new ValidationError("timeFilter.after must not be later than timeFilter.before");
    }
  }

  const maxResults = boundedInteger(input.maxResults, "maxResults", 1, MAX_MEMORY_RESULTS);
  const tokenBudget = boundedInteger(
    input.tokenBudget,
    "tokenBudget",
    MIN_MEMORY_TOKEN_BUDGET,
    MAX_MEMORY_TOKEN_BUDGET,
  );

  return {
    query: rawQuery.trim(),
    allowedKinds: allowedKinds === null ? null : [...new Set(allowedKinds)],
    scopeRefs: scopeRefs === null ? null : [...new Set(scopeRefs)],
    after,
    before,
    limit: Math.min(maxResults, tokenBudget, MAX_MEMORY_RESULTS),
  };
}

function assertScope(identity: WorkloadIdentity): { ownerId: string; tenantId: string } {
  if (
    typeof identity !== "object" ||
    identity === null ||
    typeof identity.ownerId !== "string" ||
    typeof identity.tenantId !== "string" ||
    !isUuid(identity.ownerId) ||
    !isUuid(identity.tenantId)
  ) {
    throw new ValidationError("memory candidate scope is not verifiable");
  }
  if (!Array.isArray(identity.scopes) || !identity.scopes.includes("memory:read")) {
    throw new ForbiddenError("forbidden", "memory candidate selection requires memory:read");
  }
  return { ownerId: identity.ownerId, tenantId: identity.tenantId };
}

/**
 * Resolve the bounded keyword candidate set for one verified scope.
 *
 * A database error, an unavailable schema object or an unexpected row shape
 * fails the whole selection with a generic unavailable error: a partial or
 * speculative candidate set must never reach a caller. Nothing from the query
 * or the matched content is included in the error or in the result.
 */
export class PostgresMemoryCandidateQuery {
  readonly #client: PrismaClient;

  constructor(client: PrismaClient) {
    this.#client = client;
  }

  async selectCandidates(
    identity: WorkloadIdentity,
    input: MemorySearchInput,
  ): Promise<readonly MemoryCandidate[]> {
    const scope = assertScope(identity);
    const query = normalizeCandidateQuery(input);

    let rows: CandidateRow[];
    try {
      rows = await this.#client.$queryRaw<CandidateRow[]>(Prisma.sql`
        WITH "clock" AS (
          SELECT clock_timestamp() AS "at"
        ), "keyword" AS (
          SELECT websearch_to_tsquery('pg_catalog.simple'::regconfig, ${query.query}) AS "tsquery"
        )
        SELECT e."memory_id",
               m."type" AS "kind",
               m."confidence" AS "confidence",
               e."source_epoch",
               e."source_digest",
               r."evidence_digest",
               r."expires_at" AS "retention_expires_at",
               m."created_at",
               round((
                 0.8 * LEAST(GREATEST(ts_rank(e."search_vector", k."tsquery")::numeric, 0), 1)
                 + 0.2 * (1.0 / (
                     1.0 + GREATEST(EXTRACT(EPOCH FROM (c."at" - m."created_at")), 0)
                     / ${RECENCY_HALF_LIFE_SECONDS}::numeric
                   ))
               )::numeric, 6)::double precision AS "score"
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
          CROSS JOIN "keyword" k
         WHERE e."owner_id" = ${scope.ownerId}::uuid
           AND e."tenant_id" = ${scope.tenantId}::uuid
           AND e."search_vector" @@ k."tsquery"
           AND e."expires_at" > c."at"
           AND (r."expires_at" IS NULL OR r."expires_at" > c."at")
           AND (${query.allowedKinds}::text[] IS NULL OR m."type" = ANY(${query.allowedKinds}::text[]))
           AND (${query.scopeRefs}::text[] IS NULL OR m."source_refs" && ${query.scopeRefs}::text[])
           AND (${query.after}::timestamptz IS NULL OR m."created_at" >= ${query.after}::timestamptz)
           AND (${query.before}::timestamptz IS NULL OR m."created_at" <= ${query.before}::timestamptz)
           AND NOT EXISTS (
             SELECT 1 FROM "memory_revocation" v
              WHERE v."owner_id" = e."owner_id"
                AND v."tenant_id" = e."tenant_id"
                AND (
                  v."memory_id" = e."memory_id"
                  OR (v."memory_id" IS NULL AND v."source_epoch" >= e."source_epoch")
                )
           )
         ORDER BY "score" DESC, m."created_at" DESC, e."memory_id" ASC
         LIMIT ${query.limit}
      `);
    } catch {
      throw new PersistenceUnavailableError(
        "protected memory candidate selection is unavailable",
      );
    }

    if (!Array.isArray(rows) || rows.length > query.limit) {
      throw new PersistenceUnavailableError(
        "protected memory candidate selection returned an unverifiable result",
      );
    }

    return rows.map((row) => {
      if (
        !row || !isUuid(row.memory_id) ||
        typeof row.kind !== "string" ||
        !Number.isSafeInteger(row.source_epoch) || row.source_epoch < 0 ||
        typeof row.source_digest !== "string" ||
        typeof row.evidence_digest !== "string" ||
        !Number.isFinite(row.score) || row.score < 0 || row.score > 1 ||
        !(row.created_at instanceof Date) || !Number.isFinite(row.created_at.getTime()) ||
        (row.retention_expires_at !== null &&
          (!(row.retention_expires_at instanceof Date) ||
            !Number.isFinite(row.retention_expires_at.getTime())))
      ) {
        throw new PersistenceUnavailableError(
          "protected memory candidate selection returned an unverifiable result",
        );
      }
      return {
        memoryId: row.memory_id,
        kind: row.kind,
        score: row.score,
        scoreType: "keyword",
        confidence: typeof row.confidence === "number" ? row.confidence : null,
        sourceEpoch: row.source_epoch,
        sourceDigest: row.source_digest,
        evidenceDigest: row.evidence_digest,
        createdAt: row.created_at.toISOString(),
        retentionExpiresAt: row.retention_expires_at === null
          ? null
          : row.retention_expires_at.toISOString(),
      };
    });
  }
}
