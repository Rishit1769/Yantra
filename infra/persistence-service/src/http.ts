/**
 * Fixed-route, transport-neutral HTTP/JSON handler for the persistence service.
 *
 * The handler owns routing, authentication, bounded JSON decoding, scope
 * authorization, identity cross-checking and error/status mapping. It performs
 * no I/O beyond delegating to the injected store, so the exact production code
 * path is exercised by tests with fixture identity and a fake store.
 *
 * Routes (all versioned under `/v1`):
 *
 *   GET  /v1/health                     unauthenticated readiness, no secrets
 *   GET  /v1/capabilities               authenticated, implemented persistence guarantees
 *   POST /v1/sessions                   create an owner-scoped session
 *   GET  /v1/sessions/{id}              read an authorized session
 *   POST /v1/sessions/{id}/messages     append one message atomically
 *   GET  /v1/sessions/{id}/messages     list messages by ordinal cursor
 *   POST /v1/runs                       create a run and its admission event
 *   GET  /v1/runs/{id}                  read run state, version and cursor
 *   POST /v1/runs/{id}/transitions      CAS state + event + optional checkpoint
 *   POST /v1/runs/{id}/events           append the next per-run event
 *   GET  /v1/runs/{id}/events           list events by sequence cursor
 *   GET  /v1/runs/{id}/checkpoints/{id} read one committed safe-boundary checkpoint
 *   POST /v1/workers/leases            claim or renew one fenced task lease
 *   POST /v1/executions/{id}/outcome    settle one dispatched tool execution
 *   POST /v1/effects/authorize-attempt  admit one pre-provisioned first effect attempt
 *   POST /v1/memory/search              bounded owner-scoped keyword memory search
 *   POST /v1/coordination/tasks         register one coordination task snapshot
 *   GET  /v1/coordination/{taskId}      read one coordination task or null
 *   GET  /v1/coordination/{taskId}/effects list effects for a task
 *   POST /v1/coordination/{taskId}/claim CAS claim a pending task with next fence
 *   POST /v1/coordination/{taskId}/renew CAS renew a live lease
 *   POST /v1/coordination/{taskId}/effects CAS authorize an in-flight effect
 *   POST /v1/coordination/{taskId}/outcomes CAS record a known effect outcome
 *   POST /v1/coordination/{taskId}/settle CAS settle a task under its lease
 *   POST /v1/coordination/{taskId}/cancel cancel a task and revoke its lease
 *   POST /v1/coordination/{taskId}/reconcile resolve an outcome-unknown effect
 *   POST /v1/coordination/expire        expire overdue leases and report unknowns
 *
 * TLS is terminated by the deployment proxy in front of this handler; the
 * bearer token is only meaningful over an authenticated transport. JSON bodies
 * are bounded by {@link MAX_REQUEST_BYTES}; list responses are bounded by
 * `MAX_PAGE_LIMIT`.
 */

import {
  BearerTokenAuthenticator,
  getHeader,
  hasScope,
  type Authenticator,
  type TokenVerifier,
} from "./auth.js";
import {
  API_VERSION,
  MAX_MEMORY_PURPOSE_CHARS,
  MAX_MEMORY_SCOPE_REFS,
  MAX_MEMORY_SNIPPET_CHARS,
  MAX_REQUEST_BYTES,
  MEMORY_SNIPPET_CHARS_PER_TOKEN,
  PERSISTENCE_CAPABILITIES,
  SERVICE_NAME,
  asObject,
  crossCheckIdentity,
  isEvidenceRef,
  isUuid,
  parseAppendEvent,
  parseAppendMessage,
  parseAcquireWorkerLease,
  parseAuthorizeCoordinationEffect,
  parseAuthorizeEffectAttempt,
  parseCancelCoordinationTask,
  parseClaimCoordinationTask,
  parseCreateRun,
  parseCreateSession,
  parseCursor,
  parseExpireCoordination,
  parseMemorySearch,
  parsePageLimit,
  parseReconcileCoordinationEffect,
  parseRecordCoordinationEffectOutcome,
  parseRecordExecutionOutcome,
  parseRegisterCoordinationTask,
  parseRenewCoordinationLease,
  parseRunTransition,
  parseSettleCoordinationTask,
  type CoordinationCancelResult,
  type CoordinationClaimResult,
  type CoordinationEffectResult,
  type CoordinationExpireResult,
  type CoordinationLeaseResult,
  type CoordinationReconcileResult,
  type CoordinationSettleResult,
  type MemorySearchHit,
  type MemorySearchInput,
  type Scope,
  type StoredAuthorizedEffectAttempt,
  type StoredMemorySearchResult,
  type WorkloadIdentity,
} from "./contracts.js";
import {
  ForbiddenError,
  MethodNotAllowedError,
  NotFoundError,
  PayloadTooLargeError,
  PersistenceServiceError,
  PersistenceUnavailableError,
  UnsupportedVersionError,
  ValidationError,
} from "./errors.js";
import {
  isMemorySearchBackendIdentity,
  type AdmittedMemorySearchStore,
  type CoordinationLeaseStore,
  type EffectAuthorizationStore,
  type MemorySearchStore,
  type PersistenceStore,
} from "./store.js";

export interface ServiceRequest {
  readonly method: string;
  readonly path: string;
  readonly headers: Readonly<Record<string, string | undefined>>;
  readonly body?: string;
}

export interface ServiceResponse {
  readonly status: number;
  readonly headers: Readonly<Record<string, string>>;
  readonly body: string;
}

export interface HandlerOptions {
  readonly authenticator: Authenticator;
  readonly store: PersistenceStore;
  readonly maxRequestBytes?: number;
  /**
   * Explicit opt-in protected memory serving composition. When supplied, the
   * exact admitted port is used for `POST /v1/memory/search` and
   * `GET /v1/capabilities` advertises `keywordSearch: true` only to callers
   * that also carry `memory:read`. When absent, a legacy `searchMemory` on the
   * store keeps working unchanged but never advertises `keywordSearch`, and an
   * admitted composition found directly on the store is honored through the
   * same fail-closed admission path.
   */
  readonly memorySearch?: AdmittedMemorySearchStore;
}

export type ServiceHandler = (request: ServiceRequest) => Promise<ServiceResponse>;

interface RouteContext {
  readonly identity: WorkloadIdentity;
  readonly store: PersistenceStore;
  readonly request: ServiceRequest;
  readonly query: URLSearchParams;
  readonly segment: string | undefined;
  readonly segments: readonly string[];
  readonly memorySearch: AdmittedMemorySearchStore | null;
}

const JSON_HEADERS: Readonly<Record<string, string>> = {
  "content-type": "application/json; charset=utf-8",
  "cache-control": "no-store",
};

function json(status: number, payload: unknown, extra: Record<string, string> = {}): ServiceResponse {
  return {
    status,
    headers: { ...JSON_HEADERS, ...extra },
    body: JSON.stringify(payload),
  };
}

function versionEnvelope(payload: Record<string, unknown>): Record<string, unknown> {
  return { schemaVersion: API_VERSION, ...payload };
}

function errorResponse(error: unknown): ServiceResponse {
  if (error instanceof PersistenceServiceError) {
    const extra: Record<string, string> = {};
    if (error.status === 401) {
      extra["www-authenticate"] = "Bearer";
    }
    if (error.status === 405) {
      extra["allow"] = "GET, POST";
    }
    return json(
      error.status,
      { error: { code: error.code, message: error.message } },
      extra,
    );
  }
  // Never surface internal errors, SQL or row contents to the caller.
  return json(500, {
    error: { code: "internal_error", message: "the persistence service failed to process the request" },
  });
}

function requireBody(request: ServiceRequest): Record<string, unknown> {
  if (request.body === undefined || request.body.trim().length === 0) {
    throw new ValidationError("a JSON body is required");
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(request.body);
  } catch {
    throw new ValidationError("the request body is not valid JSON");
  }
  return asObject(parsed);
}

function authorize(identity: WorkloadIdentity, scope: Scope): void {
  if (!hasScope(identity, scope)) {
    throw new ForbiddenError("insufficient_scope", `the workload identity lacks scope ${scope}`);
  }
}

function splitPath(path: string): { pathname: string; query: URLSearchParams } {
  const index = path.indexOf("?");
  if (index === -1) {
    return { pathname: path, query: new URLSearchParams() };
  }
  return {
    pathname: path.slice(0, index),
    query: new URLSearchParams(path.slice(index + 1)),
  };
}

/** Build the request handler over an injected authenticator and store. */
export function createServiceHandler(options: HandlerOptions): ServiceHandler {
  const maxRequestBytes = options.maxRequestBytes ?? MAX_REQUEST_BYTES;
  const explicitMemorySearch = options.memorySearch === undefined
    ? null
    : validateMemorySearchComposition(
        options.memorySearch,
        () => new ValidationError("protected memory search composition is not configured"),
      );

  return async (request: ServiceRequest): Promise<ServiceResponse> => {
    try {
      const method = request.method.toUpperCase();
      const { pathname, query } = splitPath(request.path);

      const declaredVersion = getHeader(request.headers, "x-yantra-api-version");
      if (declaredVersion !== undefined && declaredVersion.trim() !== API_VERSION) {
        throw new UnsupportedVersionError();
      }

      const segments = pathname.split("/").filter((part) => part.length > 0);

      // Readiness is deliberately unauthenticated and reveals no secrets.
      if (method === "GET" && segments.length === 2 && segments[0] === "v1" && segments[1] === "health") {
        return json(200, { status: "ok", service: SERVICE_NAME, schemaVersion: Number(API_VERSION) });
      }

      const body = request.body;
      if (body !== undefined && Buffer.byteLength(body, "utf8") > maxRequestBytes) {
        throw new PayloadTooLargeError();
      }

      const identity = await options.authenticator.authenticate(request.headers);
      const context: RouteContext = {
        identity,
        store: options.store,
        request,
        query,
        segment: segments[2],
        segments,
        memorySearch: explicitMemorySearch,
      };

      if (segments[0] !== "v1") {
        throw new NotFoundError("the requested route does not exist");
      }

      if (segments.length === 2 && segments[1] === "capabilities") {
        if (method !== "GET") {
          throw new MethodNotAllowedError();
        }
        return await getCapabilities(context);
      }

      if (segments.length === 2 && segments[1] === "sessions") {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await createSession(context);
      }

      if (segments.length === 3 && segments[1] === "sessions") {
        if (method !== "GET") {
          throw new MethodNotAllowedError();
        }
        return await getSession(context);
      }

      if (segments.length === 4 && segments[1] === "sessions" && segments[3] === "messages") {
        if (method === "POST") {
          return await appendMessage(context);
        }
        if (method === "GET") {
          return await listMessages(context);
        }
        throw new MethodNotAllowedError();
      }

      if (segments.length === 2 && segments[1] === "runs") {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await createRun(context);
      }

      if (segments.length === 3 && segments[1] === "runs") {
        if (method !== "GET") {
          throw new MethodNotAllowedError();
        }
        return await getRun(context);
      }

      if (
        segments.length === 4 &&
        segments[1] === "runs" &&
        segments[3] === "transitions"
      ) {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await transitionRun(context);
      }

      if (segments.length === 4 && segments[1] === "runs" && segments[3] === "events") {
        if (method === "POST") {
          return await appendEvent(context);
        }
        if (method === "GET") {
          return await listEvents(context);
        }
        throw new MethodNotAllowedError();
      }

      if (
        segments.length === 5 &&
        segments[1] === "runs" &&
        segments[3] === "checkpoints"
      ) {
        if (method !== "GET") {
          throw new MethodNotAllowedError();
        }
        return await getCheckpoint(context);
      }

      if (segments.length === 3 && segments[1] === "workers" && segments[2] === "leases") {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await acquireWorkerLease(context);
      }

      if (
        segments.length === 4 &&
        segments[1] === "executions" &&
        segments[3] === "outcome"
      ) {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await recordExecutionOutcome(context);
      }

      if (
        segments.length === 3 &&
        segments[1] === "effects" &&
        segments[2] === "authorize-attempt"
      ) {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await authorizeEffectAttempt(context);
      }

      if (segments.length === 3 && segments[1] === "memory" && segments[2] === "search") {
        if (method !== "POST") {
          throw new MethodNotAllowedError();
        }
        return await searchMemory(context);
      }

      if (segments[1] === "coordination") {
        return await routeCoordination(context, method);
      }

      throw new NotFoundError("the requested route does not exist");
    } catch (error) {
      return errorResponse(error);
    }
  };
}

async function createSession(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "sessions:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const session = await context.store.createSession(context.identity, parseCreateSession(body));
  return json(201, versionEnvelope({ session }));
}

async function getSession(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "sessions:read");
  const sessionId = requirePathUuid(context.segment, "sessionId");
  const session = await context.store.getSession(context.identity, sessionId);
  return json(200, versionEnvelope({ session }));
}

async function getCapabilities(context: RouteContext): Promise<ServiceResponse> {
  // Capability negotiation is a read over the same durable run evidence, so it
  // requires the run-read scope. The payload is the static, verified feature
  // set; it is not a liveness probe (health covers readiness) and mentions no
  // store, deployment or credential detail.
  authorize(context.identity, "events:read");
  const capabilities = keywordSearchAdvertised(context)
    ? { ...PERSISTENCE_CAPABILITIES, keywordSearch: true }
    : PERSISTENCE_CAPABILITIES;
  return json(200, versionEnvelope({ capabilities }));
}

async function createRun(context: RouteContext): Promise<ServiceResponse> {
  // Run creation is a write to the parent session; it needs the same grant as
  // appending to that session.
  authorize(context.identity, "sessions:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const run = await context.store.createRun(context.identity, parseCreateRun(body));
  return json(201, versionEnvelope({ run }));
}

async function getRun(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "events:read");
  const runId = requirePathUuid(context.segment, "runId");
  const run = await context.store.getRun(context.identity, runId);
  return json(200, versionEnvelope({ run }));
}

async function transitionRun(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "events:write");
  const runId = requirePathUuid(context.segment, "runId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const transition = await context.store.transitionRun(
    context.identity,
    runId,
    parseRunTransition(body, runId),
  );
  return json(200, versionEnvelope({ transition }));
}

async function appendMessage(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "sessions:write");
  const sessionId = requirePathUuid(context.segment, "sessionId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const message = await context.store.appendMessage(
    context.identity,
    sessionId,
    parseAppendMessage(body),
  );
  return json(201, versionEnvelope({ message }));
}

async function listMessages(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "sessions:read");
  const sessionId = requirePathUuid(context.segment, "sessionId");
  const afterOrdinal = parseCursor(context.query.get("afterOrdinal"), "afterOrdinal");
  const limit = parsePageLimit(context.query.get("limit"));
  const messages = await context.store.listMessages(context.identity, sessionId, {
    afterOrdinal,
    limit,
  });
  return json(200, versionEnvelope({ sessionId, messages, count: messages.length }));
}

async function appendEvent(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "events:write");
  const runId = requirePathUuid(context.segment, "runId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const event = await context.store.appendEvent(
    context.identity,
    runId,
    parseAppendEvent(body),
  );
  return json(201, versionEnvelope({ event }));
}

async function listEvents(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "events:read");
  const runId = requirePathUuid(context.segment, "runId");
  const afterSequence = parseCursor(context.query.get("afterSequence"), "afterSequence");
  const limit = parsePageLimit(context.query.get("limit"));
  const events = await context.store.listEvents(context.identity, runId, {
    afterSequence,
    limit,
  });
  return json(200, versionEnvelope({ runId, events, count: events.length }));
}

async function getCheckpoint(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "events:read");
  const runId = requirePathUuid(context.segment, "runId");
  const checkpointId = requirePathUuid(context.segments[4], "checkpointId");
  const checkpoint = await context.store.getCheckpoint(
    context.identity,
    runId,
    checkpointId,
  );
  return json(200, versionEnvelope({ checkpoint }));
}

async function acquireWorkerLease(context: RouteContext): Promise<ServiceResponse> {
  // Lease authority is a dedicated grant: session/event scopes do not imply the
  // right to hold a task. The worker identity is the authenticated subjectId;
  // the body may assert owner/tenant only for cross-checking.
  authorize(context.identity, "leases:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const lease = await context.store.acquireWorkerLease(
    context.identity,
    parseAcquireWorkerLease(body),
  );
  return json(200, versionEnvelope({ lease }));
}

async function recordExecutionOutcome(context: RouteContext): Promise<ServiceResponse> {
  // Settlement is a dedicated grant: session/event/lease scopes do not imply the
  // right to declare an external effect's outcome. Identity is authenticated;
  // the body may assert owner/tenant only for cross-checking.
  authorize(context.identity, "executions:write");
  const executionId = requirePathUuid(context.segment, "executionId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const outcome = await context.store.recordExecutionOutcome(
    context.identity,
    executionId,
    parseRecordExecutionOutcome(body),
  );
  return json(200, versionEnvelope({ outcome }));
}

/**
 * Admit one pre-provisioned first effect attempt (dream_build.md 12.5, 12.6).
 *
 * Effect admission is a dedicated write grant: session, event, lease and
 * execution scopes do not imply the right to consume an approval or mint a
 * dispatch claim. The route is a thin transport over the verified transaction-A
 * store method: it authenticates, requires `effects:write`, validates the exact
 * bounded payload, and delegates. Owner and tenant come only from the verified
 * identity; a body assertion is cross-checked and ignored.
 *
 * The store owns the live-policy authority and the database clock, so a store
 * without a trusted authority fails closed (503) and no caller can supply a
 * policy version that the store has not sampled inside the admission
 * transaction. Nothing here dispatches: transaction A records authorization,
 * consumes the single-use approval and commits the ordered event only.
 *
 * The response is a minimal confirmation. Claim material, the claim digest and
 * private journal/evidence rows are never echoed, so no caller can turn this
 * response into a usable dispatch permit.
 */
async function authorizeEffectAttempt(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "effects:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const authorized = await requireEffectAuthorization(context.store).authorizeEffectAttempt(
    context.identity,
    parseAuthorizeEffectAttempt(body),
  );
  return json(200, versionEnvelope({ authorization: effectAuthorizationConfirmation(authorized) }));
}

/** Public confirmation of a committed transaction A. No claim material. */
function effectAuthorizationConfirmation(authorized: StoredAuthorizedEffectAttempt) {
  return {
    effectId: authorized.effectId,
    effectState: authorized.effectState,
    attemptNumber: authorized.attemptNumber,
    executionId: authorized.executionId,
    approvalId: authorized.approvalId,
    approvalConsumedAt: authorized.approvalConsumedAt,
    policyVersion: authorized.policyVersion,
    proposalDigest: authorized.proposalDigest,
    idempotencyRef: authorized.idempotencyRef,
    eventId: authorized.eventId,
    eventSequence: authorized.eventSequence,
    committedVersion: authorized.committedVersion,
    committedAt: authorized.committedAt,
  };
}

/**
 * Resolve the optional effect-authorization capability on the injected store.
 *
 * The base `PersistenceStore` port deliberately excludes the effect journal, so
 * a host adapter that does not implement it must fail closed rather than fall
 * back to caller-supplied authority.
 */
async function routeCoordination(
  context: RouteContext,
  method: string,
): Promise<ServiceResponse> {
  const segments = context.segments;
  if (segments.length === 3 && segments[2] === "tasks") {
    if (method !== "POST") {
      throw new MethodNotAllowedError();
    }
    return await registerCoordinationTask(context);
  }
  if (segments.length === 3 && segments[2] === "expire") {
    if (method !== "POST") {
      throw new MethodNotAllowedError();
    }
    return await expireCoordination(context);
  }
  if (segments.length === 3) {
    if (method !== "GET") {
      throw new MethodNotAllowedError();
    }
    return await getCoordinationTask(context);
  }
  if (segments.length === 4) {
    if (segments[3] === "effects") {
      if (method === "GET") {
        return await listCoordinationEffects(context);
      }
      if (method === "POST") {
        return await authorizeCoordinationEffect(context);
      }
      throw new MethodNotAllowedError();
    }
    if (segments[3] === "claim") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await claimCoordinationTask(context);
    }
    if (segments[3] === "renew") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await renewCoordinationLease(context);
    }
    if (segments[3] === "outcomes") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await recordCoordinationEffectOutcome(context);
    }
    if (segments[3] === "settle") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await settleCoordinationTask(context);
    }
    if (segments[3] === "cancel") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await cancelCoordinationTask(context);
    }
    if (segments[3] === "reconcile") {
      if (method !== "POST") {
        throw new MethodNotAllowedError();
      }
      return await reconcileCoordinationEffect(context);
    }
  }
  throw new NotFoundError("the requested route does not exist");
}

async function registerCoordinationTask(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const task = await requireCoordinationStore(context.store).registerTask(
    context.identity,
    parseRegisterCoordinationTask(body),
  );
  return json(200, versionEnvelope({ task }));
}

async function getCoordinationTask(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const task = await requireCoordinationStore(context.store).getTask(context.identity, taskId);
  return json(200, versionEnvelope({ task }));
}

async function listCoordinationEffects(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const effects = await requireCoordinationStore(context.store).listEffects(
    context.identity,
    taskId,
  );
  return json(200, versionEnvelope({ effects }));
}

async function claimCoordinationTask(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationClaimResult = await requireCoordinationStore(context.store).claim(
    context.identity,
    taskId,
    parseClaimCoordinationTask(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function renewCoordinationLease(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationLeaseResult = await requireCoordinationStore(context.store).renew(
    context.identity,
    taskId,
    parseRenewCoordinationLease(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function authorizeCoordinationEffect(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationEffectResult = await requireCoordinationStore(
    context.store,
  ).authorizeEffect(context.identity, taskId, parseAuthorizeCoordinationEffect(body));
  return json(200, versionEnvelope({ result }));
}

async function recordCoordinationEffectOutcome(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationEffectResult = await requireCoordinationStore(
    context.store,
  ).recordEffectOutcome(
    context.identity,
    taskId,
    parseRecordCoordinationEffectOutcome(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function settleCoordinationTask(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationSettleResult = await requireCoordinationStore(context.store).settle(
    context.identity,
    taskId,
    parseSettleCoordinationTask(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function cancelCoordinationTask(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationCancelResult = await requireCoordinationStore(context.store).cancel(
    context.identity,
    taskId,
    parseCancelCoordinationTask(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function expireCoordination(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationExpireResult = await requireCoordinationStore(context.store).expire(
    context.identity,
    parseExpireCoordination(body),
  );
  return json(200, versionEnvelope({ result }));
}

async function reconcileCoordinationEffect(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "leases:write");
  const taskId = requirePathUuid(context.segment, "taskId");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const result: CoordinationReconcileResult = await requireCoordinationStore(
    context.store,
  ).reconcileEffect(
    context.identity,
    taskId,
    parseReconcileCoordinationEffect(body),
  );
  return json(200, versionEnvelope({ result }));
}

/**
 * Resolve the optional distributed coordination capability on the injected
 * store. A deployment without it fails closed with 503 rather than pretending
 * leases are durable.
 */
function requireCoordinationStore(store: PersistenceStore): CoordinationLeaseStore {
  const candidate = store as Partial<CoordinationLeaseStore>;
  if (typeof candidate.registerTask !== "function") {
    throw new PersistenceUnavailableError(
      "distributed coordination is not available for this deployment",
    );
  }
  return candidate as CoordinationLeaseStore;
}

function requireEffectAuthorization(store: PersistenceStore): EffectAuthorizationStore {
  const candidate = store as Partial<EffectAuthorizationStore>;
  if (typeof candidate.authorizeEffectAttempt !== "function") {
    throw new PersistenceUnavailableError(
      "effect authorization is not available for this deployment",
    );
  }
  return candidate as EffectAuthorizationStore;
}

/**
 * Bounded, owner-scoped keyword memory search (dream_build.md 12.6, 14.2-14.4).
 *
 * The metadata row stores only a protected `contentRef`, so this route does not
 * search that locator and does not persist a cleartext corpus. It delegates to
 * an optional host-owned protected retrieval port that must resolve *current*
 * content under the authenticated owner/tenant, purpose, provenance and
 * retention policy. When that port is absent the route fails closed with 503
 * and `keywordSearch` remains false: there is no fallback that searches
 * metadata, reads a locator as text or invents retrieval authority.
 *
 * The handler re-verifies every returned candidate against the verified
 * identity (owner/tenant), live retention, expiry, score/type and the request's
 * result and snippet budgets. Any unverifiable, foreign, expired or
 * retention-disabled candidate fails the whole request with a generic 503 that
 * echoes neither the query nor any content, rather than returning a partial or
 * leaked result. Only the portable keyword strategy is accepted.
 */
async function searchMemory(context: RouteContext): Promise<ServiceResponse> {
  authorize(context.identity, "memory:read");
  const body = requireBody(context.request);
  crossCheckIdentity(body, context.identity);
  const input = parseMemorySearch(body);
  const port = resolveMemorySearch(context);
  const result = await port.searchMemory(context.identity, input);
  // Verification and minimization are synchronous: once the protected port
  // has performed its exact live evidence re-check and returned, no further
  // awaited serving callback runs between that exact check and release.
  const search = verifyMemorySearchResult(context.identity, input, result);
  return json(200, versionEnvelope({ search }));
}

/**
 * Validate an admitted memory-search composition. Missing or malformed
 * admission fields fail closed instead of degrading to the legacy port.
 */
function validateMemorySearchComposition(
  value: unknown,
  failure: () => Error,
): AdmittedMemorySearchStore {
  const candidate = value as Partial<AdmittedMemorySearchStore> | null | undefined;
  if (
    typeof candidate !== "object" ||
    candidate === null ||
    typeof candidate.searchMemory !== "function" ||
    typeof candidate.confirmMemoryServing !== "function" ||
    !isMemorySearchBackendIdentity(candidate.memorySearchBackend)
  ) {
    throw failure();
  }
  return candidate as AdmittedMemorySearchStore;
}

function hasAdmissionMarkers(store: PersistenceStore): boolean {
  const candidate = store as Partial<AdmittedMemorySearchStore>;
  return "confirmMemoryServing" in candidate || "memorySearchBackend" in candidate;
}

/**
 * Resolve the protected-retrieval port and whether it is the explicit
 * admitted opt-in. A plain legacy `MemorySearchStore` stays accepted for
 * compatibility but is never considered admitted or advertised. An explicit
 * opt-in must be fully configured; a store carrying partial admission markers
 * fails closed instead of falling back to legacy retrieval.
 */
function resolveMemorySearch(context: RouteContext): MemorySearchStore {
  if (context.memorySearch !== null) {
    return context.memorySearch;
  }
  const candidate = context.store as Partial<PersistenceStore> & Partial<AdmittedMemorySearchStore>;
  if (typeof candidate.searchMemory !== "function") {
    throw new PersistenceUnavailableError(
      "protected memory retrieval is not available for this deployment",
    );
  }
  if (hasAdmissionMarkers(context.store)) {
    const admitted = validateMemorySearchComposition(
      candidate,
      () =>
        new PersistenceUnavailableError(
          "protected memory search serving admission is not configured",
        ),
    );
    return admitted;
  }
  return candidate as MemorySearchStore;
}

/**
 * Advertise keyword search only for a verified opt-in composition and an
 * authenticated identity carrying the memory:read scope. Legacy ports and
 * malformed configurations stay false. This is a static implementation/scope
 * announcement, not a liveness probe or per-scope authorization decision.
 */
function keywordSearchAdvertised(context: RouteContext): boolean {
  if (!hasScope(context.identity, "memory:read")) {
    return false;
  }
  if (context.memorySearch !== null) {
    return true;
  }
  const candidate = context.store as Partial<AdmittedMemorySearchStore>;
  if (typeof candidate.searchMemory !== "function" || !hasAdmissionMarkers(context.store)) {
    return false;
  }
  try {
    validateMemorySearchComposition(candidate, () => new PersistenceUnavailableError());
    return true;
  } catch {
    return false;
  }
}

/**
 * Re-check every candidate the protected port returned before any of it can
 * reach the wire. A violation is treated as an integrity failure (503) so the
 * caller learns nothing about which scope, record or policy check failed.
 */
function verifyMemorySearchResult(
  identity: WorkloadIdentity,
  input: MemorySearchInput,
  result: StoredMemorySearchResult,
): {
  readonly strategy: "keyword";
  readonly purpose: string;
  readonly count: number;
  readonly hits: readonly MemorySearchHit[];
} {
  const failed = (): never => {
    throw new PersistenceUnavailableError(
      "protected memory retrieval returned an unverifiable result",
    );
  };

  if (typeof result !== "object" || result === null) {
    return failed();
  }
  if (
    typeof result.purpose !== "string" ||
    result.purpose.length === 0 ||
    result.purpose.length > MAX_MEMORY_PURPOSE_CHARS
  ) {
    return failed();
  }
  if (!Array.isArray(result.hits) || result.hits.length > input.maxResults) {
    return failed();
  }

  const now = Date.now();
  const maxSnippetChars = input.tokenBudget * MEMORY_SNIPPET_CHARS_PER_TOKEN;
  const seen = new Set<string>();
  let snippetChars = 0;
  const hits: MemorySearchHit[] = [];

  for (const hit of result.hits) {
    if (typeof hit !== "object" || hit === null) {
      return failed();
    }
    if (!isUuid(hit.recordId) || seen.has(hit.recordId)) {
      return failed();
    }
    // Scope is re-derived from the verified identity, never trusted from the
    // retrieval port alone.
    if (hit.ownerId !== identity.ownerId || hit.tenantId !== identity.tenantId) {
      return failed();
    }
    if (hit.retentionActive !== true) {
      return failed();
    }
    if (hit.expiresAt !== null) {
      if (typeof hit.expiresAt !== "string") {
        return failed();
      }
      const expiresAt = Date.parse(hit.expiresAt);
      if (Number.isNaN(expiresAt) || expiresAt <= now) {
        return failed();
      }
    }
    if (hit.scoreType !== "keyword") {
      return failed();
    }
    if (typeof hit.score !== "number" || !Number.isFinite(hit.score) || hit.score < 0 || hit.score > 1) {
      return failed();
    }
    if (
      hit.confidence !== null &&
      (typeof hit.confidence !== "number" ||
        !Number.isFinite(hit.confidence) ||
        hit.confidence < 0 ||
        hit.confidence > 1)
    ) {
      return failed();
    }
    if (typeof hit.snippet !== "string" || hit.snippet.length > MAX_MEMORY_SNIPPET_CHARS) {
      return failed();
    }
    if (!Array.isArray(hit.sourceRefs) || hit.sourceRefs.length > MAX_MEMORY_SCOPE_REFS) {
      return failed();
    }
    const sourceRefs: string[] = [];
    for (const ref of hit.sourceRefs) {
      if (!isEvidenceRef(ref)) {
        return failed();
      }
      sourceRefs.push(ref);
    }

    snippetChars += hit.snippet.length;
    if (snippetChars > maxSnippetChars) {
      return failed();
    }

    seen.add(hit.recordId);
    hits.push({
      recordId: hit.recordId,
      score: hit.score,
      scoreType: "keyword",
      sourceRefs,
      snippet: hit.snippet,
      confidence: hit.confidence,
    });
  }

  return {
    strategy: input.searchStrategy,
    purpose: result.purpose,
    count: hits.length,
    hits,
  };
}

function requirePathUuid(value: string | undefined, field: string): string {
  if (!isUuid(value)) {
    throw new ValidationError(`${field} path segment must be a UUID`);
  }
  return value;
}

/** Convenience factory for the common bearer-token deployment. */
export function createBearerHandler(
  verifier: TokenVerifier,
  store: PersistenceStore,
  maxRequestBytes?: number,
): ServiceHandler {
  return createServiceHandler({
    authenticator: new BearerTokenAuthenticator(verifier),
    store,
    ...(maxRequestBytes === undefined ? {} : { maxRequestBytes }),
  });
}
