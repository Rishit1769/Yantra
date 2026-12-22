// Disposable live HTTPS fixture for the Python transition/checkpoint parity
// arm.
//
// The Python test supplies a migrated PostgreSQL URL, a disposable TLS
// certificate generated with `openssl`, and a descriptor path. This script:
//
//   1. provisions one primary and one foreign owner row with random identities;
//   2. starts the package's real bounded HTTPS listener over the Prisma store;
//   3. writes the origin, CA path and fixture bearer tokens to the descriptor;
//   4. serves until SIGTERM/SIGINT, then closes the listener and the pool.
//
// It exists only under `tests/` and is never part of the service build. It
// carries no production credential: the tokens are local fixture strings and
// the certificate lives in a temporary directory owned by the test.

import { randomUUID } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import process from "node:process";

import {
  closePersistenceClient,
  createPersistenceClient,
  PrismaPersistenceStore,
  startHttpsServer,
} from "../../dist/src/index.js";

const databaseUrl = process.env["YANTRA_FIXTURE_POSTGRES_URL"];
const keyPath = process.env["YANTRA_FIXTURE_TLS_KEY"];
const certPath = process.env["YANTRA_FIXTURE_TLS_CERT"];
const descriptorPath = process.env["YANTRA_FIXTURE_DESCRIPTOR_PATH"];

if (!databaseUrl) {
  throw new Error("YANTRA_FIXTURE_POSTGRES_URL is required");
}
if (!keyPath || !certPath) {
  throw new Error("YANTRA_FIXTURE_TLS_KEY and YANTRA_FIXTURE_TLS_CERT are required");
}
if (!descriptorPath) {
  throw new Error("YANTRA_FIXTURE_DESCRIPTOR_PATH is required");
}

const primaryToken = randomUUID();
const foreignToken = randomUUID();
const scopes = ["sessions:read", "sessions:write", "events:read", "events:write", "leases:write"];

const primary = {
  subjectId: "fixture-primary",
  ownerId: randomUUID(),
  tenantId: randomUUID(),
  scopes,
};
const foreign = {
  subjectId: "fixture-foreign",
  ownerId: randomUUID(),
  tenantId: randomUUID(),
  scopes,
};

const tokens = new Map([
  [primaryToken, primary],
  [foreignToken, foreign],
]);
const verifier = {
  async verify(token) {
    return tokens.get(token) ?? null;
  },
};

const client = createPersistenceClient({ connectionString: databaseUrl });
let server;

try {
  const store = new PrismaPersistenceStore(client);
  for (const identity of [primary, foreign]) {
    await client.owner.create({
      data: {
        ownerId: identity.ownerId,
        tenantId: identity.tenantId,
        display: "transition-parity-fixture",
      },
    });
  }

  server = await startHttpsServer({
    verifier,
    store,
    tls: {
      key: readFileSync(keyPath),
      cert: readFileSync(certPath),
    },
  });

  const descriptor = {
    origin: server.origin,
    primary: { ...primary, token: primaryToken },
    foreign: { ...foreign, token: foreignToken },
  };
  writeFileSync(descriptorPath, JSON.stringify(descriptor), { mode: 0o600 });
  process.stdout.write("READY\n");
} catch {
  process.stderr.write("The disposable persistence fixture could not start.\n");
  await closePersistenceClient(client);
  process.exit(1);
}

let closing = false;
async function shutdown() {
  if (closing) {
    return;
  }
  closing = true;
  try {
    if (server !== undefined) {
      await server.close();
    }
  } finally {
    await closePersistenceClient(client);
    process.exit(0);
  }
}

process.on("SIGTERM", () => {
  void shutdown();
});
process.on("SIGINT", () => {
  void shutdown();
});
