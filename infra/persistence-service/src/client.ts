import { PrismaPg } from "@prisma/adapter-pg";

import { PrismaClient } from "../prisma/generated/client.js";

/** Bounded connection settings for one service process. */
export interface PersistenceClientOptions {
  readonly connectionString: string;
  readonly maxConnections?: number;
  readonly connectionTimeoutMs?: number;
  readonly idleTimeoutMs?: number;
}

/**
 * Build a Prisma Client bound to PostgreSQL through the official driver
 * adapter. Prisma ORM 7 has no query engine binary, so the adapter is required
 * rather than optional.
 *
 * The pool is deliberately bounded per process: the service owns all database
 * access, so connection count is a deployment property, not a caller choice.
 */
export function createPersistenceClient(options: PersistenceClientOptions): PrismaClient {
  const adapter = new PrismaPg({
    connectionString: options.connectionString,
    max: options.maxConnections ?? 10,
    connectionTimeoutMillis: options.connectionTimeoutMs ?? 5_000,
    idleTimeoutMillis: options.idleTimeoutMs ?? 30_000,
    application_name: "yantra-persistence-service",
  });

  return new PrismaClient({ adapter });
}

/** A client created by {@link createPersistenceClient}. */
export type PersistenceClient = ReturnType<typeof createPersistenceClient>;

/**
 * Build a client from `DATABASE_URL`. The URL is a deployment secret supplied
 * by the environment; it is never defaulted here, so a missing value fails
 * before the service accepts requests instead of silently using a placeholder.
 */
export function createPersistenceClientFromEnv(
  env: NodeJS.ProcessEnv = process.env,
): PersistenceClient {
  const connectionString = env["DATABASE_URL"];
  if (connectionString === undefined || connectionString.length === 0) {
    throw new Error("DATABASE_URL must be set for the persistence service");
  }
  return createPersistenceClient({ connectionString });
}

/** Close pooled connections during graceful shutdown. */
export async function closePersistenceClient(client: PersistenceClient): Promise<void> {
  await client.$disconnect();
}
