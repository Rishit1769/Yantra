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
  MAX_PAGE_LIMIT,
  MAX_REQUEST_BYTES,
  MESSAGE_ROLES,
  PROVENANCE_SOURCES,
  SERVICE_NAME,
  asObject,
  isUuid,
  parseAppendEvent,
  parseAppendMessage,
  parseCreateSession,
  type AppendEventInput,
  type AppendMessageInput,
  type CreateSessionInput,
  type MessageRole,
  type ProvenanceSource,
  type Scope,
  type StoredEvent,
  type StoredMessage,
  type StoredSession,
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
