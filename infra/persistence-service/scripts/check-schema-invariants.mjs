#!/usr/bin/env node
// Schema invariant check for the optional PostgreSQL persistence service.
//
// This does not replace Prisma validation. It asserts the properties Prisma
// cannot express declaratively here: every private model is owner-scoped,
// every foreign key carries the owner and tenant, and the ordering constraints
// named by dream_build.md 12.3-12.5 exist as unique tuples.
//
// Usage: node scripts/check-schema-invariants.mjs [schemaPath]
// Exit 0 = all invariants hold; exit 1 = at least one violation.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";

const schemaPath = resolve(process.argv[2] ?? "prisma/schema.prisma");

const failures = [];
const fail = (message) => failures.push(message);

let source;
try {
  source = readFileSync(schemaPath, "utf8");
} catch (error) {
  console.error(`Cannot read schema at ${schemaPath}: ${error.message}`);
  process.exit(1);
}

// Strip comments so documentation text cannot satisfy a check.
const schema = source.replace(/^\s*\/\/.*$/gm, "");

const models = new Map();
for (const match of schema.matchAll(/^model\s+(\w+)\s*\{([\s\S]*?)^\}/gm)) {
  models.set(match[1], match[2]);
}
for (const match of schema.matchAll(/^enum\s+(\w+)\s*\{([\s\S]*?)^\}/gm)) {
  models.set(`enum:${match[1]}`, match[2]);
}

const modelNames = [...models.keys()].filter((name) => !name.startsWith("enum:"));
if (modelNames.length < 20) {
  fail(`expected at least 20 models, parsed ${modelNames.length}`);
}

const enumBody = (name) => models.get(`enum:${name}`) ?? "";

const normalize = (list) => list.split(",").map((value) => value.trim()).filter(Boolean);
const uniqueTuples = (body) =>
  [...body.matchAll(/@@unique\(\[([^\]]+)\]\)/g)].map((match) => normalize(match[1]));

const NON_OWNED_MODELS = new Set(["Owner", "Migration"]);

for (const model of modelNames) {
  const body = models.get(model);
  const fieldLines = body.split("\n").filter((line) => /^\s*\w+\s+\S/.test(line));
  const fields = new Map();
  for (const line of fieldLines) {
    const match = line.match(/^\s*(\w+)\s+([A-Za-z0-9_]+(?:\[\])?\??)/);
    if (match) fields.set(match[1], match[2]);
  }

  if (!NON_OWNED_MODELS.has(model)) {
    for (const required of ["ownerId", "tenantId"]) {
      const type = fields.get(required);
      if (type === undefined) fail(`${model} is missing required field ${required}`);
      else if (type.endsWith("?")) fail(`${model}.${required} must not be nullable`);
    }
  }

  if (!/@@map\("[a-z0-9_]+"\)/.test(body)) {
    fail(`${model} has no explicit @@map table name`);
  }

  for (const match of body.matchAll(/@relation\(([^)]*)\)/g)) {
    const fieldsMatch = match[1].match(/fields:\s*\[([^\]]+)\]/);
    if (fieldsMatch === null) continue;
    const relationFields = normalize(fieldsMatch[1]);
    for (const required of ["ownerId", "tenantId"]) {
      if (!relationFields.includes(required)) {
        fail(`${model} relation ${relationFields.join("+")} is not owner-scoped (missing ${required})`);
      }
    }
  }
}

// Ordering and uniqueness invariants from dream_build.md 12.3-12.5.
const REQUIRED_UNIQUE_TUPLES = [
  ["Message", ["sessionId", "ordinal"], "append order per session"],
  ["Event", ["runId", "sequence"], "exact per-run event sequence"],
  ["Checkpoint", ["runId", "stateVersion"], "one safe boundary per state version"],
  ["Approval", ["executionId", "proposalHash"], "single-use approval binding"],
  ["EffectAttempt", ["effectId", "attemptNumber"], "one row per effect attempt"],
  ["ScheduleOccurrence", ["scheduleId", "occurrenceKey"], "unique schedule firing key"],
  ["WorkerLease", ["taskId", "fencingVersion"], "monotonic fencing token"],
  ["Effect", ["ownerId", "idempotencyRef"], "idempotent retry key per owner"],
  ["TransitionReceipt", ["ownerId", "tenantId", "idempotencyKey"], "exact run-transition replay key"],
  ["ExecutionReceipt", ["executionId", "ownerId", "tenantId"], "one settlement per tool execution"],
  ["ExecutionReceipt", ["ownerId", "tenantId", "idempotencyKey"], "exact execution-outcome replay key"],
  ["ExecutionEvidence", ["executionId", "ownerId", "tenantId"], "write-once trusted evidence per execution"],
  ["EffectEvidence", ["effectId", "attemptNumber"], "write-once host-owned evidence per effect attempt"],
  ["EffectSettlement", ["effectId", "attemptNumber"], "exactly-once settlement per effect attempt"],
  ["EffectObservation", ["effectId", "attemptNumber"], "one committed observation per effect attempt"],
  ["MemoryIndexEntry", ["memoryId", "ownerId", "tenantId", "sourceEpoch"], "one index entry per memory and epoch"],
  ["MemoryIndexEpoch", ["ownerId", "tenantId"], "one authoritative retrieval epoch per scope"],
  ["MemoryRetentionEvidence", ["memoryId", "ownerId", "tenantId", "sourceEpoch"], "one retention evidence per memory and epoch"],
  ["MemoryRevocation", ["revocationId", "ownerId", "tenantId"], "addressable revocation evidence"],
  ["MemoryRecord", ["memoryId", "ownerId", "tenantId"], "scoped exact memory tuple for evidence binding"],
  ["CoordinationTask", ["taskId", "ownerId", "tenantId"], "scoped exact coordination task tuple"],
  ["CoordinationLease", ["taskId", "fence"], "strictly increasing fence per task"],
];
for (const [model, tuple, why] of REQUIRED_UNIQUE_TUPLES) {
  const body = models.get(model);
  if (body === undefined) {
    fail(`missing model ${model} (${why})`);
    continue;
  }
  const matches = uniqueTuples(body).some(
    (candidate) =>
      candidate.length === tuple.length && tuple.every((field) => candidate.includes(field)),
  );
  if (!matches) fail(`${model} is missing @@unique([${tuple.join(", ")}]) for ${why}`);
}

// Event must be pinned to one run/session pair by its foreign key.
const eventBody = models.get("Event") ?? "";
const eventRunScoped = [...eventBody.matchAll(/@relation\(([^)]*)\)/g)].some((match) => {
  const fieldsMatch = match[1].match(/fields:\s*\[([^\]]+)\]/);
  if (fieldsMatch === null) return false;
  const relationFields = normalize(fieldsMatch[1]);
  return ["runId", "sessionId"].every((field) => relationFields.includes(field));
});
if (!eventRunScoped) fail("Event must reference Run through (runId, sessionId, ownerId, tenantId)");

// Protected keyword memory (dream_build.md 14.2-14.5): the derived lexical
// column needs a GIN index for scoped containment, and the existing memory
// metadata must not grow a plaintext corpus column.
const memoryIndexEntryBody = models.get("MemoryIndexEntry") ?? "";
if (!/@@index\(\[lexemes\],\s*type:\s*Gin\)/.test(memoryIndexEntryBody)) {
  fail("MemoryIndexEntry.lexemes needs a GIN index for bounded keyword search");
}
if (!/@@index\(\[ownerId,\s*tenantId,\s*sourceEpoch\]\)/.test(memoryIndexEntryBody)) {
  fail("MemoryIndexEntry needs a scoped (ownerId, tenantId, sourceEpoch) index");
}
const memoryRecordBody = models.get("MemoryRecord") ?? "";
for (const field of ["content", "text", "body", "snippet", "plaintext"]) {
  if (new RegExp(`^\\s*${field}\\s+[A-Za-z]`, "m").test(memoryRecordBody)) {
    fail(`MemoryRecord must not store plaintext ${field}; use a protected locator and derived index`);
  }
}

// Index and retention evidence must bind the exact scoped memory tuple so the
// database refuses a forged pointer; revocation evidence stays independent of
// the payload it deletes.
for (const model of ["MemoryIndexEntry", "MemoryRetentionEvidence"]) {
  const body = models.get(model) ?? "";
  const scopedMemoryRelation = [...body.matchAll(/@relation\(([^)]*)\)/g)].some((match) => {
    const fieldsMatch = match[1].match(/fields:\s*\[([^\]]+)\]/);
    return fieldsMatch !== null && normalize(fieldsMatch[1]).includes("memoryId");
  });
  if (!scopedMemoryRelation) {
    fail(`${model} must relate to MemoryRecord through (memoryId, ownerId, tenantId)`);
  }
}
const revocationBody = models.get("MemoryRevocation") ?? "";
if (/@relation\([^)]*fields:\s*\[[^\]]*memoryId/.test(revocationBody)) {
  fail("MemoryRevocation must not reference the payload row; tombstones outlive deletion");
}

// Serialized enum values shared with the Python contracts.
const runStateValues = ["created", "queued", "ready", "resource_blocked", "running"];
for (const value of runStateValues) {
  if (!enumBody("RunState").includes(`@map("${value}")`)) {
    fail(`RunState is missing mapped value "${value}" required by the Python contract`);
  }
}
for (const value of ["system", "developer", "user", "assistant", "tool"]) {
  if (!enumBody("MessageRole").includes(`@map("${value}")`)) {
    fail(`MessageRole is missing mapped value "${value}"`);
  }
}
for (const value of ["host", "user", "model", "tool", "external"]) {
  if (!enumBody("ProvenanceSource").includes(`@map("${value}")`)) {
    fail(`ProvenanceSource is missing mapped value "${value}"`);
  }
}
for (const value of ["ACCEPTED", "CONFIRMED", "PARTIAL", "FAILED", "UNKNOWN"]) {
  if (!enumBody("ReceiptState").includes(value)) {
    fail(`ReceiptState is missing distinct settlement value "${value}"`);
  }
}

// No raw secrets are modeled: credential_ref-style pointers only.
const FORBIDDEN_FIELD = /^(token|accessToken|refreshToken|password|secret|apiKey|privateKey|clientSecret)$/i;
for (const model of modelNames) {
  for (const line of models.get(model).split("\n")) {
    const match = line.match(/^\s*(\w+)\s+[A-Za-z0-9_]+(?:\[\])?\??/);
    if (match && FORBIDDEN_FIELD.test(match[1])) {
      fail(`${model}.${match[1]} looks like a raw credential field`);
    }
  }
}

const relationCount = modelNames
  .map((model) => models.get(model))
  .join("\n")
  .match(/@relation\(/g)?.length ?? 0;
if (relationCount < 20) {
  fail(`expected at least 20 owner-scoped foreign keys, found ${relationCount}`);
}

if (failures.length > 0) {
  console.error(`Schema invariant check failed (${failures.length}):`);
  for (const failure of failures) console.error(`- ${failure}`);
  process.exit(1);
}

console.log(
  `Schema invariants hold: ${modelNames.length} models, ${relationCount} owner-scoped relations, ` +
    `${REQUIRED_UNIQUE_TUPLES.length} ordering/uniqueness tuples verified.`,
);
