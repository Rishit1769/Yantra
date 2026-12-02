/**
 * Bounded, versioned request/response contracts for the persistence service.
 *
 * These types are the language-neutral wire contract over the shared Python
 * storage semantics (dream_build.md 12.1, 12.4, 12.6-12.7). Identity is never
 * accepted from this payload: a {@link WorkloadIdentity} is produced by the
 * authenticator from the transport credentials. A body may *assert* an owner
 * or tenant only so it can be cross-checked against the verified identity and
 * rejected on mismatch; the assertion can never grant access.
 */

import { ForbiddenError, ValidationError } from "./errors.js";

export const API_VERSION = "1" as const;
export const SERVICE_NAME = "yantra-persistence-service" as const;

/** Hard bound on a JSON request body, measured in UTF-8 bytes. */
export const MAX_REQUEST_BYTES = 1_048_576;
export const DEFAULT_PAGE_LIMIT = 50;
export const MAX_PAGE_LIMIT = 200;

/** Scopes a verified workload identity may carry. */
export type Scope = "sessions:read" | "sessions:write" | "events:read" | "events:write";

/** An authenticated, host-supplied principal. Never built from caller JSON. */
export interface WorkloadIdentity {
  readonly subjectId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly scopes: readonly string[];
}

export const MESSAGE_ROLES = ["system", "developer", "user", "assistant", "tool"] as const;
export type MessageRole = (typeof MESSAGE_ROLES)[number];

export const PROVENANCE_SOURCES = ["host", "user", "model", "tool", "external"] as const;
export type ProvenanceSource = (typeof PROVENANCE_SOURCES)[number];

export interface StoredSession {
  readonly sessionId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly version: number;
  readonly retentionPolicy: string;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface StoredMessage {
  readonly messageId: string;
  readonly sessionId: string;
  readonly runId: string | null;
  readonly ordinal: number;
  readonly role: MessageRole;
  readonly contentRef: string;
  readonly provenance: ProvenanceSource | null;
  readonly sensitivity: string;
  readonly createdAt: string;
}

export interface StoredEvent {
  readonly eventId: string;
  readonly runId: string;
  readonly sessionId: string;
  readonly sequence: number;
  readonly type: string;
  readonly schemaVersion: string;
  readonly occurredAt: string;
  readonly actor: string | null;
  readonly payloadRef: string | null;
}

export interface CreateSessionInput {
  readonly sessionId: string;
  readonly retentionPolicy: string;
}

export interface AppendMessageInput {
  readonly messageId: string;
  readonly role: MessageRole;
  readonly contentRef: string;
  readonly sensitivity: string;
  readonly provenance?: ProvenanceSource;
  readonly runId?: string;
}

export interface AppendEventInput {
  readonly eventId: string;
  readonly sequence: number;
  readonly type: string;
  readonly occurredAt: string;
  readonly actor?: string;
  readonly payloadRef?: string;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EVENT_TYPE_PATTERN = /^[a-z][a-z0-9_.-]{0,127}$/;
const IDENTITY_KEYS = new Set(["ownerId", "tenantId"]);

export function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

export function requireUuid(value: unknown, field: string): string {
  if (!isUuid(value)) {
    throw new ValidationError(`${field} must be a UUID`);
  }
  return value;
}

export function optionalUuid(value: unknown, field: string): string | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return requireUuid(value, field);
}

export function requireString(
  value: unknown,
  field: string,
  { min = 1, max }: { min?: number; max: number },
): string {
  if (typeof value !== "string" || value.length < min || value.length > max) {
    throw new ValidationError(`${field} must be a string of ${min}-${max} characters`);
  }
  return value;
}

export function optionalString(
  value: unknown,
  field: string,
  { min = 1, max }: { min?: number; max: number },
): string | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return requireString(value, field, { min, max });
}

export function asObject(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new ValidationError("the request body must be a JSON object");
  }
  return value as Record<string, unknown>;
}

/**
 * Allow only the documented keys plus the two identity assertions. Unknown
 * fields are rejected so a caller cannot smuggle state the service ignores but
 * a proxy or log might trust.
 */
export function assertKnownKeys(
  body: Record<string, unknown>,
  allowed: readonly string[],
): void {
  const permitted = new Set([...allowed, ...IDENTITY_KEYS]);
  for (const key of Object.keys(body)) {
    if (!permitted.has(key)) {
      throw new ValidationError(`unexpected field ${key}`);
    }
  }
}

/**
 * Reject a payload that asserts an owner or tenant other than the verified
 * one. A matching assertion is redundant and carries no authority.
 */
export function crossCheckIdentity(
  body: Record<string, unknown>,
  identity: WorkloadIdentity,
): void {
  if (body["ownerId"] !== undefined && body["ownerId"] !== identity.ownerId) {
    throw new ForbiddenError(
      "identity_mismatch",
      "ownerId does not match the authenticated identity",
    );
  }
  if (body["tenantId"] !== undefined && body["tenantId"] !== identity.tenantId) {
    throw new ForbiddenError(
      "identity_mismatch",
      "tenantId does not match the authenticated identity",
    );
  }
}

export function parseCreateSession(body: Record<string, unknown>): CreateSessionInput {
  assertKnownKeys(body, ["sessionId", "retentionPolicy"]);
  return {
    sessionId: optionalUuid(body["sessionId"], "sessionId") ?? crypto.randomUUID(),
    retentionPolicy: requireString(body["retentionPolicy"], "retentionPolicy", { max: 128 }),
  };
}

export function parseAppendMessage(body: Record<string, unknown>): AppendMessageInput {
  assertKnownKeys(body, [
    "messageId",
    "role",
    "contentRef",
    "sensitivity",
    "provenance",
    "runId",
  ]);
  const role = body["role"];
  if (typeof role !== "string" || !(MESSAGE_ROLES as readonly string[]).includes(role)) {
    throw new ValidationError("role must be one of system, developer, user, assistant, tool");
  }
  let provenance: ProvenanceSource | undefined;
  if (body["provenance"] !== undefined && body["provenance"] !== null) {
    const candidate = body["provenance"];
    if (
      typeof candidate !== "string" ||
      !(PROVENANCE_SOURCES as readonly string[]).includes(candidate)
    ) {
      throw new ValidationError("provenance must be a known provenance source");
    }
    provenance = candidate as ProvenanceSource;
  }
  return {
    messageId: requireUuid(body["messageId"], "messageId"),
    role: role as MessageRole,
    contentRef: requireString(body["contentRef"], "contentRef", { max: 512 }),
    sensitivity: requireString(body["sensitivity"], "sensitivity", { max: 64 }),
    ...(provenance === undefined ? {} : { provenance }),
    ...(optionalUuid(body["runId"], "runId") === undefined
      ? {}
      : { runId: optionalUuid(body["runId"], "runId") as string }),
  };
}

export function parseAppendEvent(body: Record<string, unknown>): AppendEventInput {
  assertKnownKeys(body, [
    "eventId",
    "sequence",
    "type",
    "schemaVersion",
    "occurredAt",
    "actor",
    "payloadRef",
  ]);
  if (body["schemaVersion"] !== undefined && body["schemaVersion"] !== "1") {
    throw new ValidationError("schemaVersion must be 1", "unsupported_api_version");
  }
  const sequence = body["sequence"];
  if (
    typeof sequence !== "number" ||
    !Number.isSafeInteger(sequence) ||
    sequence < 1
  ) {
    throw new ValidationError("sequence must be a positive integer");
  }
  const type = body["type"];
  if (typeof type !== "string" || !EVENT_TYPE_PATTERN.test(type)) {
    throw new ValidationError("type must be a bounded event identifier");
  }
  const occurredAt = parseTimestamp(body["occurredAt"], "occurredAt");
  const actor = optionalString(body["actor"], "actor", { max: 256 });
  const payloadRef = optionalString(body["payloadRef"], "payloadRef", { max: 512 });
  return {
    eventId: requireUuid(body["eventId"], "eventId"),
    sequence,
    type,
    occurredAt,
    ...(actor === undefined ? {} : { actor }),
    ...(payloadRef === undefined ? {} : { payloadRef }),
  };
}

/** Validate an optional ISO timestamp and normalize it to a UTC instant. */
function parseTimestamp(value: unknown, field: string): string {
  if (value === undefined || value === null) {
    return new Date().toISOString();
  }
  if (typeof value !== "string" && !(value instanceof Date)) {
    throw new ValidationError(`${field} must be an ISO-8601 timestamp`);
  }
  const parsed = new Date(value instanceof Date ? value.toISOString() : value);
  if (Number.isNaN(parsed.getTime())) {
    throw new ValidationError(`${field} must be an ISO-8601 timestamp`);
  }
  return parsed.toISOString();
}

export function parsePageLimit(value: string | null): number {
  if (value === null) {
    return DEFAULT_PAGE_LIMIT;
  }
  if (!/^\d+$/.test(value)) {
    throw new ValidationError("limit must be a positive integer");
  }
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed) || parsed < 1 || parsed > MAX_PAGE_LIMIT) {
    throw new ValidationError(`limit must be between 1 and ${MAX_PAGE_LIMIT}`);
  }
  return parsed;
}

export function parseCursor(value: string | null, field: string): number {
  if (value === null) {
    return 0;
  }
  if (!/^\d+$/.test(value)) {
    throw new ValidationError(`${field} must be a non-negative integer`);
  }
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed)) {
    throw new ValidationError(`${field} is too large`);
  }
  return parsed;
}
