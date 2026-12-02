// Live HTTPS tests for the bounded persistence listener.
//
// A disposable self-signed certificate is generated into a temporary directory
// at test time and removed afterwards. No key or certificate material is
// committed. Each test binds real TLS on a loopback ephemeral port and closes
// the listener in `finally`, so this exercises the actual wire path rather than
// a mock.
//
// If `openssl` is unavailable on the host, the wire tests are skipped with an
// explicit reason instead of silently passing.

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import https from "node:https";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { after, before, describe, it } from "node:test";

import {
  NotFoundError,
  startHttpsServer,
} from "../dist/src/index.js";

const OWNER = "11111111-1111-4111-8111-111111111111";
const TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const SESSION_ID = "33333333-3333-4333-8333-333333333333";

const fixtures = new Map([
  [
    "fixture-token",
    {
      subjectId: "fixture-workload",
      ownerId: OWNER,
      tenantId: TENANT,
      scopes: ["sessions:read", "sessions:write", "events:read", "events:write"],
    },
  ],
]);

const verifier = {
  async verify(token) {
    return fixtures.get(token) ?? null;
  },
};

class FakeStore {
  constructor() {
    this.sessions = new Map();
    this.calls = 0;
    this.gate = null;
    this.entered = null;
    this.enteredResolve = null;
    this.gateResolve = null;
  }

  key(identity, sessionId) {
    return `${identity.ownerId}/${identity.tenantId}/${sessionId}`;
  }

  /** Make the next store call block until `release()` is invoked. */
  blockNext() {
    this.entered = new Promise((resolve) => {
      this.enteredResolve = resolve;
    });
    this.gate = new Promise((resolve) => {
      this.gateResolve = resolve;
    });
  }

  release() {
    if (this.gateResolve !== null) {
      this.gateResolve();
      this.gateResolve = null;
    }
    this.gate = null;
  }

  async waitUntilEntered() {
    await this.entered;
  }

  async createSession(identity, input) {
    this.calls += 1;
    const key = this.key(identity, input.sessionId);
    const now = new Date().toISOString();
    const stored = {
      sessionId: input.sessionId,
      ownerId: identity.ownerId,
      tenantId: identity.tenantId,
      version: 1,
      retentionPolicy: input.retentionPolicy,
      createdAt: now,
      updatedAt: now,
    };
    this.sessions.set(key, stored);
    return stored;
  }

  async getSession(identity, sessionId) {
    this.calls += 1;
    const gate = this.gate;
    if (gate !== null) {
      if (this.enteredResolve !== null) {
        this.enteredResolve();
        this.enteredResolve = null;
      }
      await gate;
    }
    const stored = this.sessions.get(this.key(identity, sessionId));
    if (stored === undefined) {
      throw new NotFoundError();
    }
    return stored;
  }

  async appendMessage() {
    throw new Error("appendMessage is not used by the HTTPS listener tests");
  }

  async listMessages() {
    throw new Error("listMessages is not used by the HTTPS listener tests");
  }

  async appendEvent() {
    throw new Error("appendEvent is not used by the HTTPS listener tests");
  }

  async listEvents() {
    throw new Error("listEvents is not used by the HTTPS listener tests");
  }
}

let fixture = null;
let fixtureError = null;

before(() => {
  const directory = mkdtempSync(join(tmpdir(), "yantra-persistence-tls-"));
  try {
    const keyPath = join(directory, "server-key.pem");
    const certPath = join(directory, "server-cert.pem");
    execFileSync(
      "openssl",
      [
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        keyPath,
        "-out",
        certPath,
        "-days",
        "1",
        "-subj",
        "/CN=localhost",
        "-addext",
        "subjectAltName=DNS:localhost,IP:127.0.0.1",
      ],
      { stdio: "ignore" },
    );
    fixture = {
      directory,
      key: readFileSync(keyPath),
      cert: readFileSync(certPath),
    };
  } catch (error) {
    fixtureError = error;
    rmSync(directory, { recursive: true, force: true });
  }
});

after(() => {
  if (fixture !== null) {
    rmSync(fixture.directory, { recursive: true, force: true });
  }
});

function skipReason() {
  if (fixture !== null) {
    return false;
  }
  return `openssl unavailable for disposable TLS fixture: ${fixtureError?.message ?? "unknown"}`;
}

async function withServer(options, run) {
  const store = new FakeStore();
  const server = await startHttpsServer({
    verifier,
    store,
    tls: { key: fixture.key, cert: fixture.cert },
    ...options,
  });
  try {
    return await run(server, store);
  } finally {
    await server.close();
  }
}

async function waitFor(predicate, timeoutMs = 2_000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) {
      throw new Error("condition was not met within the test deadline");
    }
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
}

/**
 * Minimal HTTPS client that trusts the disposable certificate. It resolves on
 * the response even if the server closes the socket after a bound violation,
 * which is the correct behaviour for a rejected streaming body.
 */
function request(origin, options = {}) {
  const {
    method = "GET",
    path = "/",
    headers = {},
    body,
    chunked = false,
    timeout = 5_000,
  } = options;

  return new Promise((resolve, reject) => {
    const url = new URL(path, origin);
    const requestHeaders = { ...headers };
    if (body !== undefined) {
      requestHeaders["content-type"] = "application/json";
      if (!chunked) {
        requestHeaders["content-length"] = String(Buffer.byteLength(body));
      }
    }

    const requestUnderTest = https.request(
      url,
      {
        method,
        headers: requestHeaders,
        ca: fixture.cert,
        agent: false,
        timeout,
      },
      (response) => {
        const chunks = [];
        let finished = false;
        const settle = () => {
          if (finished) {
            return;
          }
          finished = true;
          const text = Buffer.concat(chunks).toString("utf8");
          let json = null;
          try {
            json = JSON.parse(text);
          } catch {
            json = null;
          }
          resolve({ status: response.statusCode, headers: response.headers, text, json });
        };
        response.on("data", (chunk) => chunks.push(chunk));
        response.on("end", settle);
        response.on("close", settle);
        response.on("aborted", settle);
      },
    );

    let responded = false;
    requestUnderTest.on("response", () => {
      responded = true;
    });
    requestUnderTest.on("error", (error) => {
      if (!responded) {
        reject(error);
      }
    });
    requestUnderTest.on("timeout", () => {
      requestUnderTest.destroy(new Error("client timeout"));
    });

    if (body !== undefined) {
      const payload = Buffer.from(body, "utf8");
      if (chunked) {
        const midpoint = Math.floor(payload.length / 2);
        requestUnderTest.write(payload.subarray(0, midpoint));
        setTimeout(() => {
          if (!requestUnderTest.destroyed) {
            requestUnderTest.end(payload.subarray(midpoint));
          }
        }, 5);
      } else {
        requestUnderTest.end(payload);
      }
    } else {
      requestUnderTest.end();
    }
  });
}

function authorization() {
  return { authorization: "Bearer fixture-token" };
}

describe("HTTPS listener", () => {
  it("rejects missing TLS material before binding", async () => {
    await assert.rejects(
      startHttpsServer({
        verifier,
        store: new FakeStore(),
        tls: { key: "", cert: "not-a-certificate" },
      }),
      TypeError,
    );
  });

  it("binds loopback on an ephemeral port and closes cleanly", { skip: skipReason() }, async () => {
    let server;
    await withServer({}, async (running) => {
      server = running;
      assert.equal(running.host, "127.0.0.1");
      assert.ok(running.port > 0);
      assert.equal(running.tlsMinVersion, "TLSv1.2");
      assert.equal(running.maxConnections, 100);
      assert.match(running.origin, /^https:\/\/127\.0\.0\.1:\d+$/);
      assert.equal(running.activeConnections(), 0);

      const health = await request(running.origin, { path: "/v1/health" });
      assert.equal(health.status, 200);
      assert.equal(health.json.status, "ok");
    });

    assert.equal(server.server.listening, false);
    await assert.rejects(request(server.origin, { path: "/v1/health" }));
  });

  it("serves a configured identity and creates a session over TLS", { skip: skipReason() }, async () => {
    await withServer({}, async (server, store) => {
      const created = await request(server.origin, {
        method: "POST",
        path: "/v1/sessions",
        headers: authorization(),
        body: JSON.stringify({ sessionId: SESSION_ID, retentionPolicy: "standard" }),
      });
      assert.equal(created.status, 201);
      assert.equal(created.json.schemaVersion, "1");
      assert.equal(created.json.session.sessionId, SESSION_ID);
      assert.equal(created.json.session.ownerId, OWNER);
      assert.equal(created.json.session.tenantId, TENANT);
      assert.equal(store.calls, 1);

      const read = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(read.status, 200);
      assert.equal(read.json.session.retentionPolicy, "standard");
    });
  });

  it("denies a missing identity without touching the store", { skip: skipReason() }, async () => {
    await withServer({}, async (server, store) => {
      const denied = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
      });
      assert.equal(denied.status, 401);
      assert.equal(denied.json.error.code, "unauthenticated");
      assert.equal(denied.headers["www-authenticate"], "Bearer");
      assert.equal(store.calls, 0);
    });
  });

  it("rejects malformed UTF-8 inside JSON", { skip: skipReason() }, async () => {
    await withServer({}, async (server, store) => {
      const body = Buffer.concat([
        Buffer.from(`{"sessionId":"${SESSION_ID}","retentionPolicy":"`, "utf8"),
        Buffer.from([0x80]),
        Buffer.from('"}', "utf8"),
      ]);
      const result = await request(server.origin, {
        method: "POST",
        path: "/v1/sessions",
        headers: authorization(),
        body,
      });
      assert.equal(result.status, 400);
      assert.equal(result.json.error.code, "invalid_request");
      assert.equal(store.calls, 0);
    });
  });

  it("rejects an over-limit streaming body with 413", { skip: skipReason() }, async () => {
    await withServer({ maxRequestBytes: 64 }, async (server, store) => {
      const rejected = await request(server.origin, {
        method: "POST",
        path: "/v1/sessions",
        headers: authorization(),
        body: JSON.stringify({ retentionPolicy: "x".repeat(4_096) }),
        chunked: true,
      });
      assert.equal(rejected.status, 413);
      assert.equal(rejected.json.error.code, "payload_too_large");
      assert.equal(store.calls, 0);
    });
  });

  it("rejects out-of-range timer and admission configuration before binding", async () => {
    const base = {
      verifier,
      store: new FakeStore(),
      tls: { key: "unused-key", cert: "unused-cert" },
    };
    await assert.rejects(
      startHttpsServer({ ...base, requestTimeoutMs: 2_147_483_648 }),
      TypeError,
    );
    await assert.rejects(startHttpsServer({ ...base, headersTimeoutMs: 0 }), TypeError);
    await assert.rejects(startHttpsServer({ ...base, maxConcurrentHandlers: 0 }), TypeError);
  });

  it("rejects an oversized declared body before sending 100 Continue", { skip: skipReason() }, async () => {
    await withServer({ maxRequestBytes: 64 }, async (server, store) => {
      let continued = false;
      const result = await new Promise((resolve, reject) => {
        const requestUnderTest = https.request(
          new URL("/v1/sessions", server.origin),
          {
            method: "POST",
            headers: {
              ...authorization(),
              "content-length": "4096",
              expect: "100-continue",
            },
            ca: fixture.cert,
            agent: false,
          },
          (response) => {
            const chunks = [];
            response.on("data", (chunk) => chunks.push(chunk));
            response.on("end", () => {
              resolve({
                status: response.statusCode,
                text: Buffer.concat(chunks).toString("utf8"),
              });
            });
            response.on("error", reject);
          },
        );
        requestUnderTest.on("continue", () => {
          continued = true;
          requestUnderTest.end();
        });
        requestUnderTest.on("error", reject);
        requestUnderTest.flushHeaders();
      });

      assert.equal(continued, false);
      assert.equal(result.status, 413);
      assert.equal(JSON.parse(result.text).error.code, "payload_too_large");
      assert.equal(store.calls, 0);
    });
  });

  it("caps concurrent handlers with 503 and recovers after a slot releases", { skip: skipReason() }, async () => {
    await withServer({ maxConcurrentHandlers: 1 }, async (server, store) => {
      store.blockNext();
      const first = request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      await store.waitUntilEntered();
      assert.equal(server.activeHandlers(), 1);

      const overloaded = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(overloaded.status, 503);
      assert.equal(overloaded.json.error.code, "service_overloaded");
      assert.equal(overloaded.headers["retry-after"], "1");
      assert.equal(store.calls, 1);

      store.release();
      const firstResult = await first;
      assert.equal(firstResult.status, 404);
      assert.equal(firstResult.json.error.code, "not_found");
      await waitFor(() => server.activeHandlers() === 0);

      const recovered = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(recovered.status, 404);
      assert.equal(store.calls, 2);
    });
  });

  it("holds the handler slot after a timeout until the handler settles", { skip: skipReason() }, async () => {
    await withServer({ maxConcurrentHandlers: 1, requestTimeoutMs: 50 }, async (server, store) => {
      store.blockNext();
      const timedOut = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(timedOut.status, 408);
      assert.equal(timedOut.json.error.code, "request_timeout");

      // The client is gone but the store promise is still pending, so the
      // admission slot must remain held instead of being released on socket
      // close.
      assert.equal(server.activeHandlers(), 1);

      const overloaded = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(overloaded.status, 503);
      assert.equal(overloaded.json.error.code, "service_overloaded");

      store.release();
      await waitFor(() => server.activeHandlers() === 0);

      const recovered = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(recovered.status, 404);
    });
  });

  it("holds the handler slot after a client disconnect until the handler settles", { skip: skipReason() }, async () => {
    await withServer({ maxConcurrentHandlers: 1 }, async (server, store) => {
      store.blockNext();
      const client = https.request(new URL(`/v1/sessions/${SESSION_ID}`, server.origin), {
        method: "GET",
        headers: authorization(),
        ca: fixture.cert,
        agent: false,
      });
      client.on("error", () => {
        // The deliberate disconnect surfaces as a client error.
      });
      client.end();
      await store.waitUntilEntered();
      assert.equal(server.activeHandlers(), 1);

      client.destroy();
      await waitFor(() => server.activeConnections() === 0);

      // The socket is gone but the deferred store promise still owns the slot.
      assert.equal(server.activeHandlers(), 1);
      const overloaded = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(overloaded.status, 503);
      assert.equal(overloaded.json.error.code, "service_overloaded");

      store.release();
      await waitFor(() => server.activeHandlers() === 0);

      const recovered = await request(server.origin, {
        path: `/v1/sessions/${SESSION_ID}`,
        headers: authorization(),
      });
      assert.equal(recovered.status, 404);
    });
  });

  it("closes concurrently and idempotently with a bounded grace", { skip: skipReason() }, async () => {
    const store = new FakeStore();
    const server = await startHttpsServer({
      verifier,
      store,
      tls: { key: fixture.key, cert: fixture.cert },
    });

    await assert.rejects(server.close(-1), TypeError);
    await assert.rejects(server.close(2_147_483_648), TypeError);
    await Promise.all([server.close(20), server.close(20), server.close(20)]);
    assert.equal(server.server.listening, false);
    assert.equal(server.activeConnections(), 0);
    await assert.rejects(request(server.origin, { path: "/v1/health" }));
  });

  it("tears down a socket that never completes the TLS handshake", { skip: skipReason() }, async () => {
    const store = new FakeStore();
    const server = await startHttpsServer({
      verifier,
      store,
      tls: { key: fixture.key, cert: fixture.cert },
    });

    const socket = net.connect({ host: server.host, port: server.port });
    socket.on("error", () => {
      // A reset during forced teardown is expected.
    });
    await new Promise((resolve, reject) => {
      socket.once("connect", resolve);
      socket.once("error", reject);
    });
    await waitFor(() => server.activeConnections() === 1);

    await server.close(20);
    assert.equal(server.server.listening, false);
    await waitFor(() => socket.destroyed);
    assert.equal(socket.destroyed, true);
    assert.equal(server.activeConnections(), 0);
  });
});
