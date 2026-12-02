/**
 * Workload-identity authentication for the persistence service.
 *
 * The service never derives identity from request JSON. A transport credential
 * (currently an `Authorization: Bearer` token) is verified by an injected
 * {@link TokenVerifier}; the verifier is where mTLS or a token-introspection
 * client would live in a real deployment. This module performs no I/O, holds no
 * credentials and logs nothing, so the same code path is exercised by tests
 * with a fixture verifier and by production with a real one.
 *
 * Failure is closed: a missing, malformed, unverifiable or structurally invalid
 * identity raises {@link UnauthenticatedError}.
 */

import {
  isUuid,
  type Scope,
  type WorkloadIdentity,
} from "./contracts.js";
import { UnauthenticatedError } from "./errors.js";

/** A verified identity as returned by a token verifier. */
export interface VerifiedIdentity {
  readonly subjectId: string;
  readonly ownerId: string;
  readonly tenantId: string;
  readonly scopes: readonly string[];
}

/** Verifies an opaque bearer token and returns its identity, or null. */
export interface TokenVerifier {
  verify(token: string): Promise<VerifiedIdentity | null>;
}

export interface Authenticator {
  /** Return the verified identity or throw {@link UnauthenticatedError}. */
  authenticate(headers: Readonly<Record<string, string | undefined>>): Promise<WorkloadIdentity>;
}

const MAX_TOKEN_LENGTH = 8_192;
const SCOPE_PATTERN = /^[a-z][a-z0-9_:.-]{0,63}$/;

/** Case-insensitive header lookup for a transport-neutral header bag. */
export function getHeader(
  headers: Readonly<Record<string, string | undefined>>,
  name: string,
): string | undefined {
  const target = name.toLowerCase();
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === target) {
      return value;
    }
  }
  return undefined;
}

/**
 * Authenticate a bearer token through an injected verifier.
 *
 * Only an exact `Bearer <token>` scheme is accepted. The token must be a
 * bounded, non-empty single line; anything else is unauthenticated rather than
 * a parsing error so callers cannot probe the differences.
 */
export class BearerTokenAuthenticator implements Authenticator {
  readonly #verifier: TokenVerifier;

  constructor(verifier: TokenVerifier) {
    this.#verifier = verifier;
  }

  async authenticate(
    headers: Readonly<Record<string, string | undefined>>,
  ): Promise<WorkloadIdentity> {
    const header = getHeader(headers, "authorization");
    if (header === undefined) {
      throw new UnauthenticatedError();
    }
    const match = /^Bearer ([^\s]+)$/.exec(header.trim());
    if (match === null) {
      throw new UnauthenticatedError();
    }
    const token = match[1];
    if (token === undefined || token.length === 0 || token.length > MAX_TOKEN_LENGTH) {
      throw new UnauthenticatedError();
    }
    const verified = await this.#verifier.verify(token);
    if (verified === null) {
      throw new UnauthenticatedError();
    }
    return normalizeIdentity(verified);
  }
}

/**
 * Validate a verifier result before it is trusted. A verifier that returns a
 * malformed identity is treated as an authentication failure, not a server
 * error, so a broken identity provider cannot widen access.
 */
export function normalizeIdentity(candidate: VerifiedIdentity): WorkloadIdentity {
  if (!isUuid(candidate.ownerId) || !isUuid(candidate.tenantId)) {
    throw new UnauthenticatedError();
  }
  if (
    typeof candidate.subjectId !== "string" ||
    candidate.subjectId.length === 0 ||
    candidate.subjectId.length > 256
  ) {
    throw new UnauthenticatedError();
  }
  if (!Array.isArray(candidate.scopes)) {
    throw new UnauthenticatedError();
  }
  const scopes = candidate.scopes.filter(
    (scope): scope is string => typeof scope === "string" && SCOPE_PATTERN.test(scope),
  );
  if (scopes.length !== candidate.scopes.length) {
    throw new UnauthenticatedError();
  }
  return {
    subjectId: candidate.subjectId,
    ownerId: candidate.ownerId,
    tenantId: candidate.tenantId,
    scopes: Object.freeze([...scopes]),
  };
}

export function hasScope(identity: WorkloadIdentity, scope: Scope): boolean {
  return identity.scopes.includes(scope);
}
