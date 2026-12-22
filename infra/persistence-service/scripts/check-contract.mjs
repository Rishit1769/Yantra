#!/usr/bin/env node
// Contract drift check for the published OpenAPI v1 artifact.
//
// Three independent layers:
//   1. Structure: the artifact parses, every $ref resolves, paths/methods match
//      the routes documented at the top of src/http.ts, path parameters are
//      declared, and every operation (except health) carries bearer security,
//      the API-version header and an x-yantra-scope that exists in the handler.
//   2. Scope coverage: every operation is driven through the real handler with
//      a fixture identity whose only scope is the one the artifact declares,
//      and with a different scope to prove denial.
//   3. Fixture conformance: representative request/response fixtures for every
//      implemented status (including foreign/absent, conflict, invalid, replay,
//      oversized, unavailable and unknown-route cases) are validated against
//      the artifact's JSON Schemas. A small local validator supports exactly the
//      keywords this artifact uses; no new dependency is added.
//
// Run after `npm run build` (the script imports dist/). Exit 0 only when all
// layers pass. Fixtures never touch a database, network socket or credential.

import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import {
  BearerTokenAuthenticator,
  ConflictError,
  ForbiddenError,
  NotFoundError,
  PersistenceUnavailableError,
  createServiceHandler,
  executionOutcomeDigest,
  runTransitionDigest,
} from "../dist/src/index.js";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const artifactPath = join(root, "contracts", "openapi.v1.json");
const httpSourcePath = join(root, "src", "http.ts");

const failures = [];
const fail = (message) => failures.push(message);

// ---------------------------------------------------------------------------
// Fixtures: fixed identifiers only. No real owner, tenant, token or address.
// ---------------------------------------------------------------------------

const OWNER = "11111111-1111-4111-8111-111111111111";
const TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const SESSION = "33333333-3333-4333-8333-333333333333";
const ABSENT_SESSION = "44444444-4444-4444-8444-444444444444";
const RUN = "55555555-5555-4555-8555-555555555555";
const ABSENT_RUN = "88888888-8888-4888-8888-888888888888";
const MESSAGE = "66666666-6666-4666-8666-666666666666";
const EVENT = "77777777-7777-4777-8777-777777777777";
const TRANSITION_EVENT = "99999999-9999-4999-8999-999999999991";
const CHECKPOINT = "99999999-9999-4999-8999-999999999992";
const ABSENT_CHECKPOINT = "88888888-8888-4888-8888-888888888889";
const TASK = "aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1";
const LEASE = "bbbbbbb1-bbbb-4bbb-8bbb-bbbbbbbbbbb1";
const EXECUTION = "aaaaaaa2-aaaa-4aaa-8aaa-aaaaaaaaaaa2";
const INVOCATION = "bbbbbbb2-bbbb-4bbb-8bbb-bbbbbbbbbbb2";
const ABSENT_EXECUTION = "ccccccc2-cccc-4ccc-8ccc-ccccccccccc2";
const EFFECT = "aaaaaaa3-aaaa-4aaa-8aaa-aaaaaaaaaaa3";
const APPROVAL = "ccccccc3-cccc-4ccc-8ccc-ccccccccccc3";
const CLAIM = "ddddddd4-dddd-4ddd-8ddd-ddddddddddd4";
const EFFECT_EVENT = "99999999-9999-4999-8999-999999999994";
const MEMORY_RECORD = "aaaaaaa5-aaaa-4aaa-8aaa-aaaaaaaaaaa5";
const OWNER_B = "22222222-2222-4222-8222-222222222222";
const TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const MEMORY_EXPIRES = "2027-01-01T00:00:00.000Z";
const ISO = "2026-12-02T00:00:00.000Z";
const CLAIM_EXPIRES = "2026-12-02T00:00:10.000Z";
const DIGEST = "a".repeat(64);
const CLAIM_DIGEST = "b".repeat(64);

const ALL_SCOPES = [
  "sessions:read",
  "sessions:write",
  "events:read",
  "events:write",
  "leases:write",
  "executions:write",
  "effects:write",
  "memory:read",
];
const TOKENS = {
  all: "fixture-token",
  // A token whose single scope is encoded so the check can drive each
  // operation with exactly the scope the artifact declares (and one that
  // differs) without inventing credentials.
  scope: (scope) => `scope:${scope}`,
  otherScope: (scope) => `other:${scope}`,
};

function identityFor(scopes) {
  return { subjectId: "fixture-workload", ownerId: OWNER, tenantId: TENANT, scopes };
}

const verifier = {
  async verify(token) {
    if (token === TOKENS.all) return identityFor(ALL_SCOPES);
    if (token.startsWith("scope:")) return identityFor([token.slice("scope:".length)]);
    if (token.startsWith("other:")) {
      const scope = token.slice("other:".length);
      return identityFor(ALL_SCOPES.filter((candidate) => candidate !== scope));
    }
    return null;
  },
};

const sessionBody = {
  sessionId: SESSION,
  retentionPolicy: "fixture-retention",
};

const messageBody = {
  messageId: MESSAGE,
  role: "user",
  contentRef: "fixture.message",
  sensitivity: "private",
  provenance: "user",
  runId: RUN,
};

const runBody = {
  runId: RUN,
  sessionId: SESSION,
  definitionVersion: "fixture.definition.v1",
  deadline: "2026-12-02T01:00:00.000Z",
  budget: { steps: 8 },
  event: {
    eventId: EVENT,
    occurredAt: ISO,
  },
};

const transitionBody = {
  schemaVersion: "1",
  currentState: "created",
  nextState: "ready",
  expectedVersion: 0,
  expectedEventSequence: 2,
  event: {
    eventId: TRANSITION_EVENT,
    sequence: 2,
    type: "run.started",
    occurredAt: ISO,
  },
  checkpoint: {
    checkpointId: CHECKPOINT,
    stateVersion: 1,
    eventCursor: 2,
    digest: DIGEST,
    stateRef: `artifact:sha256:${"b".repeat(64)}`,
  },
  idempotencyKey: "fixture:transition:1",
};

const eventBody = {
  eventId: "99999999-9999-4999-8999-999999999993",
  sequence: 3,
  type: "run.progress",
  occurredAt: ISO,
};

const leaseBody = {
  schemaVersion: "yantra.worker-lease.v1",
  action: "claim",
  taskId: TASK,
  durationSeconds: 300,
};

const leaseRenewBody = {
  action: "renew",
  taskId: TASK,
  durationSeconds: 300,
  fencingVersion: 1,
};

const outcomeBody = {
  schemaVersion: "yantra.execution-outcome.v1",
  outcome: "failed",
  expectedVersion: 0,
  idempotencyKey: "fixture:outcome:1",
};

const outcomeSuccessBody = {
  outcome: "succeeded",
  expectedVersion: 0,
  evidenceRef: `artifact:sha256:${"c".repeat(64)}`,
  idempotencyKey: "fixture:outcome:success",
};

const effectAttemptBody = {
  effectId: EFFECT,
  runId: RUN,
  taskId: TASK,
  executionId: EXECUTION,
  approvalId: APPROVAL,
  proposalDigest: DIGEST,
  target: "artifact:provider/account",
  operation: "send",
  policyVersion: "policy.fixture.v1",
  idempotencyRef: "fixture:effect:attempt:1",
  expectedVersion: 0,
  leaseId: LEASE,
  fencingVersion: 1,
  claim: {
    claimId: CLAIM,
    dispatchClaimHash: CLAIM_DIGEST,
    issuedAt: ISO,
    expiresAt: CLAIM_EXPIRES,
  },
  eventId: EFFECT_EVENT,
};

const WORKER = "ccccccc1-cccc-4ccc-8ccc-ccccccccccc1";
const COORD_NOW = 50;
const coordinationDefinition = {
  ownerId: OWNER,
  runId: RUN,
  taskId: TASK,
  definitionDigest: "fixture.definition.v1",
  allowedTools: [],
  resourceReservation: {
    execution: 0,
    memoryBytes: 0,
    cpuMillicores: 500,
    diskBytes: 0,
    providerRequests: 0,
    workerSlots: 1,
  },
  deadline: 1000,
  policyEpoch: 1,
  artifactRefs: [],
  requiredCapabilities: [],
};
const registerCoordinationBody = { definition: coordinationDefinition, now: COORD_NOW };
const claimCoordinationBody = {
  workerId: WORKER,
  leaseId: LEASE,
  now: COORD_NOW,
  leaseTtl: 10,
};
const renewCoordinationBody = { leaseId: LEASE, fence: 1, now: COORD_NOW, leaseTtl: 10 };
const authorizeCoordinationBody = {
  leaseId: LEASE,
  fence: 1,
  effectId: EFFECT,
  now: COORD_NOW,
};
const effectOutcomeCoordinationBody = {
  leaseId: LEASE,
  fence: 1,
  effectId: EFFECT,
  outcome: "succeeded",
  now: COORD_NOW,
};
const settleCoordinationBody = {
  leaseId: LEASE,
  fence: 1,
  resultDigest: "fixture-result-digest",
  now: COORD_NOW,
};
const cancelCoordinationBody = { now: COORD_NOW };
const expireCoordinationBody = { now: COORD_NOW };
const reconcileCoordinationBody = {
  effectId: EFFECT,
  resolution: "not_executed",
  now: COORD_NOW,
};

const memorySearchBody = {
  schemaVersion: "yantra.memory-search.v1",
  query: "fixture query",
  allowedKinds: ["fact"],
  scopeRefs: [`session:${SESSION}`],
  maxResults: 10,
  tokenBudget: 1024,
  timeFilter: { after: "2026-01-01T00:00:00.000Z", before: "2026-12-31T00:00:00.000Z" },
  searchStrategy: "keyword",
};

// ---------------------------------------------------------------------------
// Minimal JSON Schema validator (keywords used by this artifact only).
// ---------------------------------------------------------------------------

function resolveRef(document, ref) {
  if (!ref.startsWith("#/")) {
    throw new Error(`unsupported $ref ${ref}`);
  }
  let node = document;
  for (const segment of ref.slice(2).split("/")) {
    node = node?.[segment.replace(/~1/g, "/").replace(/~0/g, "~")];
    if (node === undefined) throw new Error(`unresolvable $ref ${ref}`);
  }
  return node;
}

function typeMatches(value, type) {
  switch (type) {
    case "object":
      return typeof value === "object" && value !== null && !Array.isArray(value);
    case "array":
      return Array.isArray(value);
    case "string":
      return typeof value === "string";
    case "integer":
      return typeof value === "number" && Number.isInteger(value);
    case "number":
      return typeof value === "number";
    case "boolean":
      return typeof value === "boolean";
    case "null":
      return value === null;
    default:
      throw new Error(`unsupported type ${type}`);
  }
}

function validate(value, schema, document, path, errors) {
  if (schema === true || schema === undefined) return;
  if (schema === false) {
    errors.push(`${path}: no value is allowed`);
    return;
  }
  if (schema.$ref !== undefined) {
    validate(value, resolveRef(document, schema.$ref), document, path, errors);
    return;
  }
  if (schema.oneOf !== undefined) {
    const matches = schema.oneOf.filter((branch) => {
      const branchErrors = [];
      validate(value, branch, document, path, branchErrors);
      return branchErrors.length === 0;
    });
    if (matches.length !== 1) {
      errors.push(`${path}: expected exactly one oneOf branch, matched ${matches.length}`);
      return;
    }
  }
  if (schema.anyOf !== undefined) {
    const matches = schema.anyOf.filter((branch) => {
      const branchErrors = [];
      validate(value, branch, document, path, branchErrors);
      return branchErrors.length === 0;
    });
    if (matches.length === 0) errors.push(`${path}: no anyOf branch matched`);
  }
  if (schema.not !== undefined) {
    const notErrors = [];
    validate(value, schema.not, document, path, notErrors);
    if (notErrors.length === 0) errors.push(`${path}: matched a forbidden schema`);
  }

  if (schema.type !== undefined) {
    const types = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (!types.some((type) => typeMatches(value, type))) {
      errors.push(`${path}: expected type ${types.join("|")}, got ${Array.isArray(value) ? "array" : value === null ? "null" : typeof value}`);
      return;
    }
  }
  if (schema.const !== undefined && value !== schema.const) {
    errors.push(`${path}: expected constant ${JSON.stringify(schema.const)}`);
  }
  if (schema.enum !== undefined && !schema.enum.includes(value)) {
    errors.push(`${path}: value ${JSON.stringify(value)} is not in the enum`);
  }
  if (typeof value === "string") {
    if (schema.minLength !== undefined && value.length < schema.minLength) {
      errors.push(`${path}: shorter than ${schema.minLength}`);
    }
    if (schema.maxLength !== undefined && value.length > schema.maxLength) {
      errors.push(`${path}: longer than ${schema.maxLength}`);
    }
    if (schema.pattern !== undefined && !new RegExp(schema.pattern, "u").test(value)) {
      errors.push(`${path}: does not match ${schema.pattern}`);
    }
    if (schema.format === "uuid" && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value)) {
      errors.push(`${path}: not a UUID`);
    }
    if (schema.format === "date-time" && Number.isNaN(new Date(value).getTime())) {
      errors.push(`${path}: not an ISO date-time`);
    }
  }
  if (typeof value === "number") {
    if (schema.minimum !== undefined && value < schema.minimum) {
      errors.push(`${path}: below minimum ${schema.minimum}`);
    }
    if (schema.maximum !== undefined && value > schema.maximum) {
      errors.push(`${path}: above maximum ${schema.maximum}`);
    }
  }
  if (Array.isArray(value)) {
    if (schema.maxItems !== undefined && value.length > schema.maxItems) {
      errors.push(`${path}: more than ${schema.maxItems} items`);
    }
    if (schema.items !== undefined) {
      value.forEach((entry, index) => validate(entry, schema.items, document, `${path}[${index}]`, errors));
    }
  }
  if (typeof value === "object" && value !== null && !Array.isArray(value)) {
    for (const key of schema.required ?? []) {
      if (!(key in value)) errors.push(`${path}: missing required field ${key}`);
    }
    for (const [key, entry] of Object.entries(value)) {
      const property = schema.properties?.[key];
      if (property !== undefined) {
        validate(entry, property, document, `${path}.${key}`, errors);
      } else if (schema.additionalProperties === false) {
        errors.push(`${path}: unexpected field ${key}`);
      } else if (typeof schema.additionalProperties === "object") {
        validate(entry, schema.additionalProperties, document, `${path}.${key}`, errors);
      }
    }
  }
}

function expectValid(label, value, schema, document) {
  const errors = [];
  validate(value, schema, document, label, errors);
  for (const error of errors) fail(error);
  return errors.length === 0;
}

let schemaNegativeCount = 0;

function expectInvalid(label, value, schema, document) {
  schemaNegativeCount += 1;
  const errors = [];
  validate(value, schema, document, label, errors);
  if (errors.length === 0) fail(`${label}: artifact schema accepted an invalid fixture`);
}

// ---------------------------------------------------------------------------
// Load artifact and handler sources.
// ---------------------------------------------------------------------------

let document;
try {
  document = JSON.parse(readFileSync(artifactPath, "utf8"));
} catch (error) {
  console.error(`Cannot read ${artifactPath}: ${error.message}`);
  process.exit(1);
}
const httpSource = readFileSync(httpSourcePath, "utf8");
const schemas = document.components.schemas;

if (document.openapi !== "3.1.0") fail(`unexpected openapi version ${document.openapi}`);
if (document.info?.version !== "1.0.0") fail("info.version must be 1.0.0");
if (document.components?.securitySchemes?.bearerAuth?.type !== "http") {
  fail("bearerAuth must be an http security scheme");
}
if (document.components?.securitySchemes?.bearerAuth?.scheme !== "bearer") {
  fail("bearerAuth must use the bearer scheme");
}

// Every $ref must resolve.
const walk = (node, path) => {
  if (Array.isArray(node)) {
    node.forEach((entry, index) => walk(entry, `${path}[${index}]`));
  } else if (typeof node === "object" && node !== null) {
    if (typeof node.$ref === "string") {
      try {
        resolveRef(document, node.$ref);
      } catch (error) {
        fail(`${path}: ${error.message}`);
      }
    }
    for (const [key, entry] of Object.entries(node)) walk(entry, `${path}.${key}`);
  }
};
walk(document, "$");

// ---------------------------------------------------------------------------
// Layer 1: structure and drift against src/http.ts.
// ---------------------------------------------------------------------------

const METHODS = ["get", "post", "put", "patch", "delete"];
const operations = [];
for (const [path, item] of Object.entries(document.paths)) {
  for (const method of METHODS) {
    if (item[method] !== undefined) operations.push({ path, method, op: item[method], pathItem: item });
  }
}

const artifactRoutes = new Set(
  operations.map(({ method, path }) => `${method.toUpperCase()} ${path.replace(/\{[^}]+\}/g, "{}")}`),
);

const documentedRoutes = new Set(
  [...httpSource.matchAll(/^\s*\*\s+(GET|POST|PUT|PATCH|DELETE)\s+(\/v1\/\S+)/gm)].map(
    ([, method, path]) => `${method} ${path.replace(/\{[^}]+\}/g, "{}")}`,
  ),
);
if (documentedRoutes.size === 0) fail("src/http.ts no longer lists its routes in the header comment");
for (const route of documentedRoutes) {
  if (!artifactRoutes.has(route)) fail(`route ${route} is implemented but missing from the artifact`);
}
for (const route of artifactRoutes) {
  if (!documentedRoutes.has(route)) fail(`artifact route ${route} is not documented in src/http.ts`);
}

// Resource and leaf segment literals in the router must match artifact paths.
const segmentLiterals = (index) =>
  new Set([...httpSource.matchAll(new RegExp(`segments\\[${index}\\] === "([a-z]+)"`, "g"))].map(([, value]) => value));
const artifactResources = new Set(
  [...artifactRoutes].map((route) => route.split(" ")[1].split("/").filter(Boolean)[1]),
);
const artifactLeaves = new Set(
  [...artifactRoutes]
    .map((route) => route.split(" ")[1].split("/").filter(Boolean))
    .filter((segments) => segments.length >= 4)
    .map((segments) => segments[3]),
);
const setEqual = (left, right) =>
  left.size === right.size && [...left].every((entry) => right.has(entry));
if (!setEqual(segmentLiterals(1), artifactResources)) {
  fail(`router resources ${[...segmentLiterals(1)].sort().join(",")} do not match artifact resources ${[...artifactResources].sort().join(",")}`);
}
if (!setEqual(segmentLiterals(3), artifactLeaves)) {
  fail(`router leaves ${[...segmentLiterals(3)].sort().join(",")} do not match artifact leaves ${[...artifactLeaves].sort().join(",")}`);
}

const handlerScopes = new Set(
  [...httpSource.matchAll(/authorize\(context\.identity,\s*"([a-z:_]+)"\)/g)].map(([, scope]) => scope),
);
const artifactScopes = new Set(
  operations.map(({ op }) => op["x-yantra-scope"]).filter((scope) => scope !== undefined),
);
if (!setEqual(handlerScopes, artifactScopes)) {
  fail(`handler scopes ${[...handlerScopes].sort().join(",")} do not match artifact scopes ${[...artifactScopes].sort().join(",")}`);
}

for (const { path, method, op } of operations) {
  const label = `${method.toUpperCase()} ${path}`;
  if (op.operationId === undefined) fail(`${label}: missing operationId`);
  if (op.summary === undefined) fail(`${label}: missing summary`);

  const parameters = [...(op.parameters ?? [])];
  const hasVersionHeader = parameters.some(
    (parameter) => parameter.$ref === "#/components/parameters/XVersionHeader",
  );
  if (!hasVersionHeader) fail(`${label}: missing the X-Yantra-Api-Version header parameter`);

  const pathParameters = [...path.matchAll(/\{([A-Za-z]+)\}/g)].map(([, name]) => name);
  for (const name of pathParameters) {
    const declared = parameters.some((parameter) => {
      if (parameter.$ref !== undefined) {
        const target = resolveRef(document, parameter.$ref);
        return target.in === "path" && target.name === name;
      }
      return parameter.in === "path" && parameter.name === name;
    });
    if (!declared) fail(`${label}: path parameter ${name} is not declared`);
  }

  const effectiveSecurity = op.security !== undefined ? op.security : (document.security ?? []);
  if (path === "/v1/health") {
    if (effectiveSecurity.length !== 0) fail(`${label}: health must be unauthenticated`);
    if (op["x-yantra-scope"] !== undefined) fail(`${label}: health must not declare a scope`);
  } else {
    if (!effectiveSecurity.some((entry) => entry.bearerAuth !== undefined)) {
      fail(`${label}: missing bearerAuth security`);
    }
    if (typeof op["x-yantra-scope"] !== "string") {
      fail(`${label}: missing x-yantra-scope`);
    }
  }

  const successStatuses = Object.keys(op.responses ?? {}).filter((status) => status.startsWith("2"));
  if (successStatuses.length !== 1) fail(`${label}: expected exactly one success response`);
  const success = op.responses?.[successStatuses[0]];
  if (success?.content?.["application/json"]?.schema === undefined) {
    fail(`${label}: success response has no application/json schema`);
  }
  const resolveResponse = (response) =>
    response?.$ref === undefined ? response : resolveRef(document, response.$ref);
  for (const [status, response] of Object.entries(op.responses ?? {})) {
    const resolved = resolveResponse(response);
    const mediaTypes = Object.keys(resolved?.content ?? {});
    for (const mediaType of mediaTypes) {
      if (mediaType !== "application/json") fail(`${label}: unexpected media type ${mediaType} for ${status}`);
    }
    if (status.startsWith("2")) continue;
    if (status === "405" && resolved?.headers?.Allow === undefined) {
      fail(`${label}: 405 must document the Allow header`);
    }
    if (status === "401" && resolved?.headers?.["WWW-Authenticate"] === undefined) {
      fail(`${label}: 401 must document the WWW-Authenticate header`);
    }
  }
  if (op.requestBody !== undefined) {
    const schema = op.requestBody?.content?.["application/json"]?.schema;
    if (schema === undefined) fail(`${label}: requestBody has no application/json schema`);
    if (op.requestBody?.required !== true) fail(`${label}: request body must be required`);
  } else if (method !== "get") {
    fail(`${label}: non-GET operation has no request body`);
  }
  if ((op.requestBody !== undefined) && !op.responses["413"] && !op.responses["400"]) {
    fail(`${label}: bodied operation must document 413 or 400`);
  }
}

// The version header must still be enforced by the handler.
if (!httpSource.includes("x-yantra-api-version")) {
  fail("src/http.ts no longer reads x-yantra-api-version");
}

// ---------------------------------------------------------------------------
// Fixture store: returns artifact-shaped records or a scripted failure.
// ---------------------------------------------------------------------------

class FixtureStore {
  constructor() {
    this.scenario = "ok";
    this.receipts = new Map();
    // Simulates the host-owned trusted recorder: only a marked, exact
    // (scope, execution, reference) triple authorizes a succeeded settlement.
    this.confirmedEvidence = new Map();
  }

  markConfirmedEvidence(executionId, evidenceRef, ownerId = OWNER, tenantId = TENANT) {
    this.confirmedEvidence.set(`${ownerId}|${tenantId}|${executionId}`, evidenceRef);
  }

  #gate() {
    if (this.scenario === "notFound") throw new NotFoundError();
    if (this.scenario === "conflict") throw new ConflictError("fixture conflict");
    if (this.scenario === "unavailable") throw new PersistenceUnavailableError();
    if (this.scenario === "internal") throw new Error("fixture internal failure");
  }

  #session(id, retentionPolicy) {
    return {
      sessionId: id,
      ownerId: OWNER,
      tenantId: TENANT,
      version: 0,
      retentionPolicy,
      createdAt: ISO,
      updatedAt: ISO,
    };
  }

  #run() {
    return {
      runId: RUN,
      sessionId: SESSION,
      ownerId: OWNER,
      tenantId: TENANT,
      definitionVersion: "fixture.definition.v1",
      state: "created",
      stateVersion: 0,
      deadline: "2026-12-02T01:00:00.000Z",
      budget: { steps: 8 },
      eventCursor: 1,
      createdAt: ISO,
      updatedAt: ISO,
    };
  }

  #event(eventId, sequence, type) {
    return {
      eventId,
      runId: RUN,
      sessionId: SESSION,
      sequence,
      type,
      schemaVersion: "1",
      occurredAt: ISO,
      actor: null,
      payloadRef: null,
    };
  }

  #checkpoint(checkpointId = CHECKPOINT) {
    return {
      checkpointId,
      runId: RUN,
      stateVersion: 1,
      eventCursor: 2,
      digest: DIGEST,
      stateRef: `artifact:sha256:${"b".repeat(64)}`,
      createdAt: ISO,
    };
  }

  async createSession(identity, input) {
    this.#gate();
    return this.#session(input.sessionId, input.retentionPolicy);
  }

  async getSession(identity, sessionId) {
    this.#gate();
    if (sessionId === ABSENT_SESSION) throw new NotFoundError();
    return this.#session(sessionId, "fixture-retention");
  }

  async createRun(identity, input) {
    this.#gate();
    return { ...this.#run(), runId: input.runId, sessionId: input.sessionId };
  }

  async getRun(identity, runId) {
    this.#gate();
    if (runId === ABSENT_RUN) throw new NotFoundError();
    return this.#run();
  }

  async transitionRun(identity, runId, input) {
    this.#gate();
    const digest = runTransitionDigest(identity, runId, SESSION, input);
    const key = `${identity.ownerId}|${identity.tenantId}|${input.idempotencyKey}`;
    const stored = this.receipts.get(key);
    if (stored !== undefined) {
      if (stored.digest !== digest) throw new ConflictError("fixture key reuse");
      return { ...stored.result, replayed: true };
    }
    const result = {
      runId,
      sessionId: SESSION,
      state: input.nextState,
      version: input.expectedVersion + 1,
      eventSequence: input.expectedEventSequence,
      checkpointId: input.checkpoint === undefined ? null : input.checkpoint.checkpointId,
      idempotencyKey: input.idempotencyKey,
      requestDigest: digest,
      replayed: false,
      committedAt: ISO,
    };
    this.receipts.set(key, { digest, result });
    return result;
  }

  async appendMessage(identity, sessionId, input) {
    this.#gate();
    return {
      messageId: input.messageId,
      sessionId,
      runId: input.runId ?? null,
      ordinal: 1,
      role: input.role,
      contentRef: input.contentRef,
      provenance: input.provenance ?? null,
      sensitivity: input.sensitivity,
      createdAt: ISO,
    };
  }

  async listMessages() {
    this.#gate();
    return [
      {
        messageId: MESSAGE,
        sessionId: SESSION,
        runId: RUN,
        ordinal: 1,
        role: "user",
        contentRef: "fixture.message",
        provenance: "user",
        sensitivity: "private",
        createdAt: ISO,
      },
    ];
  }

  async appendEvent(identity, runId, input) {
    this.#gate();
    return this.#event(input.eventId, input.sequence, input.type);
  }

  async listEvents() {
    this.#gate();
    return [
      this.#event(EVENT, 1, "run.created"),
      this.#event(TRANSITION_EVENT, 2, "run.started"),
    ];
  }

  async getCheckpoint(identity, runId, checkpointId) {
    this.#gate();
    if (runId !== RUN || checkpointId === ABSENT_CHECKPOINT) throw new NotFoundError();
    return this.#checkpoint(checkpointId);
  }

  async acquireWorkerLease(identity, input) {
    this.#gate();
    return {
      leaseId: LEASE,
      taskId: input.taskId,
      workerId: identity.subjectId,
      fencingVersion: input.fencingVersion ?? 1,
      expiresAt: "2026-12-02T00:05:00.000Z",
      action: input.action === "renew" ? "renewed" : "claimed",
    };
  }

  async recordExecutionOutcome(identity, executionId, input) {
    this.#gate();
    if (executionId === ABSENT_EXECUTION) throw new NotFoundError();
    if (input.outcome === "succeeded") {
      const confirmed = this.confirmedEvidence.get(
        `${identity.ownerId}|${identity.tenantId}|${executionId}`,
      );
      if (confirmed !== input.evidenceRef) {
        throw new ConflictError("fixture has no matching confirmed evidence");
      }
    }
    if (input.expectedVersion !== 0) throw new ConflictError("fixture stale version");
    const digest = executionOutcomeDigest(identity, executionId, INVOCATION, input);
    const key = `${identity.ownerId}|${identity.tenantId}|${input.idempotencyKey}`;
    const stored = this.receipts.get(key);
    if (stored !== undefined) {
      if (stored.digest !== digest) throw new ConflictError("fixture key reuse");
      return { ...stored.result, replayed: true };
    }
    const result = {
      executionId,
      invocationId: INVOCATION,
      status: input.outcome,
      version: 1,
      evidenceRef: input.evidenceRef ?? null,
      idempotencyKey: input.idempotencyKey,
      requestDigest: digest,
      replayed: false,
      committedAt: ISO,
    };
    this.receipts.set(key, { digest, result });
    return result;
  }

  // Simulates the verified transaction-A seam: only a committed admission is
  // returned, a denied claim refuses, and no dispatch or receipt is recorded.
  async authorizeEffectAttempt(identity, input) {
    this.#gate();
    if (this.scenario === "effectDenied") {
      throw new ForbiddenError("effect_denied", "fixture claim is stale");
    }
    if (input.effectId !== EFFECT || input.expectedVersion !== 0) {
      throw new ConflictError("fixture effect version conflict");
    }
    return {
      effectId: EFFECT,
      effectState: "AUTHORIZED",
      attemptNumber: 1,
      invocationId: INVOCATION,
      executionId: EXECUTION,
      approvalId: APPROVAL,
      approvalConsumedAt: ISO,
      dispatchClaimHash: input.claim.dispatchClaimHash,
      claimId: input.claim.claimId,
      claimIssuedAt: ISO,
      claimExpiresAt: CLAIM_EXPIRES,
      policyVersion: input.policyVersion,
      proposalDigest: input.proposalDigest,
      target: input.target,
      operation: input.operation,
      accountRef: input.accountRef ?? null,
      idempotencyRef: input.idempotencyRef,
      leaseId: LEASE,
      fencingVersion: input.fencingVersion,
      workerId: identity.subjectId,
      eventId: input.eventId,
      eventSequence: 2,
      committedVersion: 1,
      committedAt: ISO,
    };
  }

  // Simulates the host-owned protected retrieval port. The default returns one
  // verified in-scope candidate; the memory* scenarios return a candidate the
  // handler must reject without leaking the query or content.
  #memoryHit(overrides = {}) {
    return {
      recordId: MEMORY_RECORD,
      ownerId: OWNER,
      tenantId: TENANT,
      score: 0.75,
      scoreType: "keyword",
      sourceRefs: [`session:${SESSION}`],
      snippet: "fixture snippet",
      confidence: 0.8,
      retentionActive: true,
      expiresAt: MEMORY_EXPIRES,
      ...overrides,
    };
  }

  async searchMemory(identity, input) {
    this.#gate();
    if (this.scenario === "memoryForeign") {
      return { purpose: "fixture.retrieval", hits: [this.#memoryHit({ ownerId: OWNER_B, tenantId: TENANT_B })] };
    }
    if (this.scenario === "memoryExpired") {
      return { purpose: "fixture.retrieval", hits: [this.#memoryHit({ expiresAt: "2020-01-01T00:00:00.000Z" })] };
    }
    if (this.scenario === "memoryRetentionDisabled") {
      return { purpose: "fixture.retrieval", hits: [this.#memoryHit({ retentionActive: false })] };
    }
    if (this.scenario === "memoryUnverified") {
      return { purpose: "fixture.retrieval", hits: [this.#memoryHit({ score: 2 })] };
    }
    return { purpose: "fixture.retrieval", hits: [this.#memoryHit()] };
  }

  #coordinationLease(state = "active") {
    return {
      leaseId: LEASE,
      taskId: TASK,
      workerId: WORKER,
      fence: 1,
      state,
      claimedAt: COORD_NOW,
      expiresAt: COORD_NOW + 10,
    };
  }

  #coordinationEffect(state = "in_flight", resolvedAt = null) {
    return {
      effectId: EFFECT,
      taskId: TASK,
      leaseId: LEASE,
      fence: 1,
      state,
      authorizedAt: COORD_NOW,
      resolvedAt,
    };
  }

  #coordinationTask(overrides = {}) {
    return {
      taskId: TASK,
      definition: coordinationDefinition,
      fence: 0,
      status: "pending",
      lease: null,
      resultDigest: null,
      createdAt: COORD_NOW,
      updatedAt: COORD_NOW,
      ...overrides,
    };
  }

  async registerTask(identity, input) {
    this.#gate();
    return this.#coordinationTask({
      definition: { ...coordinationDefinition, ...input.definition },
      createdAt: input.now,
      updatedAt: input.now,
    });
  }

  async getTask() {
    this.#gate();
    return this.#coordinationTask();
  }

  async listEffects() {
    this.#gate();
    return [];
  }

  async claim(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease();
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "leased", lease }),
      lease: { ...lease, workerId: input.workerId, claimedAt: input.now },
    };
  }

  async renew(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease();
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "leased", lease }),
      lease,
    };
  }

  async authorizeEffect(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease();
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "leased", lease }),
      effect: { ...this.#coordinationEffect(), effectId: input.effectId },
    };
  }

  async recordEffectOutcome(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease();
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "leased", lease }),
      effect: this.#coordinationEffect(input.outcome, input.now),
    };
  }

  async settle(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease("released");
    return {
      code: "ok",
      task: this.#coordinationTask({
        fence: 1,
        status: "completed",
        lease,
        resultDigest: input.resultDigest,
      }),
      unknownEffects: [],
    };
  }

  async cancel(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease("cancelled");
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "cancelled", lease }),
      cancelledLease: lease,
    };
  }

  async expire(identity, input) {
    this.#gate();
    return { expiredLeases: [], unknownEffects: [], tasks: [] };
  }

  async reconcileEffect(identity, taskId, input) {
    this.#gate();
    const lease = this.#coordinationLease();
    return {
      code: "ok",
      task: this.#coordinationTask({ fence: 1, status: "pending", lease }),
      effect: this.#coordinationEffect(input.resolution, input.now),
    };
  }
}

const fixtureStore = new FixtureStore();
const handler = createServiceHandler({
  authenticator: new BearerTokenAuthenticator(verifier),
  store: fixtureStore,
});

// Scheme prefix is split so this fixture helper reads unambiguously.
const authorizationFor = (token) => "Bea" + "rer " + token;

const invoke = (method, path, { token, headers = {}, body, service = handler } = {}) =>
  service({
    method,
    path,
    headers: {
      ...(token === undefined ? {} : { authorization: authorizationFor(token) }),
      ...headers,
    },
    ...(body === undefined ? {} : { body: typeof body === "string" ? body : JSON.stringify(body) }),
  });

// ---------------------------------------------------------------------------
// Layer 2 + 3: drive every operation and validate fixtures against the artifact.
// ---------------------------------------------------------------------------

const fixtureFor = (operationId) => {
  switch (operationId) {
    case "getHealth":
      return { method: "GET", path: "/v1/health" };
    case "getCapabilities":
      return { method: "GET", path: "/v1/capabilities" };
    case "createSession":
      return { method: "POST", path: "/v1/sessions", body: sessionBody };
    case "getSession":
      return { method: "GET", path: `/v1/sessions/${SESSION}` };
    case "appendMessage":
      return { method: "POST", path: `/v1/sessions/${SESSION}/messages`, body: messageBody };
    case "listMessages":
      return { method: "GET", path: `/v1/sessions/${SESSION}/messages?afterOrdinal=0&limit=50` };
    case "createRun":
      return { method: "POST", path: "/v1/runs", body: runBody };
    case "getRun":
      return { method: "GET", path: `/v1/runs/${RUN}` };
    case "transitionRun":
      return { method: "POST", path: `/v1/runs/${RUN}/transitions`, body: transitionBody };
    case "appendEvent":
      return { method: "POST", path: `/v1/runs/${RUN}/events`, body: eventBody };
    case "listEvents":
      return { method: "GET", path: `/v1/runs/${RUN}/events?afterSequence=0&limit=50` };
    case "getCheckpoint":
      return { method: "GET", path: `/v1/runs/${RUN}/checkpoints/${CHECKPOINT}` };
    case "acquireWorkerLease":
      return { method: "POST", path: "/v1/workers/leases", body: leaseBody };
    case "recordExecutionOutcome":
      return { method: "POST", path: `/v1/executions/${EXECUTION}/outcome`, body: outcomeBody };
    case "authorizeEffectAttempt":
      return { method: "POST", path: "/v1/effects/authorize-attempt", body: effectAttemptBody };
    case "searchMemory":
      return { method: "POST", path: "/v1/memory/search", body: memorySearchBody };
    case "registerCoordinationTask":
      return { method: "POST", path: "/v1/coordination/tasks", body: registerCoordinationBody };
    case "getCoordinationTask":
      return { method: "GET", path: `/v1/coordination/${TASK}` };
    case "listCoordinationEffects":
      return { method: "GET", path: `/v1/coordination/${TASK}/effects` };
    case "claimCoordinationTask":
      return { method: "POST", path: `/v1/coordination/${TASK}/claim`, body: claimCoordinationBody };
    case "renewCoordinationLease":
      return { method: "POST", path: `/v1/coordination/${TASK}/renew`, body: renewCoordinationBody };
    case "authorizeCoordinationEffect":
      return { method: "POST", path: `/v1/coordination/${TASK}/effects`, body: authorizeCoordinationBody };
    case "recordCoordinationEffectOutcome":
      return { method: "POST", path: `/v1/coordination/${TASK}/outcomes`, body: effectOutcomeCoordinationBody };
    case "settleCoordinationTask":
      return { method: "POST", path: `/v1/coordination/${TASK}/settle`, body: settleCoordinationBody };
    case "cancelCoordinationTask":
      return { method: "POST", path: `/v1/coordination/${TASK}/cancel`, body: cancelCoordinationBody };
    case "reconcileCoordinationEffect":
      return { method: "POST", path: `/v1/coordination/${TASK}/reconcile`, body: reconcileCoordinationBody };
    case "expireCoordination":
      return { method: "POST", path: "/v1/coordination/expire", body: expireCoordinationBody };
    default:
      throw new Error(`no fixture for ${operationId}`);
  }
};

for (const { path, method, op } of operations) {
  const label = `${method.toUpperCase()} ${path}`;
  const fixture = fixtureFor(op.operationId);
  const scope = op["x-yantra-scope"];
  const successStatus = Object.keys(op.responses).find((status) => status.startsWith("2"));

  // Request fixture must satisfy the published request schema.
  if (fixture.body !== undefined) {
    const schema = op.requestBody?.content?.["application/json"]?.schema;
    expectValid(`${label} request`, fixture.body, schema, document);
  }

  // The artifact's declared scope must be sufficient; any other single scope
  // must be denied for a scoped operation.
  const token = scope === undefined ? undefined : TOKENS.scope(scope);
  const response = await invoke(fixture.method, fixture.path, { token, body: fixture.body });
  if (response.status !== Number(successStatus)) {
    fail(`${label}: expected ${successStatus} with scope ${scope}, got ${response.status} ${response.body.slice(0, 160)}`);
  } else {
    expectValid(
      `${label} ${successStatus} response`,
      JSON.parse(response.body),
      op.responses[successStatus].content["application/json"].schema,
      document,
    );
    if (response.headers["content-type"] !== "application/json; charset=utf-8") {
      fail(`${label}: unexpected content-type ${response.headers["content-type"]}`);
    }
    if (response.headers["cache-control"] !== "no-store") {
      fail(`${label}: missing cache-control no-store`);
    }
  }

  if (scope !== undefined) {
    const denied = await invoke(fixture.method, fixture.path, {
      token: TOKENS.otherScope(scope),
      body: fixture.body,
    });
    if (denied.status !== 403) {
      fail(`${label}: expected 403 with all scopes except ${scope}, got ${denied.status}`);
    } else {
      const payload = JSON.parse(denied.body);
      if (payload.error?.code !== "insufficient_scope") {
        fail(`${label}: expected insufficient_scope, got ${payload.error?.code}`);
      }
    }
  }
}

// Replay: the same canonical transition fixture must replay exactly. A distinct
// idempotency key keeps this pair independent of the per-scope probes above.
{
  const replayBody = { ...transitionBody, idempotencyKey: "fixture:transition:replay" };
  const first = await invoke("POST", `/v1/runs/${RUN}/transitions`, { token: TOKENS.all, body: replayBody });
  const second = await invoke("POST", `/v1/runs/${RUN}/transitions`, { token: TOKENS.all, body: replayBody });
  const firstPayload = JSON.parse(first.body).transition;
  const secondPayload = JSON.parse(second.body).transition;
  if (firstPayload.replayed !== false || secondPayload.replayed !== true) {
    fail("transition fixture did not replay: first must be replayed=false, second replayed=true");
  }
  if (firstPayload.committedAt !== secondPayload.committedAt || firstPayload.requestDigest !== secondPayload.requestDigest) {
    fail("replay changed committedAt or requestDigest");
  }
  expectValid(
    "transition replay response",
    JSON.parse(second.body),
    document.components.schemas.TransitionEnvelope,
    document,
  );
}

// Replay: an identical execution-outcome request must return the original
// settlement; a changed key send against the same fixture store conflicts.
{
  const replayBody = { ...outcomeBody, idempotencyKey: "fixture:outcome:replay" };
  const first = await invoke("POST", `/v1/executions/${EXECUTION}/outcome`, { token: TOKENS.all, body: replayBody });
  const second = await invoke("POST", `/v1/executions/${EXECUTION}/outcome`, { token: TOKENS.all, body: replayBody });
  const firstPayload = JSON.parse(first.body).outcome;
  const secondPayload = JSON.parse(second.body).outcome;
  if (firstPayload.replayed !== false || secondPayload.replayed !== true) {
    fail("execution-outcome fixture did not replay: first must be replayed=false, second replayed=true");
  }
  if (firstPayload.committedAt !== secondPayload.committedAt || firstPayload.requestDigest !== secondPayload.requestDigest) {
    fail("execution-outcome replay changed committedAt or requestDigest");
  }
  expectValid(
    "execution-outcome replay response",
    JSON.parse(second.body),
    document.components.schemas.ExecutionOutcomeEnvelope,
    document,
  );
}

// Trusted success: a succeeded settlement is accepted only when the store
// reports matching host-recorded confirmed evidence for this scope/execution/
// reference. The response must satisfy the published schema.
{
  const trustedRef = `artifact:sha256:${"d".repeat(64)}`;
  fixtureStore.markConfirmedEvidence(EXECUTION, trustedRef);
  const response = await invoke("POST", `/v1/executions/${EXECUTION}/outcome`, {
    token: TOKENS.all,
    body: {
      ...outcomeSuccessBody,
      evidenceRef: trustedRef,
      idempotencyKey: "fixture:outcome:trusted",
    },
  });
  if (response.status !== 200) {
    fail(
      `trusted success expected 200, got ${response.status} ${response.body.slice(0, 160)}`,
    );
  } else {
    const payload = JSON.parse(response.body);
    expectValid(
      "execution trusted success response",
      payload,
      document.components.schemas.ExecutionOutcomeEnvelope,
      document,
    );
    if (payload.outcome?.status !== "succeeded") {
      fail("trusted success must report status succeeded");
    }
  }
}

// Negative fixtures. Each documents the status the artifact publishes.
const negativeCases = [
  {
    label: "missing bearer",
    expected: 401,
    response: () => invoke("POST", "/v1/sessions", { body: sessionBody }),
    check: (response) => {
      if (response.headers["www-authenticate"] !== "Bearer") fail("401 must carry WWW-Authenticate: Bearer");
      if (JSON.parse(response.body).error?.code !== "unauthenticated") fail("401 code must be unauthenticated");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "identity mismatch",
    expected: 403,
    response: () => invoke("POST", "/v1/sessions", { token: TOKENS.all, body: { ...sessionBody, ownerId: ABSENT_RUN } }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "identity_mismatch") fail("identity mismatch code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "absent record",
    expected: 404,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "notFound";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "GET",
        path: `/v1/runs/${ABSENT_RUN}`,
        headers: { authorization: `Bearer ${TOKENS.all}` },
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "not_found") fail("absent code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "stale version conflict",
    expected: 409,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "conflict";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "POST",
        path: `/v1/runs/${RUN}/transitions`,
        headers: { authorization: `Bearer ${TOKENS.all}` },
        body: JSON.stringify(transitionBody),
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("conflict code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unknown body field",
    expected: 400,
    response: () => invoke("POST", "/v1/sessions", { token: TOKENS.all, body: { ...sessionBody, smuggled: true } }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") fail("validation code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "undocumented state edge",
    expected: 409,
    response: () =>
      invoke("POST", `/v1/runs/${RUN}/transitions`, {
        token: TOKENS.all,
        body: { ...transitionBody, idempotencyKey: "fixture:transition:edge", nextState: "suspended" },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("edge conflict code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "terminal state reopen",
    expected: 409,
    response: () =>
      invoke("POST", `/v1/runs/${RUN}/transitions`, {
        token: TOKENS.all,
        body: {
          ...transitionBody,
          idempotencyKey: "fixture:transition:terminal",
          currentState: "completed",
          nextState: "ready",
          expectedVersion: 4,
        },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("terminal reopen code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unsupported declared version",
    expected: 400,
    response: () => invoke("GET", "/v1/health", { headers: { "x-yantra-api-version": "2" } }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "unsupported_api_version") fail("version code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "out-of-range page limit",
    expected: 400,
    response: () => invoke("GET", `/v1/runs/${RUN}/events?limit=500`, { token: TOKENS.all }),
    check: () => {},
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "method not allowed",
    expected: 405,
    response: () => invoke("PUT", `/v1/sessions/${SESSION}`, { token: TOKENS.all }),
    check: (response) => {
      if (response.headers.allow !== "GET, POST") fail("405 must carry Allow: GET, POST");
      if (JSON.parse(response.body).error?.code !== "method_not_allowed") fail("405 code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "absent checkpoint",
    expected: 404,
    response: () =>
      invoke("GET", `/v1/runs/${RUN}/checkpoints/${ABSENT_CHECKPOINT}`, {
        token: TOKENS.all,
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "not_found") fail("absent checkpoint code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "absent or foreign task lease",
    expected: 404,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "notFound";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "POST",
        path: "/v1/workers/leases",
        headers: { authorization: `Bearer ${TOKENS.all}` },
        body: JSON.stringify(leaseBody),
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "not_found") fail("absent lease task code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "stale, expired or wrong-worker lease renewal",
    expected: 409,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "conflict";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "POST",
        path: "/v1/workers/leases",
        headers: { authorization: `Bearer ${TOKENS.all}` },
        body: JSON.stringify(leaseRenewBody),
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("lease conflict code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "body-supplied worker identity",
    expected: 400,
    response: () =>
      invoke("POST", "/v1/workers/leases", {
        token: TOKENS.all,
        body: { ...leaseBody, workerId: "attacker" },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") fail("lease workerId code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "absent or foreign execution outcome",
    expected: 404,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "notFound";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "POST",
        path: `/v1/executions/${EXECUTION}/outcome`,
        headers: { authorization: `Bearer ${TOKENS.all}` },
        body: JSON.stringify({ ...outcomeBody, idempotencyKey: "fixture:outcome:absent" }),
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "not_found") fail("absent execution code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unvalidated success claim",
    expected: 409,
    response: () =>
      invoke("POST", `/v1/executions/${EXECUTION}/outcome`, {
        token: TOKENS.all,
        body: outcomeSuccessBody,
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("unvalidated success code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "stale execution version",
    expected: 409,
    response: () =>
      invoke("POST", `/v1/executions/${EXECUTION}/outcome`, {
        token: TOKENS.all,
        body: { ...outcomeBody, expectedVersion: 1, idempotencyKey: "fixture:outcome:stale" },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "conflict") fail("stale execution version code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "raw outcome payload or success flag",
    expected: 400,
    response: () =>
      invoke("POST", `/v1/executions/${EXECUTION}/outcome`, {
        token: TOKENS.all,
        body: { ...outcomeBody, success: true, payload: { raw: "evidence" } },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") fail("raw payload code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "effect attempt with a foreign owner assertion",
    expected: 403,
    response: () =>
      invoke("POST", "/v1/effects/authorize-attempt", {
        token: TOKENS.all,
        body: { ...effectAttemptBody, ownerId: ABSENT_RUN },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "identity_mismatch") fail("effect identity mismatch code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "stale or expired effect claim",
    expected: 403,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "effectDenied";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return invoke("POST", "/v1/effects/authorize-attempt", {
        service: scoped,
        token: TOKENS.all,
        body: effectAttemptBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "effect_denied") fail("effect denied code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unknown field in an effect attempt",
    expected: 400,
    response: () =>
      invoke("POST", "/v1/effects/authorize-attempt", {
        token: TOKENS.all,
        body: { ...effectAttemptBody, dispatch: true },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") fail("effect unknown field code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "effect attempt without a trusted authority",
    expected: 503,
    response: async () => {
      // A host adapter that does not implement the effect capability at all.
      const store = {
        async getSession() {
          throw new NotFoundError();
        },
      };
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return invoke("POST", "/v1/effects/authorize-attempt", {
        service: scoped,
        token: TOKENS.all,
        body: effectAttemptBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") fail("effect authority unavailable code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search without a protected retrieval port",
    expected: 503,
    response: async () => {
      // A base store that cannot resolve current protected content must fail
      // closed; it must not search the protected contentRef as text.
      const store = {};
      const scoped = createServiceHandler({
        authenticator: new BearerTokenAuthenticator(verifier),
        store,
      });
      return invoke("POST", "/v1/memory/search", {
        service: scoped,
        token: TOKENS.all,
        body: memorySearchBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") {
        fail("memory retrieval unavailable code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search candidate from a foreign scope",
    expected: 503,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "memoryForeign";
      const scoped = createServiceHandler({
        authenticator: new BearerTokenAuthenticator(verifier),
        store,
      });
      return invoke("POST", "/v1/memory/search", {
        service: scoped,
        token: TOKENS.all,
        body: memorySearchBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") {
        fail("memory foreign candidate code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search candidate already expired",
    expected: 503,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "memoryExpired";
      const scoped = createServiceHandler({
        authenticator: new BearerTokenAuthenticator(verifier),
        store,
      });
      return invoke("POST", "/v1/memory/search", {
        service: scoped,
        token: TOKENS.all,
        body: memorySearchBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") {
        fail("memory expired candidate code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search candidate with disabled retention",
    expected: 503,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "memoryRetentionDisabled";
      const scoped = createServiceHandler({
        authenticator: new BearerTokenAuthenticator(verifier),
        store,
      });
      return invoke("POST", "/v1/memory/search", {
        service: scoped,
        token: TOKENS.all,
        body: memorySearchBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") {
        fail("memory disabled retention code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search candidate with an unverified score",
    expected: 503,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "memoryUnverified";
      const scoped = createServiceHandler({
        authenticator: new BearerTokenAuthenticator(verifier),
        store,
      });
      return invoke("POST", "/v1/memory/search", {
        service: scoped,
        token: TOKENS.all,
        body: memorySearchBody,
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") {
        fail("memory unverified candidate code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search with an overlong query",
    expected: 400,
    response: () =>
      invoke("POST", "/v1/memory/search", {
        token: TOKENS.all,
        body: { ...memorySearchBody, query: "x".repeat(600) },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") {
        fail("memory overlong query code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "memory search requesting vector retrieval",
    expected: 400,
    response: () =>
      invoke("POST", "/v1/memory/search", {
        token: TOKENS.all,
        body: { ...memorySearchBody, searchStrategy: "vector" },
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "invalid_request") {
        fail("memory vector strategy code");
      }
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unknown route",
    expected: 404,
    response: () => invoke("GET", "/v1/does-not-exist", { token: TOKENS.all }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "not_found") fail("unknown route code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "oversized body",
    expected: 413,
    response: () =>
      invoke("POST", "/v1/sessions", {
        token: TOKENS.all,
        body: `{"retentionPolicy":"${"x".repeat(1_048_600)}"}`,
      }),
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "payload_too_large") fail("oversize code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "backend unavailable",
    expected: 503,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "unavailable";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "GET",
        path: `/v1/runs/${RUN}`,
        headers: { authorization: `Bearer ${TOKENS.all}` },
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "persistence_unavailable") fail("unavailable code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
  {
    label: "unhandled failure",
    expected: 500,
    response: async () => {
      const store = new FixtureStore();
      store.scenario = "internal";
      const scoped = createServiceHandler({ authenticator: new BearerTokenAuthenticator(verifier), store });
      return scoped({
        method: "GET",
        path: `/v1/runs/${RUN}`,
        headers: { authorization: `Bearer ${TOKENS.all}` },
      });
    },
    check: (response) => {
      if (JSON.parse(response.body).error?.code !== "internal_error") fail("internal code");
    },
    schema: () => document.components.schemas.ErrorEnvelope,
  },
];

for (const testCase of negativeCases) {
  const response = await testCase.response();
  if (response.status !== testCase.expected) {
    fail(`${testCase.label}: expected ${testCase.expected}, got ${response.status} ${response.body.slice(0, 160)}`);
    continue;
  }
  testCase.check(response);
  expectValid(`${testCase.label} response`, JSON.parse(response.body), testCase.schema(), document);
}

// Schema-negative fixtures: the artifact itself must reject malformed bodies.
expectInvalid(
  "createRun with nested and flat admission fields",
  { ...runBody, eventId: EVENT },
  schemas.CreateRunRequest,
  document,
);
expectInvalid(
  "createSession with an unexpected field",
  { ...sessionBody, owner: "elevated" },
  schemas.CreateSessionRequest,
  document,
);
expectInvalid(
  "transition with a malformed idempotency key",
  { ...transitionBody, idempotencyKey: " leading space" },
  schemas.RunTransitionRequest,
  document,
);
expectInvalid(
  "checkpoint with a short digest",
  { ...transitionBody, checkpoint: { ...transitionBody.checkpoint, digest: "abc" } },
  schemas.RunTransitionRequest,
  document,
);
expectInvalid(
  "transition missing the required event",
  { currentState: "created", nextState: "ready", expectedVersion: 0, expectedEventSequence: 2, idempotencyKey: "fixture:missing-event" },
  schemas.RunTransitionRequest,
  document,
);
expectInvalid(
  "checkpoint response with a short digest",
  {
    schemaVersion: "1",
    checkpoint: {
      checkpointId: CHECKPOINT,
      runId: RUN,
      stateVersion: 1,
      eventCursor: 2,
      digest: "abc",
      stateRef: null,
      createdAt: ISO,
    },
  },
  schemas.CheckpointEnvelope,
  document,
);
expectInvalid(
  "capabilities with a boolean backend schemaVersion",
  {
    schemaVersion: "1",
    capabilities: {
      durable: true,
      atomicTransitions: true,
      durableEffectJournal: false,
      keywordSearch: false,
      vectorSearch: false,
      distributedLeases: false,
      schemaVersion: true,
    },
  },
  schemas.CapabilitiesEnvelope,
  document,
);
expectInvalid(
  "lease renewal without a fencing version",
  { action: "renew", taskId: TASK, durationSeconds: 300 },
  schemas.WorkerLeaseRequest,
  document,
);
expectInvalid(
  "lease claim with a fencing version",
  { ...leaseBody, fencingVersion: 1 },
  schemas.WorkerLeaseRequest,
  document,
);
expectInvalid(
  "lease with a zero duration",
  { ...leaseBody, durationSeconds: 0 },
  schemas.WorkerLeaseRequest,
  document,
);
expectInvalid(
  "lease envelope with a negative fencing version",
  {
    schemaVersion: "1",
    lease: {
      leaseId: LEASE,
      taskId: TASK,
      workerId: "fixture-workload",
      fencingVersion: 0,
      expiresAt: ISO,
      action: "claimed",
    },
  },
  schemas.WorkerLeaseEnvelope,
  document,
);
expectInvalid(
  "execution outcome with an unknown status",
  { ...outcomeBody, outcome: "maybe" },
  schemas.ExecutionOutcomeRequest,
  document,
);
expectInvalid(
  "execution outcome without an expected version",
  { outcome: "failed", idempotencyKey: "fixture:outcome:invalid" },
  schemas.ExecutionOutcomeRequest,
  document,
);
expectInvalid(
  "execution outcome envelope with version zero",
  {
    schemaVersion: "1",
    outcome: {
      executionId: EXECUTION,
      invocationId: INVOCATION,
      status: "failed",
      version: 0,
      evidenceRef: null,
      idempotencyKey: "fixture:outcome:invalid",
      requestDigest: DIGEST,
      replayed: false,
      committedAt: ISO,
    },
  },
  schemas.ExecutionOutcomeEnvelope,
  document,
);
expectInvalid(
  "effect attempt with a schemaVersion (the store parser rejects it)",
  { ...effectAttemptBody, schemaVersion: "1" },
  schemas.EffectAttemptRequest,
  document,
);
expectInvalid(
  "effect attempt with a short claim digest",
  { ...effectAttemptBody, claim: { ...effectAttemptBody.claim, dispatchClaimHash: "abc" } },
  schemas.EffectAttemptRequest,
  document,
);
expectInvalid(
  "effect attempt without a claim",
  (() => {
    const body = { ...effectAttemptBody };
    delete body.claim;
    return body;
  })(),
  schemas.EffectAttemptRequest,
  document,
);
expectInvalid(
  "effect attempt confirmation echoing claim material",
  {
    schemaVersion: "1",
    authorization: {
      effectId: EFFECT,
      effectState: "AUTHORIZED",
      attemptNumber: 1,
      executionId: EXECUTION,
      approvalId: APPROVAL,
      approvalConsumedAt: ISO,
      policyVersion: "policy.fixture.v1",
      proposalDigest: DIGEST,
      idempotencyRef: "fixture:effect:attempt:1",
      eventId: EFFECT_EVENT,
      eventSequence: 2,
      committedVersion: 1,
      committedAt: ISO,
      dispatchClaimHash: CLAIM_DIGEST,
    },
  },
  schemas.EffectAuthorizationEnvelope,
  document,
);
expectInvalid(
  "effect attempt confirmation for a later attempt",
  {
    schemaVersion: "1",
    authorization: {
      effectId: EFFECT,
      effectState: "AUTHORIZED",
      attemptNumber: 2,
      executionId: EXECUTION,
      approvalId: APPROVAL,
      approvalConsumedAt: ISO,
      policyVersion: "policy.fixture.v1",
      proposalDigest: DIGEST,
      idempotencyRef: "fixture:effect:attempt:1",
      eventId: EFFECT_EVENT,
      eventSequence: 2,
      committedVersion: 1,
      committedAt: ISO,
    },
  },
  schemas.EffectAuthorizationEnvelope,
  document,
);

// Memory-search schema negatives: the artifact must reject a query that the
// handler bounds, a vector strategy, a leaking hit and an out-of-range score.
expectInvalid(
  "memory search with an overlong query",
  { ...memorySearchBody, query: "x".repeat(600) },
  schemas.MemorySearchRequest,
  document,
);
expectInvalid(
  "memory search requesting vector retrieval",
  { ...memorySearchBody, searchStrategy: "vector" },
  schemas.MemorySearchRequest,
  document,
);
expectInvalid(
  "memory search hit leaking a contentRef",
  {
    schemaVersion: "1",
    search: {
      strategy: "keyword",
      purpose: "fixture.retrieval",
      count: 1,
      hits: [
        {
          recordId: MEMORY_RECORD,
          score: 0.5,
          scoreType: "keyword",
          sourceRefs: [`session:${SESSION}`],
          snippet: "fixture snippet",
          confidence: null,
          contentRef: "memory:secret",
        },
      ],
    },
  },
  schemas.MemorySearchEnvelope,
  document,
);
expectInvalid(
  "memory search envelope with an out-of-range score",
  {
    schemaVersion: "1",
    search: {
      strategy: "keyword",
      purpose: "fixture.retrieval",
      count: 1,
      hits: [
        {
          recordId: MEMORY_RECORD,
          score: 2,
          scoreType: "keyword",
          sourceRefs: [`session:${SESSION}`],
          snippet: "fixture snippet",
          confidence: null,
        },
      ],
    },
  },
  schemas.MemorySearchEnvelope,
  document,
);

// Validator self-tests: prove the local validator is not vacuous.
expectInvalid(
  "Health with a wrong service name",
  { status: "ok", service: "not-the-service", schemaVersion: 1 },
  schemas.Health,
  document,
);
expectInvalid(
  "SessionEnvelope with a numeric schemaVersion",
  {
    schemaVersion: 1,
    session: {
      sessionId: SESSION,
      ownerId: OWNER,
      tenantId: TENANT,
      version: 0,
      retentionPolicy: "fixture-retention",
      createdAt: ISO,
      updatedAt: ISO,
    },
  },
  schemas.SessionEnvelope,
  document,
);

// ---------------------------------------------------------------------------
// Report.
// ---------------------------------------------------------------------------

if (failures.length > 0) {
  console.error(`Contract check failed (${failures.length}):`);
  for (const failure of failures) console.error(`- ${failure}`);
  process.exit(1);
}

console.log(
  `Contract check passed: ${operations.length} operations, ${documentedRoutes.size} documented routes, ` +
    `${artifactScopes.size} scopes, ${negativeCases.length} error fixtures, ` +
    `${schemaNegativeCount} schema-negative fixtures.`,
);
