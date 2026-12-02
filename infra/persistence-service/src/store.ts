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
  AppendEventInput,
  AppendMessageInput,
  CreateSessionInput,
  StoredEvent,
  StoredMessage,
  StoredSession,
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
