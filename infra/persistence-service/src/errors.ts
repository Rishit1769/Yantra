/**
 * Typed error taxonomy for the persistence service boundary.
 *
 * Every error carries a stable machine `code` and the HTTP `status` the
 * transport maps it to. Messages are written for operators: they never include
 * SQL, row contents, connection strings or credential material. The HTTP layer
 * maps these classes only; anything else becomes a generic 500.
 */

export class PersistenceServiceError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, status: number, message: string) {
    super(message);
    this.name = new.target.name;
    this.code = code;
    this.status = status;
  }
}

/** No usable workload identity was presented. */
export class UnauthenticatedError extends PersistenceServiceError {
  constructor(message = "a verified workload identity is required") {
    super("unauthenticated", 401, message);
  }
}

/** The verified identity lacks a scope, or asserted a different owner/tenant. */
export class ForbiddenError extends PersistenceServiceError {
  constructor(code = "forbidden", message = "the workload identity is not authorized for this request") {
    super(code, 403, message);
  }
}

/** The record does not exist in the authenticated owner/tenant scope. */
export class NotFoundError extends PersistenceServiceError {
  constructor(message = "the requested record was not found") {
    super("not_found", 404, message);
  }
}

/** A bounded request is structurally invalid. */
export class ValidationError extends PersistenceServiceError {
  constructor(message: string, code = "invalid_request") {
    super(code, 400, message);
  }
}

/** The request body exceeds the configured bound. */
export class PayloadTooLargeError extends PersistenceServiceError {
  constructor(message = "the request body exceeds the configured limit") {
    super("payload_too_large", 413, message);
  }
}

/** The API or payload schema version is not understood. */
export class UnsupportedVersionError extends PersistenceServiceError {
  constructor(message = "the request schema version is not supported") {
    super("unsupported_api_version", 400, message);
  }
}

/** The route exists but not for this method. */
export class MethodNotAllowedError extends PersistenceServiceError {
  constructor(message = "the method is not allowed for this route") {
    super("method_not_allowed", 405, message);
  }
}

/** A durable write conflicts with committed state (stale version, duplicate id). */
export class ConflictError extends PersistenceServiceError {
  constructor(message = "the request conflicts with committed state") {
    super("conflict", 409, message);
  }
}

/** The store is unreachable or failed; surfaced without internal detail. */
export class PersistenceUnavailableError extends PersistenceServiceError {
  constructor(message = "the persistence backend is unavailable") {
    super("persistence_unavailable", 503, message);
  }
}
