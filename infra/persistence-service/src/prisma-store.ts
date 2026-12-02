/**
 * Prisma/PostgreSQL implementation of {@link PersistenceStore}.
 *
 * This is the only module that issues PostgreSQL SQL. Every query filters by
 * the authenticated `ownerId` and `tenantId`; the composite foreign keys in the
 * schema are the backstop, not the primary control. Message and event appends
 * run inside one `SERIALIZABLE` transaction and rely on the
 * `(session_id, ordinal)` and `(run_id, sequence)` unique indexes so two writers
 * cannot both allocate the same slot and overwrite each other
 * (dream_build.md 12.4, 12.7).
 *
 * This module is type-checked and built but, by design, not exercised by the
 * unit tests: they inject a fake store. It must be verified against a
 * disposable PostgreSQL instance (see docs/database/persistence-service.md)
 * before any claim of live correctness.
 */

import { Prisma, type PrismaClient } from "../prisma/generated/client.js";
import {
  MessageRole as DbMessageRole,
  ProvenanceSource as DbProvenanceSource,
} from "../prisma/generated/enums.js";
import type {
  AppendEventInput,
  AppendMessageInput,
  CreateSessionInput,
  MessageRole,
  ProvenanceSource,
  StoredEvent,
  StoredMessage,
  StoredSession,
  WorkloadIdentity,
} from "./contracts.js";
import {
  ConflictError,
  NotFoundError,
  PersistenceServiceError,
  PersistenceUnavailableError,
} from "./errors.js";
import type { EventPage, MessagePage, PersistenceStore } from "./store.js";

const ROLE_TO_DB: Record<MessageRole, DbMessageRole> = {
  system: DbMessageRole.SYSTEM,
  developer: DbMessageRole.DEVELOPER,
  user: DbMessageRole.USER,
  assistant: DbMessageRole.ASSISTANT,
  tool: DbMessageRole.TOOL,
};

const DB_ROLE_TO_WIRE: Record<DbMessageRole, MessageRole> = {
  SYSTEM: "system",
  DEVELOPER: "developer",
  USER: "user",
  ASSISTANT: "assistant",
  TOOL: "tool",
};

const PROVENANCE_TO_DB: Record<ProvenanceSource, DbProvenanceSource> = {
  host: DbProvenanceSource.HOST,
  user: DbProvenanceSource.USER,
  model: DbProvenanceSource.MODEL,
  tool: DbProvenanceSource.TOOL,
  external: DbProvenanceSource.EXTERNAL,
};

const DB_PROVENANCE_TO_WIRE: Record<DbProvenanceSource, ProvenanceSource> = {
  HOST: "host",
  USER: "user",
  MODEL: "model",
  TOOL: "tool",
  EXTERNAL: "external",
};

const MAX_WRITE_ATTEMPTS = 3;

type Transaction = Prisma.TransactionClient;

export class PrismaPersistenceStore implements PersistenceStore {
  readonly #client: PrismaClient;

  constructor(client: PrismaClient) {
    this.#client = client;
  }

  async createSession(
    identity: WorkloadIdentity,
    input: CreateSessionInput,
  ): Promise<StoredSession> {
    try {
      const row = await this.#client.session.create({
        data: {
          sessionId: input.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          retentionPolicy: input.retentionPolicy,
        },
      });
      return toStoredSession(row);
    } catch (error) {
      throw mapWriteError(error, "session");
    }
  }

  async getSession(identity: WorkloadIdentity, sessionId: string): Promise<StoredSession> {
    const row = await this.run(() =>
      this.#client.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      }),
    );
    if (row === null) {
      throw new NotFoundError();
    }
    return toStoredSession(row);
  }

  async appendMessage(
    identity: WorkloadIdentity,
    sessionId: string,
    input: AppendMessageInput,
  ): Promise<StoredMessage> {
    return this.write("message", async (tx) => {
      const session = await tx.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      });
      if (session === null) {
        throw new NotFoundError();
      }

      if (input.runId !== undefined) {
        const run = await tx.run.findFirst({
          where: {
            runId: input.runId,
            sessionId,
            ownerId: identity.ownerId,
            tenantId: identity.tenantId,
          },
          select: { runId: true },
        });
        if (run === null) {
          throw new NotFoundError("the referenced run was not found");
        }
      }

      const aggregate = await tx.message.aggregate({
        _max: { ordinal: true },
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const ordinal = (aggregate._max.ordinal ?? 0) + 1;

      const row = await tx.message.create({
        data: {
          messageId: input.messageId,
          sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          runId: input.runId ?? null,
          ordinal,
          role: ROLE_TO_DB[input.role],
          contentRef: input.contentRef,
          provenance:
            input.provenance === undefined ? null : PROVENANCE_TO_DB[input.provenance],
          sensitivity: input.sensitivity,
        },
      });
      return toStoredMessage(row);
    });
  }

  async listMessages(
    identity: WorkloadIdentity,
    sessionId: string,
    page: MessagePage,
  ): Promise<readonly StoredMessage[]> {
    await this.requireSession(identity, sessionId);
    const rows = await this.run(() =>
      this.#client.message.findMany({
        where: {
          sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          ordinal: { gt: page.afterOrdinal },
        },
        orderBy: { ordinal: "asc" },
        take: page.limit,
      }),
    );
    return rows.map(toStoredMessage);
  }

  async appendEvent(
    identity: WorkloadIdentity,
    runId: string,
    input: AppendEventInput,
  ): Promise<StoredEvent> {
    return this.write("event", async (tx) => {
      const run = await tx.run.findFirst({
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      });
      if (run === null) {
        throw new NotFoundError();
      }

      const aggregate = await tx.event.aggregate({
        _max: { sequence: true },
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
      });
      const expected = (aggregate._max.sequence ?? 0n) + 1n;
      if (BigInt(input.sequence) !== expected) {
        throw new ConflictError(
          `event sequence ${input.sequence} is not the next sequence ${expected.toString()}`,
        );
      }

      const row = await tx.event.create({
        data: {
          eventId: input.eventId,
          runId,
          sessionId: run.sessionId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: BigInt(input.sequence),
          type: input.type,
          schemaVersion: "1",
          occurredAt: new Date(input.occurredAt),
          actor: input.actor ?? null,
          payloadRef: input.payloadRef ?? null,
        },
      });
      return toStoredEvent(row);
    });
  }

  async listEvents(
    identity: WorkloadIdentity,
    runId: string,
    page: EventPage,
  ): Promise<readonly StoredEvent[]> {
    await this.requireRun(identity, runId);
    const rows = await this.run(() =>
      this.#client.event.findMany({
        where: {
          runId,
          ownerId: identity.ownerId,
          tenantId: identity.tenantId,
          sequence: { gt: BigInt(page.afterSequence) },
        },
        orderBy: { sequence: "asc" },
        take: page.limit,
      }),
    );
    return rows.map(toStoredEvent);
  }

  private async requireSession(identity: WorkloadIdentity, sessionId: string): Promise<void> {
    const session = await this.run(() =>
      this.#client.session.findFirst({
        where: { sessionId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { sessionId: true },
      }),
    );
    if (session === null) {
      throw new NotFoundError();
    }
  }

  private async requireRun(identity: WorkloadIdentity, runId: string): Promise<void> {
    const run = await this.run(() =>
      this.#client.run.findFirst({
        where: { runId, ownerId: identity.ownerId, tenantId: identity.tenantId },
        select: { runId: true },
      }),
    );
    if (run === null) {
      throw new NotFoundError();
    }
  }

  private async run<T>(operation: () => Promise<T>): Promise<T> {
    try {
      return await operation();
    } catch (error) {
      if (error instanceof PersistenceServiceError) {
        throw error;
      }
      throw new PersistenceUnavailableError();
    }
  }

  private async write<T>(
    subject: string,
    operation: (tx: Transaction) => Promise<T>,
  ): Promise<T> {
    let attempt = 0;
    for (;;) {
      try {
        return await this.#client.$transaction(operation, {
          isolationLevel: Prisma.TransactionIsolationLevel.Serializable,
        });
      } catch (error) {
        if (error instanceof PersistenceServiceError) {
          throw error;
        }
        attempt += 1;
        const code = prismaCode(error);
        const retryable = code === "P2034" || code === "P2002" || code === "P2003";
        if (!retryable || attempt >= MAX_WRITE_ATTEMPTS) {
          throw mapWriteError(error, subject);
        }
        await new Promise((resolve) => setTimeout(resolve, 5 * attempt));
      }
    }
  }
}

function toStoredSession(row: {
  sessionId: string;
  ownerId: string;
  tenantId: string;
  version: number;
  retentionPolicy: string;
  createdAt: Date;
  updatedAt: Date;
}): StoredSession {
  return {
    sessionId: row.sessionId,
    ownerId: row.ownerId,
    tenantId: row.tenantId,
    version: row.version,
    retentionPolicy: row.retentionPolicy,
    createdAt: row.createdAt.toISOString(),
    updatedAt: row.updatedAt.toISOString(),
  };
}

function toStoredMessage(row: {
  messageId: string;
  sessionId: string;
  runId: string | null;
  ordinal: number;
  role: DbMessageRole;
  contentRef: string;
  provenance: DbProvenanceSource | null;
  sensitivity: string;
  createdAt: Date;
}): StoredMessage {
  return {
    messageId: row.messageId,
    sessionId: row.sessionId,
    runId: row.runId,
    ordinal: row.ordinal,
    role: DB_ROLE_TO_WIRE[row.role],
    contentRef: row.contentRef,
    provenance: row.provenance === null ? null : DB_PROVENANCE_TO_WIRE[row.provenance],
    sensitivity: row.sensitivity,
    createdAt: row.createdAt.toISOString(),
  };
}

function toStoredEvent(row: {
  eventId: string;
  runId: string;
  sessionId: string;
  sequence: bigint;
  type: string;
  schemaVersion: string;
  occurredAt: Date;
  actor: string | null;
  payloadRef: string | null;
}): StoredEvent {
  return {
    eventId: row.eventId,
    runId: row.runId,
    sessionId: row.sessionId,
    sequence: bigintToNumber(row.sequence, "event sequence"),
    type: row.type,
    schemaVersion: row.schemaVersion,
    occurredAt: row.occurredAt.toISOString(),
    actor: row.actor,
    payloadRef: row.payloadRef,
  };
}

function bigintToNumber(value: bigint, field: string): number {
  if (value > BigInt(Number.MAX_SAFE_INTEGER)) {
    throw new PersistenceUnavailableError(`${field} exceeds the safe integer range`);
  }
  return Number(value);
}

function prismaCode(error: unknown): string | undefined {
  if (error instanceof Prisma.PrismaClientKnownRequestError) {
    return error.code;
  }
  if (typeof error === "object" && error !== null && "code" in error) {
    const code = (error as { code?: unknown }).code;
    if (typeof code === "string") {
      return code;
    }
  }
  return undefined;
}

/** Map a database failure to a contract category without leaking SQL. */
function mapWriteError(error: unknown, subject: string): PersistenceServiceError {
  if (error instanceof PersistenceServiceError) {
    return error;
  }
  switch (prismaCode(error)) {
    case "P2002":
      return new ConflictError(`the ${subject} already exists`);
    case "P2003":
      return new ConflictError(`the ${subject} owner scope is not provisioned`);
    case "P2034":
      return new ConflictError("the write conflicted with a concurrent commit");
    default:
      return new PersistenceUnavailableError();
  }
}
