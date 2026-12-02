export {
  closePersistenceClient,
  createPersistenceClient,
  createPersistenceClientFromEnv,
  type PersistenceClient,
  type PersistenceClientOptions,
} from "./client.js";

export { Prisma, PrismaClient } from "../prisma/generated/client.js";

export {
  BearerTokenAuthenticator,
  getHeader,
  hasScope,
  normalizeIdentity,
  type Authenticator,
  type TokenVerifier,
  type VerifiedIdentity,
} from "./auth.js";

export {
  API_VERSION,
  DEFAULT_PAGE_LIMIT,
  EXECUTION_OUTCOMES,
  EXECUTION_OUTCOME_SCHEMA_VERSION,
  MAX_PAGE_LIMIT,
  MAX_REQUEST_BYTES,
  MESSAGE_ROLES,
  MIN_WORKER_LEASE_SECONDS,
  MAX_WORKER_LEASE_SECONDS,
  PERSISTENCE_CAPABILITIES,
  PROVENANCE_SOURCES,
  RUN_STATES,
  RUN_TRANSITION_SCHEMA_VERSION,
  SERVICE_NAME,
  WORKER_LEASE_SCHEMA_VERSION,
  asObject,
  executionOutcomeDigest,
  isTerminalRunState,
  isUuid,
  parseAcquireWorkerLease,
  parseAppendEvent,
  parseAppendMessage,
  parseCreateRun,
  parseCreateSession,
  parseRecordExecutionOutcome,
  parseRunState,
  parseRunTransition,
  runTransitionDigest,
  validateRunStateTransition,
  type AppendEventInput,
  type AppendMessageInput,
  type AcquireWorkerLeaseInput,
  type CreateRunInput,
  type CreateSessionInput,
  type ExecutionOutcome,
  type MessageRole,
  type PersistenceCapabilities,
  type ProvenanceSource,
  type RecordExecutionOutcomeInput,
  type RunState,
  type RunTransitionCheckpointInput,
  type RunTransitionInput,
  type RunTransitionResult,
  type Scope,
  type StoredCheckpoint,
  type StoredEvent,
  type StoredExecutionOutcome,
  type StoredMessage,
  type StoredRun,
  type StoredSession,
  type StoredWorkerLease,
  type WorkerLeaseAction,
  type WorkerLeaseOutcome,
  type WorkloadIdentity,
} from "./contracts.js";

export {
  ConflictError,
  ForbiddenError,
  MethodNotAllowedError,
  NotFoundError,
  PayloadTooLargeError,
  PersistenceServiceError,
  PersistenceUnavailableError,
  UnauthenticatedError,
  UnsupportedVersionError,
  ValidationError,
} from "./errors.js";

export {
  createBearerHandler,
  createServiceHandler,
  type HandlerOptions,
  type ServiceHandler,
  type ServiceRequest,
  type ServiceResponse,
} from "./http.js";

export {
  startHttpsServer,
  TLS_MIN_VERSION,
  type HttpsServerOptions,
  type HttpsServerTlsOptions,
  type RunningHttpsServer,
} from "./https-server.js";

export { PrismaPersistenceStore } from "./prisma-store.js";

export type { EventPage, MessagePage, PersistenceStore } from "./store.js";
