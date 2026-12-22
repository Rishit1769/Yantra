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

import { createHash } from "node:crypto";

import { ConflictError, ForbiddenError, ValidationError } from "./errors.js";

export const API_VERSION = "1" as const;
export const SERVICE_NAME = "yantra-persistence-service" as const;
export const RUN_TRANSITION_SCHEMA_VERSION = "yantra.persistence-transition.v1" as const;

/**
 * The persistence guarantees this service actually implements, advertised to
 * an authenticated caller so a runtime can negotiate before admission
 * (dream_build.md 12.1, 12.6). Effect-journal and search stay false; change a
 * value only together with the code and tests that prove it. A fenced
 * claim/renew port exists for a single task, but `distributedLeases` also
 * implies that every protected write is fenced, which is not yet true, so it
 * stays false.
 *
 * `keywordSearch` stays false even though `POST /v1/memory/search` is routed:
 * the metadata schema stores only a protected `contentRef`, and the route is a
 * fail-closed seam that requires a host-injected protected retrieval port. The
 * capability may only turn true once protected indexing, scoped retrieval and
 * derived-deletion are implemented and verified for the deployed store.
 */
export const PERSISTENCE_CAPABILITIES = Object.freeze({
  durable: true,
  atomicTransitions: true,
  durableEffectJournal: false,
  keywordSearch: false,
  vectorSearch: false,
  distributedLeases: false,
  schemaVersion: Number(API_VERSION),
});

export type PersistenceCapabilities = typeof PERSISTENCE_CAPABILITIES;

/** Hard bound on a JSON request body, measured in UTF-8 bytes. */
export const MAX_REQUEST_BYTES = 1_048_576;
export const DEFAULT_PAGE_LIMIT = 50;
export const MAX_PAGE_LIMIT = 200;

/**
 * Bounds for the bounded keyword memory search seam (dream_build.md 12.6,
 * 14.2-14.4). These are wire limits, not storage limits: a host-owned retrieval
 * port may impose tighter ones, never looser.
 */
export const MEMORY_SEARCH_SCHEMA_VERSION = "yantra.memory-search.v1" as const;
export const MAX_MEMORY_QUERY_CHARS = 512;
export const MAX_MEMORY_RESULTS = 50;
export const MIN_MEMORY_TOKEN_BUDGET = 8;
export const MAX_MEMORY_TOKEN_BUDGET = 4_096;
/** Approximate characters per token used to bound the returned snippet budget. */
export const MEMORY_SNIPPET_CHARS_PER_TOKEN = 4;
export const MAX_MEMORY_SNIPPET_CHARS = 512;
export const MAX_MEMORY_KINDS = 32;
export const MAX_MEMORY_SCOPE_REFS = 32;
export const MAX_MEMORY_PURPOSE_CHARS = 128;

/** Scopes a verified workload identity may carry. */
export type Scope =
  | "sessions:read"
  | "sessions:write"
  | "events:read"
  | "events:write"
  | "leases:write"
  | "executions:write"
  | "effects:write"
  | "memory:read";

/**
 * Wire run states. The values are the exact lowercase strings serialized by
 * `yantra.core.states.RunState`; the Prisma enum maps to the same database
 * labels. The transition table below is a direct port of the Python contract so
 * the service cannot commit an edge the runtime would reject.
 */
export const RUN_STATES = [
  "created",
  "queued",
  "ready",
  "resource_blocked",
  "running",
  "waiting_for_model",
  "waiting_for_tool",
  "waiting_for_approval",
  "waiting_for_children",
  "waiting_for_retry",
  "suspended",
  "completed",
  "failed",
  "cancelled",
  "budget_exhausted",
  "deadline_exceeded",
  "outcome_unknown",
] as const;
export type RunState = (typeof RUN_STATES)[number];

const TERMINAL_RUN_STATES: ReadonlySet<RunState> = new Set([
  "completed",
  "failed",
  "cancelled",
  "budget_exhausted",
  "deadline_exceeded",
  "outcome_unknown",
]);

const NONTERMINAL_STOP_TARGETS: readonly RunState[] = [
  "cancelled",
  "deadline_exceeded",
  "outcome_unknown",
];

const ALLOWED_RUN_TRANSITIONS: Readonly<Record<RunState, readonly RunState[]>> = {
  created: [
    "ready",
    "resource_blocked",
    "failed",
    "queued",
    ...NONTERMINAL_STOP_TARGETS,
  ],
  queued: ["running", "failed", ...NONTERMINAL_STOP_TARGETS],
  ready: ["running", "resource_blocked", ...NONTERMINAL_STOP_TARGETS],
  resource_blocked: ["ready", "failed", ...NONTERMINAL_STOP_TARGETS],
  running: [
    "waiting_for_model",
    "waiting_for_tool",
    "waiting_for_approval",
    "waiting_for_children",
    "waiting_for_retry",
    "ready",
    "suspended",
    "completed",
    "failed",
    "budget_exhausted",
    ...NONTERMINAL_STOP_TARGETS,
  ],
  waiting_for_model: [
    "ready",
    "waiting_for_retry",
    "failed",
    "running",
    ...NONTERMINAL_STOP_TARGETS,
  ],
  waiting_for_tool: [
    "ready",
    "waiting_for_retry",
    "failed",
    "running",
    ...NONTERMINAL_STOP_TARGETS,
  ],
  waiting_for_approval: ["ready", "failed", "queued", ...NONTERMINAL_STOP_TARGETS],
  waiting_for_children: ["ready", ...NONTERMINAL_STOP_TARGETS],
  waiting_for_retry: ["ready", "failed", ...NONTERMINAL_STOP_TARGETS],
  suspended: ["queued", "failed", ...NONTERMINAL_STOP_TARGETS],
  completed: [],
  failed: [],
  cancelled: [],
  budget_exhausted: [],
  deadline_exceeded: [],
  outcome_unknown: [],
};

export function isTerminalRunState(state: RunState): boolean {
  return TERMINAL_RUN_STATES.has(state);
}

/** Raise a conflict for an undocumented or terminal-reopening state edge. */
export function validateRunStateTransition(current: RunState, next: RunState): void {
  if (isTerminalRunState(current)) {
    throw new ConflictError(`terminal state ${current} never transitions`);
  }
  if (!ALLOWED_RUN_TRANSITIONS[current].includes(next)) {
    throw new ConflictError(`transition from ${current} to ${next} is invalid`);
  }
}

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

/** Owner-scoped run snapshot returned by create and state read. */
export interface StoredRun {
  readonly runId: string;
  readonly sessionId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly definitionVersion: string;
  readonly state: RunState;
  readonly stateVersion: number;
  readonly deadline: string | null;
  readonly budget: Record<string, unknown> | null;
  readonly eventCursor: number;
  readonly createdAt: string;
  readonly updatedAt: string;
}

/** One committed safe-boundary checkpoint, scoped to its run. */
export interface StoredCheckpoint {
  readonly checkpointId: string;
  readonly runId: string;
  readonly stateVersion: number;
  readonly eventCursor: number;
  readonly digest: string;
  readonly stateRef: string | null;
  readonly createdAt: string;
}

/** Versioned worker-lease payload label, accepted beside the plain `"1"`. */
export const WORKER_LEASE_SCHEMA_VERSION = "yantra.worker-lease.v1" as const;

/** Lease durations are finite and measured by the storage authority. */
export const MIN_WORKER_LEASE_SECONDS = 1;
export const MAX_WORKER_LEASE_SECONDS = 3_600;

/** Requested operation on a task lease. */
export type WorkerLeaseAction = "claim" | "renew";

/**
 * Committed outcome. `claimed` is a fresh or post-expiry acquisition with a new
 * fencing version; `renewed` extends the exact active worker/fence pair.
 */
export type WorkerLeaseOutcome = "claimed" | "renewed";

export interface AcquireWorkerLeaseInput {
  readonly action: WorkerLeaseAction;
  readonly taskId: string;
  readonly durationSeconds: number;
  /** Required for `renew`; forbidden for `claim`. */
  readonly fencingVersion?: number;
}

/** Committed lease. Identity is the authenticated worker, never a body field. */
export interface StoredWorkerLease {
  readonly leaseId: string;
  readonly taskId: string;
  readonly workerId: string;
  readonly fencingVersion: number;
  readonly expiresAt: string;
  readonly action: WorkerLeaseOutcome;
}

/** Versioned execution-outcome payload label, accepted beside `"1"`. */
export const EXECUTION_OUTCOME_SCHEMA_VERSION = "yantra.execution-outcome.v1" as const;

/** Versioned label for the canonical trusted-evidence digest document. */
export const EXECUTION_EVIDENCE_SCHEMA_VERSION = "yantra.execution-evidence.v1" as const;

/**
 * Normalized attempt result. `unknown` is distinct from `failed`: an ambiguous
 * external outcome must never be recorded as a proven failure or success.
 */
export const EXECUTION_OUTCOMES = ["succeeded", "failed", "unknown"] as const;
export type ExecutionOutcome = (typeof EXECUTION_OUTCOMES)[number];

export interface RecordExecutionOutcomeInput {
  readonly outcome: ExecutionOutcome;
  readonly expectedVersion: number;
  readonly idempotencyKey: string;
  /** Bounded opaque evidence reference; required for `succeeded`. */
  readonly evidenceRef?: string;
}

/**
 * Committed settlement. `version` is 1 for the single terminal settlement; an
 * execution is version 0 while still DISPATCHED.
 */
export interface StoredExecutionOutcome {
  readonly executionId: string;
  readonly invocationId: string;
  readonly status: ExecutionOutcome;
  readonly version: number;
  readonly evidenceRef: string | null;
  readonly idempotencyKey: string;
  readonly requestDigest: string;
  readonly replayed: boolean;
  readonly committedAt: string;
}

/**
 * Distinct trusted-evidence states, mirroring the stored `ReceiptState` values.
 * Only `confirmed` authorizes a `succeeded` settlement: provider acknowledgment
 * (`accepted`), a partial result, a proven failure and an ambiguous (`unknown`)
 * result never establish confirmed success (dream_build.md 12.5).
 */
export const EVIDENCE_STATES = [
  "accepted",
  "confirmed",
  "partial",
  "failed",
  "unknown",
] as const;
export type EvidenceState = (typeof EVIDENCE_STATES)[number];

/**
 * What a host-owned trusted outcome recorder independently validated for one
 * tool execution. Every field is a bounded identifier; the recorder derives the
 * digest itself and no raw payload or credential is carried. This input is
 * accepted only by the recorder seam, never by the outcome HTTP route.
 */
export interface RecordConfirmedExecutionEvidenceInput {
  readonly executionId: string;
  readonly invocationId: string;
  readonly evidenceRef: string;
  /** Bounded identifier of the host-owned recorder that verified the evidence. */
  readonly recorderRef: string;
}

/** One write-once, host-owned evidence row returned by the recorder. */
export interface StoredExecutionEvidence {
  readonly evidenceId: string;
  readonly executionId: string;
  readonly invocationId: string;
  readonly evidenceRef: string;
  readonly evidenceDigest: string;
  readonly state: "confirmed";
  readonly recorderRef: string;
  readonly recordedAt: string;
}

export interface CreateRunInput {
  readonly runId: string;
  readonly sessionId: string;
  readonly definitionVersion: string;
  readonly deadline?: string;
  readonly budget?: Record<string, unknown>;
  /** Admission event; sequence 1 and type `run.created` are enforced. */
  readonly event: AppendEventInput;
}

export interface RunTransitionCheckpointInput {
  readonly checkpointId: string;
  /** Optional assertion; when present it must match the path run. */
  readonly runId?: string;
  readonly stateVersion: number;
  readonly eventCursor: number;
  readonly digest: string;
  readonly stateRef?: string;
}

export interface RunTransitionInput {
  /** Optional assertions; when present they must match the stored run. */
  readonly sessionId?: string;
  readonly runId?: string;
  readonly currentState: RunState;
  readonly nextState: RunState;
  readonly expectedVersion: number;
  readonly expectedEventSequence: number;
  readonly event: AppendEventInput;
  readonly checkpoint?: RunTransitionCheckpointInput;
  readonly idempotencyKey: string;
}

/** Committed outcome; `replayed` is true only for an exact receipt match. */
export interface RunTransitionResult {
  readonly runId: string;
  readonly sessionId: string;
  readonly state: RunState;
  readonly version: number;
  readonly eventSequence: number;
  readonly checkpointId: string | null;
  readonly idempotencyKey: string;
  readonly requestDigest: string;
  readonly replayed: boolean;
  readonly committedAt: string;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EVENT_TYPE_PATTERN = /^[a-z][a-z0-9_.-]{0,127}$/;
const IDEMPOTENCY_KEY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const CHECKPOINT_DIGEST_PATTERN = /^[0-9a-f]{64}$/;
const OPAQUE_REFERENCE_PATTERN = /^[a-z][a-z0-9+.-]{0,31}:[A-Za-z0-9_.:/-]{1,479}$/;
const IDENTITY_KEYS = new Set(["ownerId", "tenantId"]);
const RECORDER_REF_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

export function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

/** A bounded, scheme-prefixed opaque evidence pointer; never a raw payload. */
export function isEvidenceRef(value: unknown): value is string {
  return typeof value === "string" && value.length <= 480 && OPAQUE_REFERENCE_PATTERN.test(value);
}

/** A bounded identifier for one host-owned trusted evidence recorder. */
export function requireRecorderRef(value: unknown, field: string): string {
  if (typeof value !== "string" || !RECORDER_REF_PATTERN.test(value)) {
    throw new ValidationError(
      `${field} must be 1-128 characters matching [A-Za-z0-9][A-Za-z0-9_.:-]*`,
    );
  }
  return value;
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

function requireSafeInteger(
  value: unknown,
  field: string,
  { min, max = Number.MAX_SAFE_INTEGER }: { min: number; max?: number },
): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < min || value > max) {
    throw new ValidationError(`${field} must be an integer between ${min} and ${max}`);
  }
  return value;
}

function optionalSafeInteger(
  value: unknown,
  field: string,
  fallback: number,
  { min, max = Number.MAX_SAFE_INTEGER }: { min: number; max?: number },
): number {
  if (value === undefined || value === null) {
    return fallback;
  }
  return requireSafeInteger(value, field, { min, max });
}

/** Parse a run state by its exact Python/Prisma wire label. */
export function parseRunState(value: unknown, field: string): RunState {
  if (typeof value !== "string" || !(RUN_STATES as readonly string[]).includes(value)) {
    throw new ValidationError(`${field} must be a known run state`);
  }
  return value as RunState;
}

function parseIdempotencyKey(value: unknown): string {
  if (typeof value !== "string" || !IDEMPOTENCY_KEY_PATTERN.test(value)) {
    throw new ValidationError(
      "idempotencyKey must be 1-128 characters matching [A-Za-z0-9][A-Za-z0-9_.:-]*",
    );
  }
  return value;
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

function assertNoNestedIdentity(body: Record<string, unknown>, field: string): void {
  if (body["ownerId"] !== undefined || body["tenantId"] !== undefined) {
    throw new ValidationError(
      `${field} must not assert ownerId or tenantId; assert identity at the request root`,
    );
  }
}

export function parseCreateRun(body: Record<string, unknown>): CreateRunInput {
  assertKnownKeys(body, [
    "runId",
    "sessionId",
    "definitionVersion",
    "deadline",
    "budget",
    "event",
    "eventId",
    "occurredAt",
    "actor",
    "payloadRef",
  ]);
  const runId = optionalUuid(body["runId"], "runId") ?? crypto.randomUUID();
  const sessionId = requireUuid(body["sessionId"], "sessionId");
  const deadline = parseOptionalTimestamp(body["deadline"], "deadline");
  const budget = parseBudget(body["budget"]);

  let event: AppendEventInput;
  if (body["event"] !== undefined) {
    if (
      body["eventId"] !== undefined ||
      body["occurredAt"] !== undefined ||
      body["actor"] !== undefined ||
      body["payloadRef"] !== undefined
    ) {
      throw new ValidationError("provide the admission event nested or flat, not both");
    }
    const nested = asObject(body["event"]);
    assertNoNestedIdentity(nested, "event");
    const parsed = parseAppendEvent({
      ...nested,
      eventId: optionalUuid(nested["eventId"], "eventId") ?? crypto.randomUUID(),
      sequence: nested["sequence"] ?? 1,
      type: nested["type"] ?? "run.created",
    });
    if (parsed.sequence !== 1 || parsed.type !== "run.created") {
      throw new ValidationError("the admission event must be run.created at sequence 1");
    }
    event = parsed;
  } else {
    event = parseAppendEvent({
      eventId: optionalUuid(body["eventId"], "eventId") ?? crypto.randomUUID(),
      sequence: 1,
      type: "run.created",
      ...(body["occurredAt"] === undefined ? {} : { occurredAt: body["occurredAt"] }),
      ...(body["actor"] === undefined ? {} : { actor: body["actor"] }),
      ...(body["payloadRef"] === undefined ? {} : { payloadRef: body["payloadRef"] }),
    });
  }

  return {
    runId,
    sessionId,
    definitionVersion: requireString(body["definitionVersion"], "definitionVersion", {
      max: 256,
    }),
    ...(deadline === undefined ? {} : { deadline }),
    ...(budget === undefined ? {} : { budget }),
    event,
  };
}

export function parseRunTransition(
  body: Record<string, unknown>,
  pathRunId: string,
): RunTransitionInput {
  assertKnownKeys(body, [
    "schemaVersion",
    "runId",
    "sessionId",
    "currentState",
    "nextState",
    "expectedVersion",
    "nextVersion",
    "expectedEventSequence",
    "event",
    "checkpoint",
    "idempotencyKey",
  ]);

  if (body["schemaVersion"] !== undefined) {
    const version = body["schemaVersion"];
    if (version !== "1" && version !== RUN_TRANSITION_SCHEMA_VERSION) {
      throw new ValidationError(
        `schemaVersion must be "1" or ${RUN_TRANSITION_SCHEMA_VERSION}`,
        "unsupported_api_version",
      );
    }
  }

  const assertedRunId = optionalUuid(body["runId"], "runId");
  if (assertedRunId !== undefined && assertedRunId !== pathRunId) {
    throw new ValidationError("runId does not match the path run");
  }
  const sessionId = optionalUuid(body["sessionId"], "sessionId");

  const currentState = parseRunState(body["currentState"], "currentState");
  const nextState = parseRunState(body["nextState"], "nextState");
  const expectedVersion = requireSafeInteger(body["expectedVersion"], "expectedVersion", {
    min: 0,
  });
  const nextVersion = optionalSafeInteger(
    body["nextVersion"],
    "nextVersion",
    expectedVersion + 1,
    { min: 1 },
  );
  if (!Number.isSafeInteger(nextVersion) || nextVersion !== expectedVersion + 1) {
    throw new ValidationError("nextVersion must be exactly expectedVersion + 1");
  }
  if (expectedVersion === 0 && currentState !== "created") {
    throw new ValidationError("version 0 is only coherent with the created state");
  }
  // Reject an undocumented edge before opening a transaction. Stored-state
  // equality is checked again inside the CAS transaction.
  validateRunStateTransition(currentState, nextState);

  const expectedEventSequence = requireSafeInteger(
    body["expectedEventSequence"],
    "expectedEventSequence",
    { min: 1 },
  );
  if (body["event"] === undefined) {
    throw new ValidationError("event is required");
  }
  const eventBody = asObject(body["event"]);
  assertNoNestedIdentity(eventBody, "event");
  const event = parseAppendEvent(eventBody);
  if (event.sequence !== expectedEventSequence) {
    throw new ValidationError("event.sequence must equal expectedEventSequence");
  }

  const checkpoint = parseTransitionCheckpoint(
    body["checkpoint"],
    pathRunId,
    nextVersion,
    expectedEventSequence,
  );

  return {
    runId: pathRunId,
    ...(sessionId === undefined ? {} : { sessionId }),
    currentState,
    nextState,
    expectedVersion,
    expectedEventSequence,
    event,
    ...(checkpoint === undefined ? {} : { checkpoint }),
    idempotencyKey: parseIdempotencyKey(body["idempotencyKey"]),
  };
}

/**
 * Parse one lease claim/renewal request.
 *
 * `workerId` is deliberately not an allowed field: the worker is the
 * authenticated `subjectId`. Claiming takes ownership only from the verified
 * owner/tenant scope; a body assertion is cross-checked by the handler and
 * never grants access. A renewal must present the exact fencing version it
 * holds; a claim must not present one.
 */
export function parseAcquireWorkerLease(
  body: Record<string, unknown>,
): AcquireWorkerLeaseInput {
  assertKnownKeys(body, [
    "schemaVersion",
    "action",
    "taskId",
    "durationSeconds",
    "fencingVersion",
  ]);

  if (body["schemaVersion"] !== undefined) {
    const version = body["schemaVersion"];
    if (version !== "1" && version !== WORKER_LEASE_SCHEMA_VERSION) {
      throw new ValidationError(
        `schemaVersion must be "1" or ${WORKER_LEASE_SCHEMA_VERSION}`,
        "unsupported_api_version",
      );
    }
  }

  const action = body["action"];
  if (action !== "claim" && action !== "renew") {
    throw new ValidationError("action must be claim or renew");
  }
  const taskId = requireUuid(body["taskId"], "taskId");
  const durationSeconds = requireSafeInteger(body["durationSeconds"], "durationSeconds", {
    min: MIN_WORKER_LEASE_SECONDS,
    max: MAX_WORKER_LEASE_SECONDS,
  });

  const fencingVersion = optionalSafeInteger(
    body["fencingVersion"],
    "fencingVersion",
    0,
    { min: 1, max: 2_147_483_647 },
  );
  if (action === "renew") {
    if (fencingVersion === 0) {
      throw new ValidationError("fencingVersion is required to renew a lease");
    }
    return { action, taskId, durationSeconds, fencingVersion };
  }
  if (body["fencingVersion"] !== undefined) {
    throw new ValidationError("fencingVersion must not be supplied when claiming");
  }
  return { action, taskId, durationSeconds };
}

/**
 * Parse one execution-outcome request.
 *
 * The success claim is never trusted from the payload: `evidenceRef` is only a
 * bounded opaque pointer and the store refuses a `succeeded` outcome until a
 * trusted scoped outcome recorder can validate it. `failed` and `unknown` are
 * recordable because they assert no positive external effect.
 */
export function parseRecordExecutionOutcome(
  body: Record<string, unknown>,
): RecordExecutionOutcomeInput {
  assertKnownKeys(body, [
    "schemaVersion",
    "outcome",
    "expectedVersion",
    "evidenceRef",
    "idempotencyKey",
  ]);

  if (body["schemaVersion"] !== undefined) {
    const version = body["schemaVersion"];
    if (version !== "1" && version !== EXECUTION_OUTCOME_SCHEMA_VERSION) {
      throw new ValidationError(
        `schemaVersion must be "1" or ${EXECUTION_OUTCOME_SCHEMA_VERSION}`,
        "unsupported_api_version",
      );
    }
  }

  const outcome = body["outcome"];
  if (typeof outcome !== "string" || !(EXECUTION_OUTCOMES as readonly string[]).includes(outcome)) {
    throw new ValidationError("outcome must be succeeded, failed or unknown");
  }
  const expectedVersion = requireSafeInteger(
    body["expectedVersion"],
    "expectedVersion",
    { min: 0 },
  );
  const idempotencyKey = parseIdempotencyKey(body["idempotencyKey"]);

  const evidenceRef = optionalString(body["evidenceRef"], "evidenceRef", { max: 480 });
  if (outcome === "succeeded") {
    if (!isEvidenceRef(evidenceRef)) {
      throw new ValidationError(
        "a succeeded outcome requires a scheme-prefixed evidenceRef",
      );
    }
    return { outcome: "succeeded", expectedVersion, idempotencyKey, evidenceRef };
  }
  if (evidenceRef !== undefined) {
    throw new ValidationError("evidenceRef is only valid with a succeeded outcome");
  }
  return { outcome: outcome as ExecutionOutcome, expectedVersion, idempotencyKey };
}

function parseBudget(value: unknown): Record<string, unknown> | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return asObject(value);
}

function parseTransitionCheckpoint(
  value: unknown,
  pathRunId: string,
  nextVersion: number,
  expectedEventSequence: number,
): RunTransitionCheckpointInput | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  const body = asObject(value);
  assertKnownKeys(body, [
    "checkpointId",
    "runId",
    "stateVersion",
    "eventCursor",
    "digest",
    "stateRef",
  ]);
  const assertedRunId = optionalUuid(body["runId"], "checkpoint.runId");
  if (assertedRunId !== undefined && assertedRunId !== pathRunId) {
    throw new ValidationError("checkpoint belongs to a different run");
  }
  const stateVersion = optionalSafeInteger(
    body["stateVersion"],
    "checkpoint.stateVersion",
    nextVersion,
    { min: 0 },
  );
  if (stateVersion !== nextVersion) {
    throw new ValidationError("checkpoint.stateVersion must equal the committed state version");
  }
  const eventCursor = optionalSafeInteger(
    body["eventCursor"],
    "checkpoint.eventCursor",
    expectedEventSequence,
    { min: 1 },
  );
  if (eventCursor !== expectedEventSequence) {
    throw new ValidationError("checkpoint.eventCursor must equal the committed event sequence");
  }
  const digest = requireString(body["digest"], "checkpoint.digest", { max: 64 });
  if (!CHECKPOINT_DIGEST_PATTERN.test(digest)) {
    throw new ValidationError("checkpoint.digest must be 64 lowercase hex characters");
  }
  const stateRef = optionalString(body["stateRef"], "checkpoint.stateRef", { max: 480 });
  if (stateRef !== undefined && !OPAQUE_REFERENCE_PATTERN.test(stateRef)) {
    throw new ValidationError("checkpoint.stateRef must be a scheme-prefixed reference");
  }
  return {
    checkpointId: requireUuid(body["checkpointId"], "checkpoint.checkpointId"),
    stateVersion,
    eventCursor,
    digest,
    ...(stateRef === undefined ? {} : { stateRef }),
  };
}

function parseOptionalTimestamp(value: unknown, field: string): string | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  return parseTimestamp(value, field);
}

function canonicalJson(value: unknown): string {
  if (value === null) {
    return "null";
  }
  switch (typeof value) {
    case "string":
    case "boolean":
      return JSON.stringify(value);
    case "number":
      if (!Number.isFinite(value)) {
        throw new ValidationError("the canonical request contains a non-finite number");
      }
      return JSON.stringify(value);
    case "object": {
      if (Array.isArray(value)) {
        return `[${value.map(canonicalJson).join(",")}]`;
      }
      const entries = Object.entries(value as Record<string, unknown>)
        .sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0))
        .map(([key, entry]) => `${JSON.stringify(key)}:${canonicalJson(entry)}`);
      return `{${entries.join(",")}}`;
    }
    default:
      throw new ValidationError("the canonical request contains a non-JSON value");
  }
}

/**
 * Digest the exact normalized transition request, including identity and
 * idempotency key. Two requests replay only when this value is unchanged.
 */
export function runTransitionDigest(
  identity: WorkloadIdentity,
  runId: string,
  sessionId: string,
  input: RunTransitionInput,
): string {
  const document = {
    schemaVersion: RUN_TRANSITION_SCHEMA_VERSION,
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    sessionId,
    runId,
    currentState: input.currentState,
    nextState: input.nextState,
    expectedVersion: input.expectedVersion,
    nextVersion: input.expectedVersion + 1,
    expectedEventSequence: input.expectedEventSequence,
    event: {
      eventId: input.event.eventId,
      sessionId,
      runId,
      sequence: input.event.sequence,
      type: input.event.type,
      schemaVersion: "1",
      occurredAt: new Date(input.event.occurredAt).toISOString(),
      actor: input.event.actor ?? null,
      payloadRef: input.event.payloadRef ?? null,
    },
    checkpoint:
      input.checkpoint === undefined
        ? null
        : {
            checkpointId: input.checkpoint.checkpointId,
            runId,
            stateVersion: input.checkpoint.stateVersion,
            eventCursor: input.checkpoint.eventCursor,
            digest: input.checkpoint.digest,
            stateRef: input.checkpoint.stateRef ?? null,
          },
    idempotencyKey: input.idempotencyKey,
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/**
 * Digest the exact normalized execution-outcome request, including identity,
 * execution, linked invocation and idempotency key. A retry replays only when
 * this value is unchanged; a changed outcome/version/evidence path conflicts.
 */
export function executionOutcomeDigest(
  identity: WorkloadIdentity,
  executionId: string,
  invocationId: string,
  input: RecordExecutionOutcomeInput,
): string {
  const document = {
    schemaVersion: EXECUTION_OUTCOME_SCHEMA_VERSION,
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    executionId,
    invocationId,
    outcome: input.outcome,
    expectedVersion: input.expectedVersion,
    evidenceRef: input.evidenceRef ?? null,
    idempotencyKey: input.idempotencyKey,
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/**
 * Digest the exact trusted-evidence binding: identity scope, execution, linked
 * TOOL invocation, bounded evidence reference and evidence state. The recorder
 * stores this value and settlement recomputes it, so a row that was re-pointed
 * or had its state changed no longer matches and cannot authorize success.
 */
export function executionEvidenceDigest(
  identity: WorkloadIdentity,
  input: {
    readonly executionId: string;
    readonly invocationId: string;
    readonly evidenceRef: string;
    readonly state: EvidenceState;
  },
): string {
  const document = {
    schemaVersion: EXECUTION_EVIDENCE_SCHEMA_VERSION,
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    executionId: input.executionId,
    invocationId: input.invocationId,
    evidenceRef: input.evidenceRef,
    state: input.state,
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/**
 * Durable effect-journal transaction A (dream_build.md 12.4-12.5).
 *
 * The trusted runtime authorizes exactly one first effect attempt before any
 * consequential network call. Identity, scope, immutable proposal digest,
 * approval, live lease fence and a bounded single-use claim are revalidated and
 * committed together with the approval debit and the authorization event. Only
 * the host process supplies {@link TrustedEffectAuthority} and
 * {@link AuthorizeEffectAttemptInput}; nothing here is reachable from the HTTP
 * handler, the model or a provider callback.
 */
export const EFFECT_AUTHORIZATION_SCHEMA_VERSION = "yantra.effect-authorization.v1" as const;
export const EFFECT_CLAIM_SCHEMA_VERSION = "yantra.effect-claim.v1" as const;
export const EFFECT_AUTHORIZED_EVENT_TYPE = "effect.authorized" as const;

/** A dispatch claim is single-use and may never outlive these bounds. */
export const MAX_EFFECT_CLAIM_SECONDS = 30;

/**
 * Host-owned live policy version. It is sampled synchronously by the store
 * *inside* the admission transaction after every row lock, so the policy that
 * authorized the attempt is the one live at the admission instant. Timing never
 * comes from the host: the same database `clock_timestamp()` authority used by
 * lease acquisition is read after the locks.
 */
export interface TrustedEffectAuthoritySample {
  readonly policyVersion: string;
}

export interface TrustedEffectAuthority {
  sample(): TrustedEffectAuthoritySample;
}

/** Claim material minted by the trusted runtime before it is bound. */
export interface EffectClaimMaterial {
  readonly claimId: string;
  /** Canonical digest of the exact binding; the store recomputes and compares. */
  readonly dispatchClaimHash: string;
  readonly issuedAt: string;
  readonly expiresAt: string;
}

/**
 * Exact values a dispatch claim is bound to. The stored `dispatch_claim_hash`
 * is the canonical digest of this document, so a claim can only name one claim
 * UUID, owner/tenant scope, effect, execution, invocation, approval, attempt,
 * proposal, policy version, target/operation/account, immutable idempotency
 * reference, lease fence, worker and lifetime.
 */
export interface EffectClaimBinding {
  readonly claimId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly effectId: string;
  readonly runId: string;
  readonly taskId: string;
  readonly executionId: string;
  readonly invocationId: string;
  readonly approvalId: string;
  readonly attemptNumber: number;
  readonly proposalDigest: string;
  readonly policyVersion: string;
  readonly target: string;
  readonly operation: string;
  readonly accountRef: string | null;
  readonly idempotencyRef: string;
  readonly leaseId: string;
  readonly fencingVersion: number;
  readonly workerId: string;
  readonly issuedAt: string;
  readonly expiresAt: string;
}

export interface AuthorizeEffectAttemptInput {
  /** Exact pre-provisioned logical effect; absent is refused, never created. */
  readonly effectId: string;
  readonly runId: string;
  readonly taskId: string;
  /** Pre-provisioned tool execution whose PROPOSED state is the admission intent. */
  readonly executionId: string;
  readonly approvalId: string;
  readonly proposalDigest: string;
  readonly target: string;
  readonly operation: string;
  readonly accountRef?: string;
  readonly policyVersion: string;
  readonly idempotencyRef: string;
  /** Effect version / next-attempt index; transaction A only admits `0`. */
  readonly expectedVersion: number;
  readonly leaseId: string;
  readonly fencingVersion: number;
  readonly claim: EffectClaimMaterial;
  readonly eventId: string;
}

/** Committed transaction-A result. No external call has started. */
export interface StoredAuthorizedEffectAttempt {
  readonly effectId: string;
  readonly effectState: "AUTHORIZED";
  readonly attemptNumber: number;
  readonly invocationId: string;
  readonly executionId: string;
  readonly approvalId: string;
  readonly approvalConsumedAt: string;
  readonly dispatchClaimHash: string;
  readonly claimId: string;
  readonly claimIssuedAt: string;
  readonly claimExpiresAt: string;
  readonly policyVersion: string;
  readonly proposalDigest: string;
  readonly target: string;
  readonly operation: string;
  readonly accountRef: string | null;
  readonly idempotencyRef: string;
  readonly leaseId: string;
  readonly fencingVersion: number;
  readonly workerId: string;
  readonly eventId: string;
  readonly eventSequence: number;
  readonly committedVersion: number;
  readonly committedAt: string;
}

/**
 * Canonical digest of one claim binding. The trusted runtime mints the claim
 * over exactly this document and the store recomputes it under the admission
 * lock; a hash that covers fewer fields is refused rather than trusted.
 */
export function effectClaimDigest(binding: EffectClaimBinding): string {
  const document = {
    schemaVersion: EFFECT_CLAIM_SCHEMA_VERSION,
    claimId: binding.claimId,
    ownerId: binding.ownerId,
    tenantId: binding.tenantId,
    effectId: binding.effectId,
    runId: binding.runId,
    taskId: binding.taskId,
    executionId: binding.executionId,
    invocationId: binding.invocationId,
    approvalId: binding.approvalId,
    attemptNumber: binding.attemptNumber,
    proposalDigest: binding.proposalDigest,
    policyVersion: binding.policyVersion,
    target: binding.target,
    operation: binding.operation,
    accountRef: binding.accountRef,
    idempotencyRef: binding.idempotencyRef,
    leaseId: binding.leaseId,
    fencingVersion: binding.fencingVersion,
    workerId: binding.workerId,
    issuedAt: new Date(binding.issuedAt).toISOString(),
    expiresAt: new Date(binding.expiresAt).toISOString(),
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

function requireDigest(value: unknown, field: string): string {
  if (typeof value !== "string" || !CHECKPOINT_DIGEST_PATTERN.test(value)) {
    throw new ValidationError(`${field} must be a lowercase 64-character SHA-256 digest`);
  }
  return value;
}

function requireTimestamp(value: unknown, field: string): string {
  if (typeof value !== "string") {
    throw new ValidationError(`${field} must be an ISO-8601 timestamp`);
  }
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) {
    throw new ValidationError(`${field} must be an ISO-8601 timestamp`);
  }
  return parsed.toISOString();
}

/** Validate the trusted host payload before any database access. */
export function parseAuthorizeEffectAttempt(body: unknown): AuthorizeEffectAttemptInput {
  const record = asObject(body);
  assertKnownKeys(record, [
    "effectId",
    "runId",
    "taskId",
    "executionId",
    "approvalId",
    "proposalDigest",
    "target",
    "operation",
    "accountRef",
    "policyVersion",
    "idempotencyRef",
    "expectedVersion",
    "leaseId",
    "fencingVersion",
    "claim",
    "eventId",
  ]);
  const claim = asObject(record["claim"]);
  assertKnownKeys(claim, ["claimId", "dispatchClaimHash", "issuedAt", "expiresAt"]);
  return {
    effectId: requireUuid(record["effectId"], "effectId"),
    runId: requireUuid(record["runId"], "runId"),
    taskId: requireUuid(record["taskId"], "taskId"),
    executionId: requireUuid(record["executionId"], "executionId"),
    approvalId: requireUuid(record["approvalId"], "approvalId"),
    proposalDigest: requireDigest(record["proposalDigest"], "proposalDigest"),
    target: requireString(record["target"], "target", { max: 512 }),
    operation: requireString(record["operation"], "operation", { max: 128 }),
    accountRef: optionalString(record["accountRef"], "accountRef", { max: 256 }),
    policyVersion: requireString(record["policyVersion"], "policyVersion", { max: 128 }),
    idempotencyRef: requireString(record["idempotencyRef"], "idempotencyRef", { max: 128 }),
    expectedVersion: requireSafeInteger(record["expectedVersion"], "expectedVersion", { min: 0 }),
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fencingVersion: requireSafeInteger(record["fencingVersion"], "fencingVersion", { min: 1 }),
    claim: {
      claimId: requireUuid(claim["claimId"], "claim.claimId"),
      dispatchClaimHash: requireDigest(claim["dispatchClaimHash"], "claim.dispatchClaimHash"),
      issuedAt: requireTimestamp(claim["issuedAt"], "claim.issuedAt"),
      expiresAt: requireTimestamp(claim["expiresAt"], "claim.expiresAt"),
    },
    eventId: requireUuid(record["eventId"], "eventId"),
  };
}

/**
 * Durable effect-journal transaction B (dream_build.md 12.5, 13.4).
 *
 * Transaction A proves that one attempt was authorized; it never proves that
 * anything was dispatched. Transaction B binds the exact persisted A claim by
 * recomputing its canonical digest, revalidates the live policy, latest worker
 * fence, approval consumption and run/claim deadlines against the database clock
 * after every row lock, then redeems the single-use claim once and commits the
 * durable outbound intent with one ordered event. The external network call is
 * a separate step after this method returns; no executor, receipt or HTTP route
 * lives here.
 */
export const EFFECT_OUTBOUND_INTENT_SCHEMA_VERSION = "yantra.effect-outbound-intent.v1" as const;
export const EFFECT_REDEEMED_EVENT_TYPE = "effect.redeemed" as const;
/** Mirrors the Python effect contract's bounded attempt count. */
export const MAX_EFFECT_ATTEMPTS = 8;

/**
 * Trusted host input for one claim redemption. Every field is checked against
 * the persisted A rows; the claim material is bound by the stored digest, so a
 * changed claim UUID or lifetime cannot redeem.
 */
export interface RedeemEffectClaimInput {
  readonly effectId: string;
  readonly runId: string;
  readonly taskId: string;
  /** Pre-provisioned tool execution whose PROPOSED state is the A intent. */
  readonly executionId: string;
  readonly invocationId: string;
  readonly approvalId: string;
  /** This unit redeems only attempt 1; later attempts need separate authority. */
  readonly attemptNumber: number;
  readonly proposalDigest: string;
  readonly policyVersion: string;
  readonly target: string;
  readonly operation: string;
  readonly accountRef?: string;
  readonly idempotencyRef: string;
  readonly leaseId: string;
  readonly fencingVersion: number;
  readonly workerId: string;
  readonly claim: EffectClaimMaterial;
  readonly eventId: string;
}

/** Durable outbound intent committed before the external boundary is crossed. */
export interface StoredEffectOutboundIntent {
  readonly effectId: string;
  readonly invocationId: string;
  readonly attemptNumber: number;
  readonly claimDigest: string;
  readonly target: string;
  readonly operation: string;
  readonly idempotencyRef: string | null;
  readonly digest: string;
  readonly createdAt: string;
}

/** Committed transaction-B result. No external call has started. */
export interface StoredRedeemedEffectClaim {
  readonly effectId: string;
  readonly effectState: "IN_PROGRESS";
  readonly attemptNumber: number;
  readonly invocationId: string;
  readonly executionId: string;
  readonly approvalId: string;
  readonly claimId: string;
  readonly dispatchClaimHash: string;
  readonly claimIssuedAt: string;
  readonly claimExpiresAt: string;
  readonly policyVersion: string;
  readonly proposalDigest: string;
  readonly target: string;
  readonly operation: string;
  readonly accountRef: string | null;
  readonly idempotencyRef: string;
  readonly leaseId: string;
  readonly fencingVersion: number;
  readonly workerId: string;
  readonly dispatchedAt: string;
  readonly outboundIntent: StoredEffectOutboundIntent;
  readonly eventId: string;
  readonly eventSequence: number;
}

/**
 * Canonical digest of one outbound intent. It pins the attempt, invocation,
 * claim digest, destination, operation, immutable idempotency reference and the
 * committing database instant, so the persisted intent cannot be re-pointed.
 */
export function effectOutboundIntentDigest(intent: {
  readonly effectId: string;
  readonly invocationId: string;
  readonly attemptNumber: number;
  readonly claimDigest: string;
  readonly target: string;
  readonly operation: string;
  readonly idempotencyRef: string | null;
  readonly createdAt: string;
}): string {
  const document = {
    schemaVersion: EFFECT_OUTBOUND_INTENT_SCHEMA_VERSION,
    effectId: intent.effectId,
    invocationId: intent.invocationId,
    attemptNumber: intent.attemptNumber,
    claimDigest: intent.claimDigest,
    target: intent.target,
    operation: intent.operation,
    idempotencyRef: intent.idempotencyRef,
    createdAt: new Date(intent.createdAt).toISOString(),
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/** Validate the trusted transaction-B payload before any database access. */
export function parseRedeemEffectClaim(body: unknown): RedeemEffectClaimInput {
  const record = asObject(body);
  assertKnownKeys(record, [
    "effectId",
    "runId",
    "taskId",
    "executionId",
    "invocationId",
    "approvalId",
    "attemptNumber",
    "proposalDigest",
    "policyVersion",
    "target",
    "operation",
    "accountRef",
    "idempotencyRef",
    "leaseId",
    "fencingVersion",
    "workerId",
    "claim",
    "eventId",
  ]);
  const claim = asObject(record["claim"]);
  assertKnownKeys(claim, ["claimId", "dispatchClaimHash", "issuedAt", "expiresAt"]);
  return {
    effectId: requireUuid(record["effectId"], "effectId"),
    runId: requireUuid(record["runId"], "runId"),
    taskId: requireUuid(record["taskId"], "taskId"),
    executionId: requireUuid(record["executionId"], "executionId"),
    invocationId: requireUuid(record["invocationId"], "invocationId"),
    approvalId: requireUuid(record["approvalId"], "approvalId"),
    attemptNumber: requireSafeInteger(record["attemptNumber"], "attemptNumber", {
      min: 1,
      max: MAX_EFFECT_ATTEMPTS,
    }),
    proposalDigest: requireDigest(record["proposalDigest"], "proposalDigest"),
    policyVersion: requireString(record["policyVersion"], "policyVersion", { max: 128 }),
    target: requireString(record["target"], "target", { max: 512 }),
    operation: requireString(record["operation"], "operation", { max: 128 }),
    accountRef: optionalString(record["accountRef"], "accountRef", { max: 256 }),
    idempotencyRef: requireString(record["idempotencyRef"], "idempotencyRef", { max: 128 }),
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fencingVersion: requireSafeInteger(record["fencingVersion"], "fencingVersion", { min: 1 }),
    workerId: requireString(record["workerId"], "workerId", { max: 256 }),
    claim: {
      claimId: requireUuid(claim["claimId"], "claim.claimId"),
      dispatchClaimHash: requireDigest(claim["dispatchClaimHash"], "claim.dispatchClaimHash"),
      issuedAt: requireTimestamp(claim["issuedAt"], "claim.issuedAt"),
      expiresAt: requireTimestamp(claim["expiresAt"], "claim.expiresAt"),
    },
    eventId: requireUuid(record["eventId"], "eventId"),
  };
}

/**
 * Durable effect-journal transaction C (dream_build.md 12.5, 13.4).
 *
 * Transaction B committed the exact outbound intent but proved nothing about the
 * external effect. Transaction C is the receipt commit after the boundary: it
 * re-reads the persisted B intent, requires durable host-owned evidence, and
 * atomically stores the minimal receipt, attempt/effect settlement, one ordered
 * event and the batch cursor/CAS. A byte-identical retry returns the committed
 * result; a distinct disposition for the same attempt is a conflict. Unknown is
 * never advanced. No external call, executor, retry or HTTP route lives here.
 */
export const EFFECT_EVIDENCE_SCHEMA_VERSION = "yantra.effect-evidence.v1" as const;
export const EFFECT_SETTLEMENT_SCHEMA_VERSION = "yantra.effect-settlement.v1" as const;
export const EFFECT_SETTLED_EVENT_TYPE = "effect.settled" as const;

/** What a bounded receipt can prove; acceptance is not confirmation. */
export const EFFECT_EVIDENCE_KINDS = [
  "provider_acknowledged",
  "provider_confirmed",
  "provider_rejected",
  "pre_dispatch_failed",
  "dispatch_uncertain",
] as const;
export type EffectEvidenceKind = (typeof EFFECT_EVIDENCE_KINDS)[number];

/** Distinct settlement dispositions from dream_build.md 12.5. */
export const EFFECT_OUTCOMES = ["accepted", "confirmed", "partial", "failed", "unknown"] as const;
export type EffectOutcome = (typeof EFFECT_OUTCOMES)[number];

/** Bounded reason an outcome remains unknown and requires reconciliation. */
export const EFFECT_UNCERTAINTY_REASONS = [
  "outbound_acceptance_unknown",
  "receipt_not_recorded",
  "reconciliation_unavailable",
  "fence_lost_during_dispatch",
] as const;
export type EffectUncertaintyReason = (typeof EFFECT_UNCERTAINTY_REASONS)[number];

/** Direct port of the Python `_OUTCOME_EVIDENCE` table. */
export const EFFECT_OUTCOME_EVIDENCE: Readonly<Record<EffectOutcome, readonly EffectEvidenceKind[]>> =
  Object.freeze({
    accepted: ["provider_acknowledged"],
    confirmed: ["provider_confirmed"],
    partial: ["provider_acknowledged", "provider_confirmed"],
    failed: ["pre_dispatch_failed", "provider_rejected"],
    unknown: ["dispatch_uncertain"],
  });

/** The stored enum label for each wire outcome; never caller-chosen. */
export const EFFECT_OUTCOME_EFFECT_STATE: Readonly<
  Record<EffectOutcome, "ACCEPTED" | "CONFIRMED" | "PARTIAL" | "FAILED" | "UNKNOWN">
> = Object.freeze({
  accepted: "ACCEPTED",
  confirmed: "CONFIRMED",
  partial: "PARTIAL",
  failed: "FAILED",
  unknown: "UNKNOWN",
});

const PROVIDER_REFERENCE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;

/**
 * Host-owned input for one piece of durable effect evidence. Only the host
 * process can call the recorder; the store derives the canonical digest itself,
 * so a caller can neither invent a trust flag nor re-point an evidence row.
 */
export interface RecordEffectEvidenceInput {
  readonly effectId: string;
  readonly attemptNumber: number;
  readonly invocationId: string;
  readonly kind: EffectEvidenceKind;
  /** Bounded scheme-prefixed reference; never raw provider payload. */
  readonly evidenceRef: string;
  readonly providerReference?: string;
  readonly observedAt: string;
  readonly recorderRef: string;
}

export interface StoredEffectEvidence {
  readonly evidenceId: string;
  readonly effectId: string;
  readonly attemptNumber: number;
  readonly invocationId: string;
  readonly kind: EffectEvidenceKind;
  readonly evidenceRef: string;
  readonly evidenceDigest: string;
  readonly providerReference: string | null;
  readonly observedAt: string;
  readonly recorderRef: string;
  readonly recordedAt: string;
}

/** One batch-continuation CAS declared with a settlement. */
export interface EffectBatchContinuationInput {
  readonly runId: string;
  readonly responseDigest: string;
  readonly proposalDigests: readonly string[];
  readonly nextPosition: number;
  readonly pendingApprovalId?: string;
}

/** Trusted transaction-C input for one known attempt. */
export interface SettleEffectAttemptInput {
  readonly effectId: string;
  readonly runId: string;
  readonly taskId: string;
  readonly attemptNumber: number;
  readonly invocationId: string;
  /** The exact claim / outbound-intent digest committed by transaction B. */
  readonly claimDigest: string;
  readonly outcome: EffectOutcome;
  readonly settledAt: string;
  readonly uncertaintyReason?: EffectUncertaintyReason;
  readonly continuation?: EffectBatchContinuationInput;
  readonly eventId: string;
}

export interface StoredEffectSettlementEvidence {
  readonly kind: EffectEvidenceKind;
  readonly evidenceRef: string;
  readonly evidenceDigest: string;
  readonly providerReference: string | null;
  readonly observedAt: string;
}

/** Committed transaction-C result: receipt, settlement and cursor. */
export interface StoredEffectSettlement {
  readonly effectId: string;
  readonly effectState: "ACCEPTED" | "CONFIRMED" | "PARTIAL" | "FAILED" | "UNKNOWN";
  readonly attemptNumber: number;
  readonly invocationId: string;
  readonly outcome: EffectOutcome;
  readonly evidence: StoredEffectSettlementEvidence;
  readonly uncertaintyReason: EffectUncertaintyReason | null;
  readonly settledAt: string;
  readonly receiptDigest: string;
  readonly requestDigest: string;
  readonly eventId: string;
  readonly eventSequence: number;
  readonly cursor: number;
  readonly committedAt: string;
  /** True only when a byte-identical settlement was already committed. */
  readonly replayed: boolean;
}

/**
 * Canonical digest of one evidence row. It pins the scope, effect attempt,
 * invocation, kind, bounded reference, provider reference and observed instant.
 */
export function effectEvidenceDigest(
  identity: WorkloadIdentity,
  input: {
    readonly effectId: string;
    readonly attemptNumber: number;
    readonly invocationId: string;
    readonly kind: EffectEvidenceKind;
    readonly evidenceRef: string;
    readonly providerReference: string | null;
    readonly observedAt: string;
  },
): string {
  const document = {
    schemaVersion: EFFECT_EVIDENCE_SCHEMA_VERSION,
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    effectId: input.effectId,
    attemptNumber: input.attemptNumber,
    invocationId: input.invocationId,
    kind: input.kind,
    evidenceRef: input.evidenceRef,
    providerReference: input.providerReference,
    observedAt: new Date(input.observedAt).toISOString(),
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/** Canonical digest of one settlement receipt, independent of the request. */
export function effectSettlementReceiptDigest(input: {
  readonly effectId: string;
  readonly invocationId: string;
  readonly attemptNumber: number;
  readonly claimDigest: string;
  readonly outcome: EffectOutcome;
  readonly evidence: {
    readonly kind: EffectEvidenceKind;
    readonly evidenceDigest: string;
    readonly observedAt: string;
    readonly providerReference: string | null;
  };
  readonly uncertaintyReason: EffectUncertaintyReason | null;
  readonly settledAt: string;
}): string {
  const document = {
    schemaVersion: EFFECT_SETTLEMENT_SCHEMA_VERSION,
    effectId: input.effectId,
    invocationId: input.invocationId,
    attemptNumber: input.attemptNumber,
    claimDigest: input.claimDigest,
    outcome: input.outcome,
    evidence: {
      kind: input.evidence.kind,
      evidenceDigest: input.evidence.evidenceDigest,
      observedAt: new Date(input.evidence.observedAt).toISOString(),
      providerReference: input.evidence.providerReference,
    },
    uncertaintyReason: input.uncertaintyReason,
    settledAt: new Date(input.settledAt).toISOString(),
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/**
 * Canonical digest of the whole settlement request, including the persisted
 * binding and the optional continuation CAS. It is stored beside the committed
 * receipt so a repeated call can only return its own original result.
 */
export function effectSettlementRequestDigest(
  identity: WorkloadIdentity,
  input: {
    readonly effectId: string;
    readonly runId: string;
    readonly taskId: string;
    readonly attemptNumber: number;
    readonly invocationId: string;
    readonly claimDigest: string;
    readonly outcome: EffectOutcome;
    readonly settledAt: string;
    readonly uncertaintyReason?: EffectUncertaintyReason;
    readonly continuation?: EffectBatchContinuationInput;
    readonly eventId: string;
  },
  binding: {
    readonly target: string;
    readonly operation: string;
    readonly accountRef: string | null;
    readonly policyVersion: string;
    readonly idempotencyRef: string;
  },
  receiptDigest: string,
): string {
  const continuation = input.continuation;
  const document = {
    schemaVersion: EFFECT_SETTLEMENT_SCHEMA_VERSION,
    transaction: "settle_attempt",
    ownerId: identity.ownerId,
    tenantId: identity.tenantId,
    effectId: input.effectId,
    runId: input.runId,
    taskId: input.taskId,
    attemptNumber: input.attemptNumber,
    invocationId: input.invocationId,
    claimDigest: input.claimDigest,
    binding,
    receiptDigest,
    continuation:
      continuation === undefined
        ? null
        : {
            runId: continuation.runId,
            responseDigest: continuation.responseDigest,
            proposalDigests: [...continuation.proposalDigests],
            nextPosition: continuation.nextPosition,
            pendingApprovalId: continuation.pendingApprovalId ?? null,
          },
    eventId: input.eventId,
  };
  return createHash("sha256").update(canonicalJson(document)).digest("hex");
}

/** Validate the trusted evidence payload before any database access. */
export function parseRecordEffectEvidence(body: unknown): RecordEffectEvidenceInput {
  const record = asObject(body);
  assertKnownKeys(record, [
    "effectId",
    "attemptNumber",
    "invocationId",
    "kind",
    "evidenceRef",
    "providerReference",
    "observedAt",
    "recorderRef",
  ]);
  const kind = record["kind"];
  if (typeof kind !== "string" || !(EFFECT_EVIDENCE_KINDS as readonly string[]).includes(kind)) {
    throw new ValidationError("kind must be a known effect evidence kind");
  }
  if (!isEvidenceRef(record["evidenceRef"])) {
    throw new ValidationError("evidenceRef must be a bounded scheme-prefixed reference");
  }
  const providerReference = optionalString(record["providerReference"], "providerReference", {
    max: 128,
  });
  if (providerReference !== undefined && !PROVIDER_REFERENCE_PATTERN.test(providerReference)) {
    throw new ValidationError("providerReference must be a bounded provider-safe reference");
  }
  if (kind === "pre_dispatch_failed" && providerReference !== undefined) {
    throw new ValidationError("pre-dispatch failure evidence cannot reference a provider message");
  }
  return {
    effectId: requireUuid(record["effectId"], "effectId"),
    attemptNumber: requireSafeInteger(record["attemptNumber"], "attemptNumber", {
      min: 1,
      max: MAX_EFFECT_ATTEMPTS,
    }),
    invocationId: requireUuid(record["invocationId"], "invocationId"),
    kind: kind as EffectEvidenceKind,
    evidenceRef: record["evidenceRef"],
    providerReference,
    observedAt: requireTimestamp(record["observedAt"], "observedAt"),
    recorderRef: requireRecorderRef(record["recorderRef"], "recorderRef"),
  };
}

/** Validate the trusted transaction-C payload before any database access. */
export function parseSettleEffectAttempt(body: unknown): SettleEffectAttemptInput {
  const record = asObject(body);
  assertKnownKeys(record, [
    "effectId",
    "runId",
    "taskId",
    "attemptNumber",
    "invocationId",
    "claimDigest",
    "outcome",
    "settledAt",
    "uncertaintyReason",
    "continuation",
    "eventId",
  ]);
  const outcome = record["outcome"];
  if (typeof outcome !== "string" || !(EFFECT_OUTCOMES as readonly string[]).includes(outcome)) {
    throw new ValidationError("outcome must be a known settlement disposition");
  }
  const reason = record["uncertaintyReason"];
  if (reason !== undefined) {
    if (
      typeof reason !== "string" ||
      !(EFFECT_UNCERTAINTY_REASONS as readonly string[]).includes(reason)
    ) {
      throw new ValidationError("uncertaintyReason must be a known bounded reason");
    }
  }
  if (outcome === "unknown" && reason === undefined) {
    throw new ValidationError("unknown outcomes require an uncertainty reason");
  }
  if (outcome !== "unknown" && reason !== undefined) {
    throw new ValidationError("only unknown outcomes carry an uncertainty reason");
  }

  let continuation: EffectBatchContinuationInput | undefined;
  if (record["continuation"] !== undefined) {
    const raw = asObject(record["continuation"]);
    assertKnownKeys(raw, [
      "runId",
      "responseDigest",
      "proposalDigests",
      "nextPosition",
      "pendingApprovalId",
    ]);
    const proposals = raw["proposalDigests"];
    if (!Array.isArray(proposals) || proposals.length === 0 || proposals.length > 64) {
      throw new ValidationError("continuation.proposalDigests must be a bounded non-empty list");
    }
    const digests = proposals.map((value, index) =>
      requireDigest(value, `continuation.proposalDigests[${index}]`),
    );
    const nextPosition = requireSafeInteger(raw["nextPosition"], "continuation.nextPosition", {
      min: 1,
      max: digests.length,
    });
    continuation = {
      runId: requireUuid(raw["runId"], "continuation.runId"),
      responseDigest: requireDigest(raw["responseDigest"], "continuation.responseDigest"),
      proposalDigests: digests,
      nextPosition,
      pendingApprovalId: optionalUuid(raw["pendingApprovalId"], "continuation.pendingApprovalId"),
    };
  }

  return {
    effectId: requireUuid(record["effectId"], "effectId"),
    runId: requireUuid(record["runId"], "runId"),
    taskId: requireUuid(record["taskId"], "taskId"),
    attemptNumber: requireSafeInteger(record["attemptNumber"], "attemptNumber", {
      min: 1,
      max: MAX_EFFECT_ATTEMPTS,
    }),
    invocationId: requireUuid(record["invocationId"], "invocationId"),
    claimDigest: requireDigest(record["claimDigest"], "claimDigest"),
    outcome: outcome as EffectOutcome,
    settledAt: requireTimestamp(record["settledAt"], "settledAt"),
    uncertaintyReason: reason as EffectUncertaintyReason | undefined,
    continuation,
    eventId: requireUuid(record["eventId"], "eventId"),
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

/**
 * Bounded keyword memory search (dream_build.md 12.6, 14.2-14.4).
 *
 * The metadata schema stores only a protected `contentRef`; it is never a
 * searchable corpus. This wire contract therefore carries a query and bounded
 * filters but no content, locator or authority. A host-owned retrieval port
 * (see `MemorySearchStore`) is the only thing that can resolve *current*
 * protected content, and the handler fails closed when that port is absent.
 * Only the portable keyword strategy is accepted; optional vectors and any
 * external embedding call are deliberately out of scope.
 */
export interface MemorySearchTimeFilter {
  readonly after?: string;
  readonly before?: string;
}

export interface MemorySearchInput {
  readonly query: string;
  readonly allowedKinds?: readonly string[];
  readonly scopeRefs?: readonly string[];
  readonly maxResults: number;
  readonly tokenBudget: number;
  readonly timeFilter?: MemorySearchTimeFilter;
  readonly searchStrategy: "keyword";
}

/** Wire hit shape. It never carries a locator, owner/tenant or raw metadata. */
export interface MemorySearchHit {
  readonly recordId: string;
  readonly score: number;
  readonly scoreType: "keyword";
  readonly sourceRefs: readonly string[];
  readonly snippet: string;
  readonly confidence: number | null;
}

/**
 * One host-verified candidate from the protected retrieval port.
 *
 * `ownerId`, `tenantId`, `retentionActive` and `expiresAt` are internal scope
 * and policy evidence the handler re-checks against the authenticated identity;
 * they are never echoed on the wire. A port that cannot prove current scope,
 * provenance, retention and expiry for a hit must omit it or fail.
 */
export interface StoredMemorySearchHit {
  readonly recordId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly score: number;
  readonly scoreType: "keyword";
  readonly sourceRefs: readonly string[];
  readonly snippet: string;
  readonly confidence: number | null;
  readonly retentionActive: boolean;
  readonly expiresAt: string | null;
}

/** Result of one protected keyword retrieval. `purpose` is informational only. */
export interface StoredMemorySearchResult {
  readonly hits: readonly StoredMemorySearchHit[];
  readonly purpose: string;
}

const MEMORY_KIND_PATTERN = /^[a-z][a-z0-9_.-]{0,63}$/;
const MEMORY_QUERY_CONTROL_PATTERN = /[\u0000-\u001f\u007f]/;

function parseMemoryQuery(value: unknown): string {
  const query = requireString(value, "query", { max: MAX_MEMORY_QUERY_CHARS });
  if (query.trim().length === 0) {
    throw new ValidationError("query must contain at least one non-whitespace character");
  }
  if (MEMORY_QUERY_CONTROL_PATTERN.test(query)) {
    throw new ValidationError("query must not contain control characters");
  }
  return query;
}

function parseMemoryKinds(value: unknown): readonly string[] | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  if (!Array.isArray(value) || value.length === 0 || value.length > MAX_MEMORY_KINDS) {
    throw new ValidationError(`allowedKinds must be a non-empty list of at most ${MAX_MEMORY_KINDS}`);
  }
  const kinds = new Set<string>();
  for (const entry of value) {
    if (typeof entry !== "string" || !MEMORY_KIND_PATTERN.test(entry)) {
      throw new ValidationError("allowedKinds entries must be bounded lowercase identifiers");
    }
    kinds.add(entry);
  }
  return [...kinds];
}

function parseMemoryScopeRefs(value: unknown): readonly string[] | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  if (!Array.isArray(value) || value.length === 0 || value.length > MAX_MEMORY_SCOPE_REFS) {
    throw new ValidationError(
      `scopeRefs must be a non-empty list of at most ${MAX_MEMORY_SCOPE_REFS}`,
    );
  }
  const refs = new Set<string>();
  for (const entry of value) {
    if (!isEvidenceRef(entry)) {
      throw new ValidationError("scopeRefs entries must be bounded scheme-prefixed references");
    }
    refs.add(entry);
  }
  return [...refs];
}

function parseMemoryTimeFilter(value: unknown): MemorySearchTimeFilter | undefined {
  if (value === undefined || value === null) {
    return undefined;
  }
  const body = asObject(value);
  assertKnownKeys(body, ["after", "before"]);
  const after = parseOptionalTimestamp(body["after"], "timeFilter.after");
  const before = parseOptionalTimestamp(body["before"], "timeFilter.before");
  if (after === undefined && before === undefined) {
    throw new ValidationError("timeFilter must declare after and/or before");
  }
  if (after !== undefined && before !== undefined && Date.parse(after) > Date.parse(before)) {
    throw new ValidationError("timeFilter.after must not be later than timeFilter.before");
  }
  return {
    ...(after === undefined ? {} : { after }),
    ...(before === undefined ? {} : { before }),
  };
}

/**
 * Parse one bounded owner-scoped keyword search request.
 *
 * Identity is never accepted here: owner and tenant come from the verified
 * credential. A body assertion is cross-checked by the handler and only ever
 * rejects. Unknown fields are rejected so a caller cannot smuggle an unintended
 * content, embedding or authority field.
 */
export function parseMemorySearch(body: Record<string, unknown>): MemorySearchInput {
  assertKnownKeys(body, [
    "schemaVersion",
    "query",
    "allowedKinds",
    "scopeRefs",
    "maxResults",
    "tokenBudget",
    "timeFilter",
    "searchStrategy",
  ]);

  if (body["schemaVersion"] !== undefined) {
    const version = body["schemaVersion"];
    if (version !== "1" && version !== MEMORY_SEARCH_SCHEMA_VERSION) {
      throw new ValidationError(
        `schemaVersion must be "1" or ${MEMORY_SEARCH_SCHEMA_VERSION}`,
        "unsupported_api_version",
      );
    }
  }

  const searchStrategy = body["searchStrategy"] ?? "keyword";
  if (searchStrategy !== "keyword") {
    throw new ValidationError(
      "searchStrategy must be keyword; vector and external retrieval are not implemented",
    );
  }

  const allowedKinds = parseMemoryKinds(body["allowedKinds"]);
  const scopeRefs = parseMemoryScopeRefs(body["scopeRefs"]);
  const timeFilter = parseMemoryTimeFilter(body["timeFilter"]);

  return {
    query: parseMemoryQuery(body["query"]),
    ...(allowedKinds === undefined ? {} : { allowedKinds }),
    ...(scopeRefs === undefined ? {} : { scopeRefs }),
    maxResults: requireSafeInteger(body["maxResults"], "maxResults", {
      min: 1,
      max: MAX_MEMORY_RESULTS,
    }),
    tokenBudget: requireSafeInteger(body["tokenBudget"], "tokenBudget", {
      min: MIN_MEMORY_TOKEN_BUDGET,
      max: MAX_MEMORY_TOKEN_BUDGET,
    }),
    ...(timeFilter === undefined ? {} : { timeFilter }),
    searchStrategy: "keyword",
  };
}

/**
 * Distributed coordination contract (dream_build.md 26.2, 26.5).
 *
 * These are the wire shapes for the PostgreSQL-authoritative `LeaseStore`
 * port. They mirror the frozen Python contracts in `yantra.distributed.models`
 * and the typed CAS codes in `yantra.distributed.store`; mutations always
 * answer 200 with a typed `code` (including stale fence, expired lease and
 * duplicate claim) rather than an HTTP conflict.
 */
export const COORDINATION_SCHEMA_VERSION = "yantra.coordination.v1" as const;

export const COORDINATION_CODES = [
  "ok",
  "task_not_found",
  "task_not_claimable",
  "duplicate_claim",
  "blocked_unknown_effect",
  "stale_fence",
  "lease_expired",
  "task_cancelled",
  "deadline_exceeded",
  "duplicate_effect",
  "effect_not_found",
  "effect_not_in_flight",
  "effect_not_unknown",
  "in_flight_effects",
] as const;
export type CoordinationCode = (typeof COORDINATION_CODES)[number];

export const COORDINATION_TASK_STATUSES = [
  "pending",
  "leased",
  "reconciliation_required",
  "completed",
  "cancelled",
] as const;
export type CoordinationTaskStatus = (typeof COORDINATION_TASK_STATUSES)[number];

export const COORDINATION_LEASE_STATES = [
  "active",
  "expired",
  "released",
  "cancelled",
] as const;
export type CoordinationLeaseState = (typeof COORDINATION_LEASE_STATES)[number];

export const COORDINATION_EFFECT_STATES = [
  "in_flight",
  "succeeded",
  "failed",
  "outcome_unknown",
  "not_executed",
] as const;
export type CoordinationEffectState = (typeof COORDINATION_EFFECT_STATES)[number];

export const COORDINATION_RESOLUTIONS = ["succeeded", "failed", "not_executed"] as const;
export type CoordinationResolution = (typeof COORDINATION_RESOLUTIONS)[number];

export const COORDINATION_EFFECT_OUTCOMES = ["succeeded", "failed"] as const;
export type CoordinationEffectOutcome = (typeof COORDINATION_EFFECT_OUTCOMES)[number];

export interface CoordinationResourceVector {
  readonly execution: number;
  readonly memoryBytes: number;
  readonly cpuMillicores: number;
  readonly diskBytes: number;
  readonly providerRequests: number;
  readonly workerSlots: number;
}

export interface CoordinationArtifactRef {
  readonly artifactId: string;
  readonly uri: string;
  readonly sha256: string;
  readonly expiresAt: number;
  readonly scope: string;
  readonly lineage: readonly string[];
}

export interface CoordinationTaskDefinition {
  readonly ownerId: string;
  readonly runId: string;
  readonly taskId: string;
  readonly definitionDigest: string;
  readonly allowedTools: readonly string[];
  readonly resourceReservation: CoordinationResourceVector;
  readonly deadline: number;
  readonly policyEpoch: number;
  readonly artifactRefs: readonly CoordinationArtifactRef[];
  readonly requiredCapabilities: readonly string[];
}

export interface CoordinationLeaseView {
  readonly leaseId: string;
  readonly taskId: string;
  readonly workerId: string;
  readonly fence: number;
  readonly state: CoordinationLeaseState;
  readonly claimedAt: number;
  readonly expiresAt: number;
}

export interface CoordinationEffectRecord {
  readonly effectId: string;
  readonly taskId: string;
  readonly leaseId: string;
  readonly fence: number;
  readonly state: CoordinationEffectState;
  readonly authorizedAt: number;
  readonly resolvedAt: number | null;
}

export interface CoordinationTaskRecord {
  readonly taskId: string;
  readonly definition: CoordinationTaskDefinition;
  readonly fence: number;
  readonly status: CoordinationTaskStatus;
  readonly lease: CoordinationLeaseView | null;
  readonly resultDigest: string | null;
  readonly createdAt: number;
  readonly updatedAt: number;
}

export interface RegisterCoordinationTaskInput {
  readonly definition: CoordinationTaskDefinition;
  readonly now: number;
}

export interface ClaimCoordinationTaskInput {
  readonly workerId: string;
  readonly leaseId: string;
  readonly now: number;
  readonly leaseTtl: number;
}

export interface RenewCoordinationLeaseInput {
  readonly leaseId: string;
  readonly fence: number;
  readonly now: number;
  readonly leaseTtl: number;
}

export interface AuthorizeCoordinationEffectInput {
  readonly leaseId: string;
  readonly fence: number;
  readonly effectId: string;
  readonly now: number;
}

export interface RecordCoordinationEffectOutcomeInput extends AuthorizeCoordinationEffectInput {
  readonly outcome: CoordinationEffectOutcome;
}

export interface SettleCoordinationTaskInput {
  readonly leaseId: string;
  readonly fence: number;
  readonly resultDigest: string;
  readonly now: number;
}

export interface CancelCoordinationTaskInput {
  readonly now: number;
}

export interface ExpireCoordinationInput {
  readonly now: number;
}

export interface ReconcileCoordinationEffectInput {
  readonly effectId: string;
  readonly resolution: CoordinationResolution;
  readonly now: number;
}

export interface CoordinationClaimResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly lease: CoordinationLeaseView | null;
}

export interface CoordinationLeaseResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly lease: CoordinationLeaseView | null;
}

export interface CoordinationEffectResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly effect: CoordinationEffectRecord | null;
}

export interface CoordinationSettleResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly unknownEffects: readonly CoordinationEffectRecord[];
}

export interface CoordinationCancelResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly cancelledLease: CoordinationLeaseView | null;
}

export interface CoordinationExpireResult {
  readonly expiredLeases: readonly CoordinationLeaseView[];
  readonly unknownEffects: readonly CoordinationEffectRecord[];
  readonly tasks: readonly CoordinationTaskRecord[];
}

export interface CoordinationReconcileResult {
  readonly code: CoordinationCode;
  readonly task: CoordinationTaskRecord | null;
  readonly effect: CoordinationEffectRecord | null;
}

function requireFiniteNumber(
  value: unknown,
  field: string,
  { min = -Number.MAX_VALUE, minExclusive = false }: { min?: number; minExclusive?: boolean } = {},
): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ValidationError(`${field} must be a finite number`);
  }
  if (minExclusive ? value <= min : value < min) {
    throw new ValidationError(`${field} is out of range`);
  }
  return value;
}

function requireNonEmptyStringArray(value: unknown, field: string): readonly string[] {
  if (!Array.isArray(value) || value.length > 256) {
    throw new ValidationError(`${field} must be an array of at most 256 strings`);
  }
  return value.map((entry, index) => requireString(entry, `${field}[${index}]`, { max: 256 }));
}

function parseCoordinationResourceVector(value: unknown, field: string): CoordinationResourceVector {
  const record = asObject(value);
  assertKnownKeys(record, [
    "execution",
    "memoryBytes",
    "cpuMillicores",
    "diskBytes",
    "providerRequests",
    "workerSlots",
  ]);
  const dimension = (name: string): number => {
    const raw = record[name] ?? 0;
    return requireSafeInteger(raw, `${field}.${name}`, { min: 0 });
  };
  return {
    execution: dimension("execution"),
    memoryBytes: dimension("memoryBytes"),
    cpuMillicores: dimension("cpuMillicores"),
    diskBytes: dimension("diskBytes"),
    providerRequests: dimension("providerRequests"),
    workerSlots: dimension("workerSlots"),
  };
}

function parseCoordinationArtifactRefs(value: unknown, field: string): readonly CoordinationArtifactRef[] {
  if (value === undefined) {
    return [];
  }
  if (!Array.isArray(value) || value.length > 64) {
    throw new ValidationError(`${field} must be an array of at most 64 artifacts`);
  }
  return value.map((entry, index) => {
    const item = asObject(entry);
    assertKnownKeys(item, ["artifactId", "uri", "sha256", "expiresAt", "scope", "lineage"]);
    const lineageRaw = item["lineage"] ?? [];
    if (!Array.isArray(lineageRaw) || lineageRaw.length > 64) {
      throw new ValidationError(`${field}[${index}].lineage must be an array of at most 64 strings`);
    }
    const sha256 = requireString(item["sha256"], `${field}[${index}].sha256`, { max: 64 });
    if (!/^[0-9a-f]{64}$/.test(sha256)) {
      throw new ValidationError(`${field}[${index}].sha256 must be 64 lowercase hex characters`);
    }
    return {
      artifactId: requireString(item["artifactId"], `${field}[${index}].artifactId`, { max: 128 }),
      uri: requireString(item["uri"], `${field}[${index}].uri`, { max: 1024 }),
      sha256,
      expiresAt: requireFiniteNumber(item["expiresAt"], `${field}[${index}].expiresAt`, { min: 0 }),
      scope: requireString(item["scope"], `${field}[${index}].scope`, { max: 128 }),
      lineage: lineageRaw.map((ref, refIndex) =>
        requireString(ref, `${field}[${index}].lineage[${refIndex}]`, { max: 256 }),
      ),
    };
  });
}

export function parseCoordinationTaskDefinition(
  value: unknown,
  field = "definition",
): CoordinationTaskDefinition {
  const record = asObject(value);
  assertKnownKeys(record, [
    "ownerId",
    "runId",
    "taskId",
    "definitionDigest",
    "allowedTools",
    "resourceReservation",
    "deadline",
    "policyEpoch",
    "artifactRefs",
    "requiredCapabilities",
  ]);
  const ownerId = requireUuid(record["ownerId"], `${field}.ownerId`);
  const reservation = parseCoordinationResourceVector(
    record["resourceReservation"],
    `${field}.resourceReservation`,
  );
  if (
    reservation.execution === 0 &&
    reservation.memoryBytes === 0 &&
    reservation.cpuMillicores === 0 &&
    reservation.diskBytes === 0 &&
    reservation.providerRequests === 0 &&
    reservation.workerSlots === 0
  ) {
    throw new ValidationError(`${field}.resourceReservation must reserve at least one resource`);
  }
  return {
    ownerId,
    runId: requireUuid(record["runId"], `${field}.runId`),
    taskId: requireUuid(record["taskId"], `${field}.taskId`),
    definitionDigest: requireString(record["definitionDigest"], `${field}.definitionDigest`, { max: 128 }),
    allowedTools: record["allowedTools"] === undefined
      ? []
      : requireNonEmptyStringArray(record["allowedTools"], `${field}.allowedTools`),
    resourceReservation: reservation,
    deadline: requireFiniteNumber(record["deadline"], `${field}.deadline`, {
      min: 0,
      minExclusive: true,
    }),
    policyEpoch: requireSafeInteger(record["policyEpoch"] ?? 0, `${field}.policyEpoch`, { min: 0 }),
    artifactRefs: parseCoordinationArtifactRefs(record["artifactRefs"], `${field}.artifactRefs`),
    requiredCapabilities: record["requiredCapabilities"] === undefined
      ? []
      : requireNonEmptyStringArray(record["requiredCapabilities"], `${field}.requiredCapabilities`),
  };
}

function parseNow(record: Record<string, unknown>): number {
  return requireFiniteNumber(record["now"], "now");
}

function parseFence(value: unknown, field = "fence"): number {
  return requireSafeInteger(value, field, { min: 1, max: 2_147_483_647 });
}

export function parseRegisterCoordinationTask(body: unknown): RegisterCoordinationTaskInput {
  const record = asObject(body);
  assertKnownKeys(record, ["definition", "now"]);
  return { definition: parseCoordinationTaskDefinition(record["definition"]), now: parseNow(record) };
}

export function parseClaimCoordinationTask(body: unknown): ClaimCoordinationTaskInput {
  const record = asObject(body);
  assertKnownKeys(record, ["workerId", "leaseId", "now", "leaseTtl"]);
  return {
    workerId: requireUuid(record["workerId"], "workerId"),
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    now: parseNow(record),
    leaseTtl: requireFiniteNumber(record["leaseTtl"], "leaseTtl", { min: 0, minExclusive: true }),
  };
}

export function parseRenewCoordinationLease(body: unknown): RenewCoordinationLeaseInput {
  const record = asObject(body);
  assertKnownKeys(record, ["leaseId", "fence", "now", "leaseTtl"]);
  return {
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fence: parseFence(record["fence"]),
    now: parseNow(record),
    leaseTtl: requireFiniteNumber(record["leaseTtl"], "leaseTtl", { min: 0, minExclusive: true }),
  };
}

export function parseAuthorizeCoordinationEffect(body: unknown): AuthorizeCoordinationEffectInput {
  const record = asObject(body);
  assertKnownKeys(record, ["leaseId", "fence", "effectId", "now"]);
  return {
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fence: parseFence(record["fence"]),
    effectId: requireUuid(record["effectId"], "effectId"),
    now: parseNow(record),
  };
}

export function parseRecordCoordinationEffectOutcome(
  body: unknown,
): RecordCoordinationEffectOutcomeInput {
  const record = asObject(body);
  assertKnownKeys(record, ["leaseId", "fence", "effectId", "outcome", "now"]);
  const outcome = record["outcome"];
  if (outcome !== "succeeded" && outcome !== "failed") {
    throw new ValidationError("outcome must be succeeded or failed");
  }
  return {
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fence: parseFence(record["fence"]),
    effectId: requireUuid(record["effectId"], "effectId"),
    outcome,
    now: parseNow(record),
  };
}

export function parseSettleCoordinationTask(body: unknown): SettleCoordinationTaskInput {
  const record = asObject(body);
  assertKnownKeys(record, ["leaseId", "fence", "resultDigest", "now"]);
  return {
    leaseId: requireUuid(record["leaseId"], "leaseId"),
    fence: parseFence(record["fence"]),
    resultDigest: requireString(record["resultDigest"], "resultDigest", { max: 512 }),
    now: parseNow(record),
  };
}

export function parseCancelCoordinationTask(body: unknown): CancelCoordinationTaskInput {
  const record = asObject(body);
  assertKnownKeys(record, ["now"]);
  return { now: parseNow(record) };
}

export function parseExpireCoordination(body: unknown): ExpireCoordinationInput {
  const record = asObject(body);
  assertKnownKeys(record, ["now"]);
  return { now: parseNow(record) };
}

export function parseReconcileCoordinationEffect(body: unknown): ReconcileCoordinationEffectInput {
  const record = asObject(body);
  assertKnownKeys(record, ["effectId", "resolution", "now"]);
  const resolution = record["resolution"];
  if (
    resolution !== "succeeded" &&
    resolution !== "failed" &&
    resolution !== "not_executed"
  ) {
    throw new ValidationError("resolution must be succeeded, failed or not_executed");
  }
  return {
    effectId: requireUuid(record["effectId"], "effectId"),
    resolution,
    now: parseNow(record),
  };
}
