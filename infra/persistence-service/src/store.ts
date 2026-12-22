/**
 * Narrow persistence-store port consumed by the HTTP service.
 *
 * Every method takes the authenticated {@link WorkloadIdentity}; an
 * implementation must scope *every* read and write by `ownerId` and
 * `tenantId`, and must return {@link NotFoundError} for a record that is absent
 * *or* owned by another scope so the two are indistinguishable. The port is
 * intentionally small: it exposes only the session/message/event overlap that
 * exists today, and later CAS/effect-journal operations join through the same
 * authenticated boundary (dream_build.md 12.1, 12.4, 12.9).
 *
 * Tests inject a fake implementation of this interface; the Prisma
 * implementation lives in `prisma-store.ts` and is exercised only against a
 * real PostgreSQL instance.
 */

import type {
  AcquireWorkerLeaseInput,
  AppendEventInput,
  AppendMessageInput,
  AuthorizeCoordinationEffectInput,
  AuthorizeEffectAttemptInput,
  CancelCoordinationTaskInput,
  ClaimCoordinationTaskInput,
  CoordinationCancelResult,
  CoordinationClaimResult,
  CoordinationEffectRecord,
  CoordinationEffectResult,
  CoordinationExpireResult,
  CoordinationLeaseResult,
  CoordinationReconcileResult,
  CoordinationSettleResult,
  CoordinationTaskRecord,
  CreateRunInput,
  CreateSessionInput,
  ExpireCoordinationInput,
  MemorySearchInput,
  ReconcileCoordinationEffectInput,
  RecordCoordinationEffectOutcomeInput,
  RecordExecutionOutcomeInput,
  RegisterCoordinationTaskInput,
  RenewCoordinationLeaseInput,
  RunTransitionInput,
  RunTransitionResult,
  SettleCoordinationTaskInput,
  StoredAuthorizedEffectAttempt,
  StoredCheckpoint,
  StoredEvent,
  StoredExecutionOutcome,
  StoredMemorySearchResult,
  StoredMessage,
  StoredRun,
  StoredSession,
  StoredWorkerLease,
  WorkloadIdentity,
} from "./contracts.js";

export interface MessagePage {
  readonly afterOrdinal: number;
  readonly limit: number;
}

export interface EventPage {
  readonly afterSequence: number;
  readonly limit: number;
}

export interface PersistenceStore {
  createSession(identity: WorkloadIdentity, input: CreateSessionInput): Promise<StoredSession>;

  getSession(identity: WorkloadIdentity, sessionId: string): Promise<StoredSession>;

  /**
   * Create an owner-scoped run and its `run.created` admission event at
   * sequence 1 in one transaction. The session must belong to the caller.
   */
  createRun(identity: WorkloadIdentity, input: CreateRunInput): Promise<StoredRun>;

  /** Read an authorized run state, version and event cursor. */
  getRun(identity: WorkloadIdentity, runId: string): Promise<StoredRun>;

  /**
   * Compare-and-set `expectedVersion`, append exactly one event at
   * `expectedEventSequence`, optionally store a checkpoint and atomically record
   * the exact replay receipt. A repeated key with the same digest returns the
   * original result with `replayed: true`; any mismatch is a conflict.
   */
  transitionRun(
    identity: WorkloadIdentity,
    runId: string,
    input: RunTransitionInput,
  ): Promise<RunTransitionResult>;

  /**
   * Read exactly one committed checkpoint under the caller's run scope. A
   * checkpoint that is absent, owned by another principal or belongs to a
   * different run is the same not-found error.
   */
  getCheckpoint(
    identity: WorkloadIdentity,
    runId: string,
    checkpointId: string,
  ): Promise<StoredCheckpoint>;

  /**
   * Record one normalized settlement for a pre-admitted, already DISPATCHED
   * tool execution. The execution and its linked `kind=TOOL` invocation are
   * updated with durable exact-replay evidence in one transaction; a stale
   * version, terminal execution, foreign/absent execution or changed
   * key/digest conflicts. A `succeeded` outcome additionally requires a
   * write-once, host-recorded `execution_evidence` row in the same scope that
   * binds this execution, the linked TOOL invocation, the same bounded
   * evidence reference and a CONFIRMED state; absent or mismatched authority
   * conflicts and writes nothing.
   */
  recordExecutionOutcome(
    identity: WorkloadIdentity,
    executionId: string,
    input: RecordExecutionOutcomeInput,
  ): Promise<StoredExecutionOutcome>;

  /**
   * Claim or renew one fenced task lease.
   *
   * The worker is the authenticated `identity.subjectId`; the task and every
   * lease lookup are scoped by the authenticated owner/tenant, and an absent or
   * foreign task is the same not-found error. A claim on an unexpired lease, a
   * renewal of a stale/expired/wrong-worker/wrong-fence lease, and a renewal of
   * a lease the caller does not hold all conflict. Expiry and the new expiry
   * instant are decided by the database, not by the caller.
   */
  acquireWorkerLease(
    identity: WorkloadIdentity,
    input: AcquireWorkerLeaseInput,
  ): Promise<StoredWorkerLease>;

  /** Allocate the next `(sessionId, ordinal)` and insert in one transaction. */
  appendMessage(
    identity: WorkloadIdentity,
    sessionId: string,
    input: AppendMessageInput,
  ): Promise<StoredMessage>;

  listMessages(
    identity: WorkloadIdentity,
    sessionId: string,
    page: MessagePage,
  ): Promise<readonly StoredMessage[]>;

  /**
   * Append `input.sequence` only when it is exactly the next sequence of the
   * run and the run belongs to the authenticated owner/tenant.
   */
  appendEvent(
    identity: WorkloadIdentity,
    runId: string,
    input: AppendEventInput,
  ): Promise<StoredEvent>;

  listEvents(
    identity: WorkloadIdentity,
    runId: string,
    page: EventPage,
  ): Promise<readonly StoredEvent[]>;
}

/**
 * Optional effect-journal capability over the same authenticated store.
 *
 * It is separate from {@link PersistenceStore} because the durable effect
 * journal is optional: the base service keeps working without it, while a
 * deployment that exposes `POST /v1/effects/authorize-attempt` must inject a
 * store that implements it. The handler resolves this capability at request
 * time and fails closed when it is absent, so no host adapter can silently
 * admit an effect attempt without the verified transaction-A authority.
 *
 * Implementations must hold the live-policy authority themselves; there is no
 * caller-supplied fallback and no configuration that turns authority off.
 */
export interface EffectAuthorizationStore {
  /**
   * Commit transaction A for one pre-provisioned first effect attempt.
   *
   * Inside one serializable transaction the store locks the exact scoped run,
   * task, tool execution and linked invocation, effect, latest lease and
   * approval; samples the database clock and live policy after the locks; and
   * revalidates the immutable binding before consuming the approval, recording
   * the attempt and appending the ordered event together. Nothing external is
   * dispatched.
   */
  authorizeEffectAttempt(
    identity: WorkloadIdentity,
    input: AuthorizeEffectAttemptInput,
  ): Promise<StoredAuthorizedEffectAttempt>;
}

/**
 * Optional PostgreSQL-authoritative distributed coordination capability
 * (dream_build.md 26.2, 26.5). It implements the Python `LeaseStore` protocol:
 * every mutation is a transaction conditional on `(task_id, fence, lease_id)`
 * and returns a typed `code` result (including stale fence/expired lease)
 * rather than an HTTP conflict. All records are owner/tenant scoped by the
 * authenticated identity; `ownerId` in the task definition is cross-checked
 * against it. A store that does not implement this port fails closed with 503.
 */
export interface CoordinationLeaseStore {
  registerTask(
    identity: WorkloadIdentity,
    input: RegisterCoordinationTaskInput,
  ): Promise<CoordinationTaskRecord>;
  getTask(identity: WorkloadIdentity, taskId: string): Promise<CoordinationTaskRecord | null>;
  listEffects(
    identity: WorkloadIdentity,
    taskId: string,
  ): Promise<readonly CoordinationEffectRecord[]>;
  claim(
    identity: WorkloadIdentity,
    taskId: string,
    input: ClaimCoordinationTaskInput,
  ): Promise<CoordinationClaimResult>;
  renew(
    identity: WorkloadIdentity,
    taskId: string,
    input: RenewCoordinationLeaseInput,
  ): Promise<CoordinationLeaseResult>;
  authorizeEffect(
    identity: WorkloadIdentity,
    taskId: string,
    input: AuthorizeCoordinationEffectInput,
  ): Promise<CoordinationEffectResult>;
  recordEffectOutcome(
    identity: WorkloadIdentity,
    taskId: string,
    input: RecordCoordinationEffectOutcomeInput,
  ): Promise<CoordinationEffectResult>;
  settle(
    identity: WorkloadIdentity,
    taskId: string,
    input: SettleCoordinationTaskInput,
  ): Promise<CoordinationSettleResult>;
  cancel(
    identity: WorkloadIdentity,
    taskId: string,
    input: CancelCoordinationTaskInput,
  ): Promise<CoordinationCancelResult>;
  expire(
    identity: WorkloadIdentity,
    input: ExpireCoordinationInput,
  ): Promise<CoordinationExpireResult>;
  reconcileEffect(
    identity: WorkloadIdentity,
    taskId: string,
    input: ReconcileCoordinationEffectInput,
  ): Promise<CoordinationReconcileResult>;
}

/**
 * Optional host-owned protected memory retrieval capability.
 *
 * The relational metadata row stores only a protected `contentRef`, never
 * searchable content. This port is therefore the *only* seam that may resolve
 * current protected content for a bounded keyword query, and a deployment that
 * cannot satisfy it must not inject it: the HTTP route fails closed with 503
 * and `keywordSearch` stays false.
 *
 * Implementations must:
 *  - enforce owner/tenant from the verified identity on the candidate query and
 *    on every hydrated hit (a foreign candidate is a scope bug, never a result);
 *  - return provenance (`sourceRefs`), a bounded snippet, a deterministic
 *    keyword score and the record confidence;
 *  - set `retentionActive` from the live retention/deletion policy and
 *    `expiresAt` from the record deadline, so the handler can fail closed on a
 *    record that is no longer retrievable;
 *  - never return a `contentRef`, raw metadata blob or embedding locator as
 *    content, and never perform an external request.
 *
 * It is optional, exactly like {@link EffectAuthorizationStore}, so the base
 * service keeps working without it.
 */
export interface MemorySearchStore {
  searchMemory(
    identity: WorkloadIdentity,
    input: MemorySearchInput,
  ): Promise<StoredMemorySearchResult>;
}

/**
 * Bounded opaque backend identity configured by the trusted host for the exact
 * database/incarnation that serves protected memory. It is not derived from a
 * URL, credential or caller input and must be rotated on restore/replacement.
 */
const MEMORY_SEARCH_BACKEND_IDENTITY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;

export function isMemorySearchBackendIdentity(value: unknown): value is string {
  return typeof value === "string" && MEMORY_SEARCH_BACKEND_IDENTITY_PATTERN.test(value);
}

/**
 * Host-owned serving admission for protected keyword memory retrieval.
 *
 * The authority is supplied by the deployment, never by a request or generic
 * caller proof. It must confirm *current* admission for the exact backend and
 * the authenticated owner/tenant. `null` is an explicit denial; throwing is an
 * unavailable admission source; both fail closed before any protected query or
 * content access.
 */
export interface MemoryServingAdmission {
  readonly backend: string;
  readonly ownerId: string;
  readonly tenantId: string;
}

export interface MemoryServingAuthority {
  admitMemoryServing(
    identity: WorkloadIdentity,
    backend: string,
  ): Promise<MemoryServingAdmission | null>;
}

/**
 * Explicit opt-in protected memory search port.
 *
 * Only a host-composed deployment implements this shape. `searchMemory` must
 * confirm current serving admission for the exact backend and authenticated
 * owner/tenant before invoking the protected adapter and again after awaited
 * hydration but before the adapter's exact evidence/policy re-check, so any
 * revocation during the await is caught by that check. `confirmMemoryServing`
 * remains the port's own admission confirmation used at those points; the HTTP
 * handler verifies and minimizes the returned result synchronously and does
 * not await another serving callback after the exact check. A plain legacy
 * `MemorySearchStore` remains accepted for compatibility but never advertises
 * `keywordSearch`.
 */
export interface AdmittedMemorySearchStore extends MemorySearchStore {
  /** Exact backend identity echoed by `MemoryServingAuthority`. */
  readonly memorySearchBackend: string;

  /**
   * Confirm current serving admission for the authenticated scope and exact
   * backend. Denial is a `ForbiddenError`; an unavailable or malformed
   * admission source is a `PersistenceUnavailableError`.
   */
  confirmMemoryServing(identity: WorkloadIdentity): Promise<void>;
}
