/**
 * Bounded Node HTTPS listener for the persistence service handler.
 *
 * This is an optional transport wrapper around {@link createBearerHandler}. It
 * adds exactly the deployment concerns the transport-neutral handler leaves
 * out: TLS termination with a caller-owned key and certificate, a TLS 1.2
 * floor, a loopback default, bounded streaming bytes, bounded headers and
 * request time, a connection cap, a listener-wide handler admission cap and
 * stable JSON errors. It does not change routing, authentication, payload
 * semantics or the existing body limit.
 *
 * Admission is counted from request start until the handler promise actually
 * settles, not until the response is written or the socket closes. A client
 * timeout or disconnect therefore does not free the slot while a store write
 * is still in flight; excess work is rejected with a stable `503
 * service_overloaded` instead of being queued without bound. Because a
 * timed-out mutation may still commit after the `408`, a timeout means the
 * outcome is unknown: callers must retry idempotently or re-read state.
 *
 * Nothing is logged. Raw bodies, bearer tokens, credential values and thrown
 * exception details are deliberately not written anywhere. Every failure the
 * listener itself produces uses the same `{ error: { code, message } }`
 * envelope as the handler.
 *
 * The listener is optional infrastructure: importing it neither opens a socket
 * nor reads a certificate. `startHttpsServer` is only called by a deployment
 * that has chosen to run the shared persistence service.
 */

import { createServer, type Server } from "node:https";
import type { IncomingMessage, ServerResponse } from "node:http";
import type { Socket } from "node:net";

import type { TokenVerifier } from "./auth.js";
import { MAX_REQUEST_BYTES } from "./contracts.js";
import { createBearerHandler, type ServiceHandler, type ServiceResponse } from "./http.js";
import type { PersistenceStore } from "./store.js";

/** TLS floor enforced by the listener. */
export const TLS_MIN_VERSION = "TLSv1.2" as const;

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT = 0;
const DEFAULT_MAX_HEADER_BYTES = 16_384;
const DEFAULT_HEADERS_TIMEOUT_MS = 10_000;
const DEFAULT_REQUEST_TIMEOUT_MS = 30_000;
const DEFAULT_MAX_CONNECTIONS = 100;
const DEFAULT_SHUTDOWN_GRACE_MS = 5_000;

/** Largest delay Node's `setTimeout` accepts; larger values fire immediately. */
const MAX_TIMER_MS = 2_147_483_647;

const UTF8_DECODER = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const JSON_CONTENT_TYPE = "application/json; charset=utf-8";
const INTERNAL_ERROR_MESSAGE = "the persistence service failed to process the request";
const PAYLOAD_TOO_LARGE_MESSAGE = "the request body exceeds the configured limit";
const REQUEST_TIMEOUT_MESSAGE = "the request exceeded the configured deadline";
const OVERLOADED_MESSAGE = "the listener is at its concurrent handler limit";

/** Caller-owned server TLS material. The listener never generates or stores it. */
export interface HttpsServerTlsOptions {
  readonly key: string | Buffer;
  readonly cert: string | Buffer;
  readonly ca?: string | Buffer | (string | Buffer)[];
  readonly passphrase?: string;
}

export interface HttpsServerOptions {
  /** Injected workload-identity verifier; the listener never mints identity. */
  readonly verifier: TokenVerifier;
  /** Injected store; all owner/tenant enforcement stays in the store. */
  readonly store: PersistenceStore;
  /** Caller-owned key and certificate. Required. */
  readonly tls: HttpsServerTlsOptions;
  /** Bind address; defaults to loopback. */
  readonly host?: string;
  /** Bind port; defaults to an ephemeral port. */
  readonly port?: number;
  /** Hard body cap; defaults to the handler's `MAX_REQUEST_BYTES`. */
  readonly maxRequestBytes?: number;
  /** Header size cap; defaults to 16 KiB. */
  readonly maxHeaderBytes?: number;
  /** Header/handshake deadline; defaults to 10 seconds. */
  readonly headersTimeoutMs?: number;
  /** Whole-request deadline including handler execution; defaults to 30 seconds. */
  readonly requestTimeoutMs?: number;
  /** Concurrent TCP connection cap; defaults to 100. */
  readonly maxConnections?: number;
  /**
   * Concurrent handler admission cap; defaults to `maxConnections`. A slot is
   * held until the handler promise settles, even after a client timeout.
   */
  readonly maxConcurrentHandlers?: number;
}

/** A listening HTTPS server plus its teardown handle. */
export interface RunningHttpsServer {
  readonly server: Server;
  readonly host: string;
  readonly port: number;
  readonly origin: string;
  readonly tlsMinVersion: typeof TLS_MIN_VERSION;
  readonly maxConnections: number;
  readonly maxConcurrentHandlers: number;
  /** Connections currently open, counted from TCP accept to socket close. */
  activeConnections(): number;
  /** Requests currently admitted and not yet settled. */
  activeHandlers(): number;
  /**
   * Stop accepting, drain idle sockets, then force-close after a grace period.
   * Concurrent and repeated calls return the same teardown promise.
   */
  close(graceMs?: number): Promise<void>;
}

interface HttpErrorEnvelope {
  readonly error: { readonly code: string; readonly message: string };
}

interface AdmissionController {
  readonly limit: number;
  active(): number;
  tryAcquire(): boolean;
  release(): void;
}

function errorBody(code: string, message: string): string {
  const envelope: HttpErrorEnvelope = { error: { code, message } };
  return JSON.stringify(envelope);
}

function nonEmptyTlsValue(value: string | Buffer | undefined, field: string): void {
  if (value === undefined) {
    throw new TypeError(`tls.${field} is required for the HTTPS listener`);
  }
  if ((typeof value === "string" || Buffer.isBuffer(value)) && value.length === 0) {
    throw new TypeError(`tls.${field} must not be empty`);
  }
}

function positiveInteger(
  value: number | undefined,
  field: string,
  fallback: number,
  max = Number.MAX_SAFE_INTEGER,
): number {
  if (value === undefined) {
    return fallback;
  }
  if (!Number.isSafeInteger(value) || value < 1 || value > max) {
    throw new TypeError(`${field} must be an integer between 1 and ${max}`);
  }
  return value;
}

function nonNegativeInteger(
  value: number | undefined,
  field: string,
  fallback: number,
  max = Number.MAX_SAFE_INTEGER,
): number {
  if (value === undefined) {
    return fallback;
  }
  if (!Number.isSafeInteger(value) || value < 0 || value > max) {
    throw new TypeError(`${field} must be an integer between 0 and ${max}`);
  }
  return value;
}

function validateOptions(options: HttpsServerOptions): void {
  if (typeof options.verifier !== "object" || options.verifier === null) {
    throw new TypeError("verifier is required");
  }
  if (typeof options.store !== "object" || options.store === null) {
    throw new TypeError("store is required");
  }
  if (typeof options.tls !== "object" || options.tls === null) {
    throw new TypeError("tls is required");
  }
  nonEmptyTlsValue(options.tls.key, "key");
  nonEmptyTlsValue(options.tls.cert, "cert");
}

function createAdmission(limit: number): AdmissionController {
  let active = 0;
  return {
    limit,
    active: () => active,
    tryAcquire: () => {
      if (active >= limit) {
        return false;
      }
      active += 1;
      return true;
    },
    release: () => {
      // Releasing is idempotent; a handler path must never drive the count
      // negative even if a future refactor releases twice.
      if (active > 0) {
        active -= 1;
      }
    },
  };
}

function requestHeaders(request: IncomingMessage): Record<string, string | undefined> {
  const headers: Record<string, string | undefined> = {};
  for (const [name, value] of Object.entries(request.headers)) {
    if (value === undefined) {
      continue;
    }
    headers[name] = Array.isArray(value) ? value.join(", ") : value;
  }
  return headers;
}

function writeResponse(
  response: ServerResponse,
  status: number,
  headers: Readonly<Record<string, string>>,
  body: string,
): void {
  if (response.writableEnded || response.destroyed) {
    return;
  }
  const payload = Buffer.from(body, "utf8");
  response.writeHead(status, { ...headers, "content-length": String(payload.byteLength) });
  response.end(payload);
}

function formatHost(host: string): string {
  return host.includes(":") ? `[${host}]` : host;
}

function declaredBodyExceeds(request: IncomingMessage, maxRequestBytes: number): boolean {
  const declaredLength = request.headers["content-length"];
  if (typeof declaredLength !== "string") {
    return false;
  }
  const length = Number(declaredLength);
  return Number.isFinite(length) && length > maxRequestBytes;
}

/** Reject an `Expect: 100-continue` body before the client is told to send it. */
function rejectOversizedBody(request: IncomingMessage, response: ServerResponse): void {
  request.resume();
  writeResponse(
    response,
    413,
    { "content-type": JSON_CONTENT_TYPE, "cache-control": "no-store", connection: "close" },
    errorBody("payload_too_large", PAYLOAD_TOO_LARGE_MESSAGE),
  );
  response.once("finish", () => {
    if (!request.destroyed) {
      request.destroy();
    }
  });
}

/** Reject excess work without touching authentication or the store. */
function rejectOverloaded(request: IncomingMessage, response: ServerResponse): void {
  request.resume();
  writeResponse(
    response,
    503,
    {
      "content-type": JSON_CONTENT_TYPE,
      "cache-control": "no-store",
      connection: "close",
      "retry-after": "1",
    },
    errorBody("service_overloaded", OVERLOADED_MESSAGE),
  );
  response.once("finish", () => {
    if (!request.destroyed) {
      request.destroy();
    }
  });
}

/** Bind a TLS listener and return after it is accepting connections. */
export async function startHttpsServer(
  options: HttpsServerOptions,
): Promise<RunningHttpsServer> {
  validateOptions(options);

  const host = options.host ?? DEFAULT_HOST;
  const port = options.port ?? DEFAULT_PORT;
  const maxRequestBytes = positiveInteger(
    options.maxRequestBytes,
    "maxRequestBytes",
    MAX_REQUEST_BYTES,
  );
  const maxHeaderBytes = positiveInteger(
    options.maxHeaderBytes,
    "maxHeaderBytes",
    DEFAULT_MAX_HEADER_BYTES,
  );
  const headersTimeoutMs = positiveInteger(
    options.headersTimeoutMs,
    "headersTimeoutMs",
    DEFAULT_HEADERS_TIMEOUT_MS,
    MAX_TIMER_MS,
  );
  const requestTimeoutMs = positiveInteger(
    options.requestTimeoutMs,
    "requestTimeoutMs",
    DEFAULT_REQUEST_TIMEOUT_MS,
    MAX_TIMER_MS,
  );
  const maxConnections = positiveInteger(
    options.maxConnections,
    "maxConnections",
    DEFAULT_MAX_CONNECTIONS,
  );
  const maxConcurrentHandlers = positiveInteger(
    options.maxConcurrentHandlers,
    "maxConcurrentHandlers",
    maxConnections,
  );

  const handler: ServiceHandler = createBearerHandler(
    options.verifier,
    options.store,
    maxRequestBytes,
  );
  const admission = createAdmission(maxConcurrentHandlers);

  const server = createServer(
    {
      key: options.tls.key,
      cert: options.tls.cert,
      ...(options.tls.ca === undefined ? {} : { ca: options.tls.ca }),
      ...(options.tls.passphrase === undefined ? {} : { passphrase: options.tls.passphrase }),
      minVersion: TLS_MIN_VERSION,
      maxHeaderSize: maxHeaderBytes,
      handshakeTimeout: headersTimeoutMs,
      headersTimeout: headersTimeoutMs,
      connectionsCheckingInterval: Math.min(headersTimeoutMs, 1_000),
      // Disable Node's own request timeout so every deadline failure uses the
      // stable envelope below rather than Node's plain-text 408.
      requestTimeout: 0,
    },
    (request, response) => {
      void handleRequest(
        request,
        response,
        handler,
        maxRequestBytes,
        requestTimeoutMs,
        admission,
      );
    },
  );

  server.maxConnections = maxConnections;

  // Raw TCP sockets are tracked from accept, so teardown also covers sockets
  // that never finish the TLS handshake and may not appear in Node's HTTP
  // connection bookkeeping. Once close starts, a late accepted socket is
  // destroyed immediately instead of escaping the teardown set.
  let closing = false;
  const sockets = new Set<Socket>();
  server.on("connection", (socket: Socket) => {
    sockets.add(socket);
    socket.once("close", () => {
      sockets.delete(socket);
    });
    if (closing) {
      socket.destroy();
    }
  });

  // `Expect: 100-continue` is answered explicitly: an oversized declared body
  // is rejected before Node would otherwise send `100 Continue`. Otherwise
  // admission is checked before inviting the body and the slot is handed to
  // the request path.
  server.on("checkContinue", (request, response) => {
    if (response.writableEnded || response.destroyed) {
      request.destroy();
      return;
    }
    if (declaredBodyExceeds(request, maxRequestBytes)) {
      rejectOversizedBody(request, response);
      return;
    }
    if (!admission.tryAcquire()) {
      rejectOverloaded(request, response);
      return;
    }
    try {
      response.writeContinue();
    } catch {
      admission.release();
      request.destroy();
      return;
    }
    void handleRequest(
      request,
      response,
      handler,
      maxRequestBytes,
      requestTimeoutMs,
      admission,
      true,
    );
  });

  // A handshake or HTTP parse failure is answered with the same bounded
  // envelope. Nothing about the peer or the error is logged.
  server.on("clientError", (_error, socket) => {
    if (!socket.writable || socket.destroyed) {
      socket.destroy();
      return;
    }
    const body = errorBody("bad_request", "the request could not be parsed");
    socket.end(
      "HTTP/1.1 400 Bad Request\r\n" +
        `Content-Type: ${JSON_CONTENT_TYPE}\r\n` +
        `Content-Length: ${Buffer.byteLength(body)}\r\n` +
        "Connection: close\r\n\r\n" +
        body,
    );
  });
  server.on("tlsClientError", () => {
    // Fail the handshake silently; the client sees the TLS error.
  });

  let closePromise: Promise<void> | undefined;
  const close = (graceMs = DEFAULT_SHUTDOWN_GRACE_MS): Promise<void> => {
    let grace: number;
    try {
      grace = nonNegativeInteger(graceMs, "graceMs", DEFAULT_SHUTDOWN_GRACE_MS, MAX_TIMER_MS);
    } catch (error) {
      return Promise.reject(error);
    }
    // The first caller's grace period wins; concurrent and later callers await
    // the same teardown instead of issuing a second `server.close`.
    closing = true;
    closePromise ??= closeListener(server, grace, sockets);
    return closePromise;
  };

  await new Promise<void>((resolve, reject) => {
    const onError = (error: Error): void => {
      server.off("listening", onListening);
      reject(error);
    };
    const onListening = (): void => {
      server.off("error", onError);
      resolve();
    };
    server.once("error", onError);
    server.once("listening", onListening);
    server.listen({ host, port, exclusive: true });
  });

  const address = server.address();
  if (address === null || typeof address === "string") {
    await close();
    throw new Error("the HTTPS listener did not report a bound address");
  }

  return {
    server,
    host: address.address,
    port: address.port,
    origin: `https://${formatHost(address.address)}:${address.port}`,
    tlsMinVersion: TLS_MIN_VERSION,
    maxConnections,
    maxConcurrentHandlers,
    activeConnections: () => sockets.size,
    activeHandlers: () => admission.active(),
    close,
  };
}

/**
 * Read one bounded body, run the handler and answer. The admission slot is
 * released in `finally` after the handler promise settles, so a client timeout
 * or disconnect cannot free capacity while the store is still working.
 */
async function handleRequest(
  request: IncomingMessage,
  response: ServerResponse,
  handler: ServiceHandler,
  maxRequestBytes: number,
  requestTimeoutMs: number,
  admission: AdmissionController,
  admitted = false,
): Promise<void> {
  let holdsSlot = admitted;
  let settled = false;
  let timer: NodeJS.Timeout | undefined;
  const chunks: Buffer[] = [];
  let received = 0;

  const releaseBuffers = (): void => {
    chunks.length = 0;
  };

  const clearTimer = (): void => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
  };

  const respond = (
    status: number,
    headers: Readonly<Record<string, string>>,
    body: string,
  ): void => {
    if (settled) {
      return;
    }
    settled = true;
    clearTimer();
    writeResponse(response, status, headers, body);
  };

  // Respond early and close for any bound violation. `Connection: close`
  // prevents a half-read body from being reused on the same socket.
  const rejectAndClose = (status: number, code: string, message: string): void => {
    respond(
      status,
      { "content-type": JSON_CONTENT_TYPE, "cache-control": "no-store", connection: "close" },
      errorBody(code, message),
    );
    response.once("finish", () => {
      if (!request.destroyed) {
        request.destroy();
      }
    });
  };

  try {
    if (!holdsSlot) {
      if (!admission.tryAcquire()) {
        rejectOverloaded(request, response);
        return;
      }
      holdsSlot = true;
    }

    if (declaredBodyExceeds(request, maxRequestBytes)) {
      request.resume();
      rejectAndClose(413, "payload_too_large", PAYLOAD_TOO_LARGE_MESSAGE);
      return;
    }

    timer = setTimeout(() => {
      // A timed-out body is discarded, but the slot stays held until any
      // already-admitted handler settles. The 408 means a mutation may still
      // commit, so the outcome is explicitly ambiguous.
      releaseBuffers();
      rejectAndClose(408, "request_timeout", REQUEST_TIMEOUT_MESSAGE);
    }, requestTimeoutMs);
    timer.unref();

    request.on("data", (chunk: Buffer) => {
      if (settled) {
        return;
      }
      received += chunk.byteLength;
      if (received > maxRequestBytes) {
        releaseBuffers();
        request.resume();
        rejectAndClose(413, "payload_too_large", PAYLOAD_TOO_LARGE_MESSAGE);
        return;
      }
      chunks.push(chunk);
    });

    const abort = (): void => {
      releaseBuffers();
      clearTimer();
      if (!response.writableEnded && !response.destroyed) {
        response.destroy();
      }
    };
    request.on("aborted", abort);
    request.on("error", abort);
    response.on("close", () => {
      clearTimer();
      // A response that closes while its request body is still incomplete can
      // otherwise keep the slot alive until the peer sends more bytes.
      if (!request.complete && !request.destroyed) {
        releaseBuffers();
        request.destroy();
      }
    });

    await new Promise<void>((resolve) => {
      request.once("end", resolve);
      request.once("aborted", resolve);
      request.once("error", resolve);
      request.once("close", () => {
        if (!request.complete) {
          resolve();
        }
      });
    });

    if (settled) {
      releaseBuffers();
      return;
    }
    if (!request.complete) {
      clearTimer();
      releaseBuffers();
      return;
    }

    let body: string;
    try {
      body = UTF8_DECODER.decode(Buffer.concat(chunks));
    } catch {
      rejectAndClose(400, "invalid_request", "the request body is not valid UTF-8");
      return;
    }
    releaseBuffers();

    let result: ServiceResponse;
    try {
      result = await handler({
        method: request.method ?? "GET",
        path: request.url ?? "/",
        headers: requestHeaders(request),
        ...(body.length === 0 ? {} : { body }),
      });
    } catch {
      // The handler maps its own errors; this is the last-resort transport guard.
      respond(
        500,
        { "content-type": JSON_CONTENT_TYPE, "cache-control": "no-store" },
        errorBody("internal_error", INTERNAL_ERROR_MESSAGE),
      );
      return;
    }
    respond(result.status, result.headers, result.body);
  } finally {
    clearTimer();
    releaseBuffers();
    if (holdsSlot) {
      admission.release();
    }
  }
}

/**
 * Stop listening and tear down every tracked socket within a bounded grace
 * period. `server.closeAllConnections()` does not necessarily cover sockets
 * still in the TLS handshake, so the raw socket set is destroyed as well.
 */
async function closeListener(
  server: Server,
  graceMs: number,
  sockets: ReadonlySet<Socket>,
): Promise<void> {
  const closed = server.listening
    ? new Promise<void>((resolve, reject) => {
        server.close((error) => {
          if (error && (error as NodeJS.ErrnoException).code !== "ERR_SERVER_NOT_RUNNING") {
            reject(error);
          } else {
            resolve();
          }
        });
      })
    : Promise.resolve();

  server.closeIdleConnections();

  let forceTimer: NodeJS.Timeout | undefined;
  const forceClose = (): void => {
    server.closeAllConnections();
    for (const socket of sockets) {
      socket.destroy();
    }
  };

  if (graceMs === 0) {
    forceClose();
  } else {
    forceTimer = setTimeout(() => {
      forceTimer = undefined;
      forceClose();
    }, graceMs);
    forceTimer.unref();
  }

  try {
    await closed;
  } finally {
    if (forceTimer !== undefined) {
      clearTimeout(forceTimer);
    }
    forceClose();
  }
}
