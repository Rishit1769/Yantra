#!/usr/bin/env node
// Migration invariant check for the initial PostgreSQL migration.
//
// Verifies that the reviewed SQL contains the owner/tenant scoping and ordering
// constraints required by dream_build.md 12.3-12.5, and that the committed
// migration is byte-identical to what `prisma migrate diff` regenerates from the
// schema with the pinned Prisma version.
//
// Usage: node scripts/check-migration-invariants.mjs [migration.sql]
// Exit 0 = all invariants hold; exit 1 = violation or non-reproducible SQL.

import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readdirSync, readFileSync, existsSync } from "node:fs";
import { join, resolve } from "node:path";

const root = process.cwd();
const failures = [];
const fail = (message) => failures.push(message);

function latestMigration() {
  if (process.argv[2]) return resolve(process.argv[2]);
  const migrationsDir = join(root, "prisma", "migrations");
  const directories = readdirSync(migrationsDir, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => entry.name)
    .sort();
  const latest = directories.at(-1);
  if (latest === undefined) throw new Error("no migration directories found");
  return join(migrationsDir, latest, "migration.sql");
}

let sqlPath;
let sql;
try {
  sqlPath = latestMigration();
  sql = readFileSync(sqlPath, "utf8");
} catch (error) {
  console.error(`Cannot read migration: ${error.message}`);
  process.exit(1);
}

const normalize = (list) =>
  list
    .split(",")
    .map((value) => value.trim().replace(/^"|"$/g, ""))
    .filter(Boolean);

const tables = new Map();
for (const match of sql.matchAll(/CREATE TABLE "([^"]+)" \(([\s\S]*?)\n\);/g)) {
  const columns = new Map();
  for (const line of match[2].matchAll(/^\s+"([^"]+)"\s+([A-Z][A-Z0-9_ ]*?)(?:,)?$/gm)) {
    columns.set(line[1], line[2].trim());
  }
  tables.set(match[1], columns);
}

const uniqueIndexes = [];
const ordinaryIndexes = [];
for (const match of sql.matchAll(/CREATE (UNIQUE )?INDEX "[^"]+" ON "([^"]+)"\(([^)]*)\);/g)) {
  const entry = { table: match[2], columns: normalize(match[3]) };
  (match[1] === "UNIQUE " ? uniqueIndexes : ordinaryIndexes).push(entry);
}

const foreignKeys = [];
for (const match of sql.matchAll(
  /ALTER TABLE "([^"]+)" ADD CONSTRAINT "[^"]+" FOREIGN KEY \(([^)]*)\) REFERENCES "([^"]+)"\(([^)]*)\)/g,
)) {
  foreignKeys.push({
    childTable: match[1],
    childColumns: normalize(match[2]),
    parentTable: match[3],
    parentColumns: normalize(match[4]),
  });
}

if (tables.size < 20) fail(`expected at least 20 tables, found ${tables.size}`);
if (foreignKeys.length < 20) fail(`expected at least 20 foreign keys, found ${foreignKeys.length}`);

for (const [table, columns] of tables) {
  if (table === "owner" || table === "migration") continue;
  for (const column of ["owner_id", "tenant_id"]) {
    if (!columns.has(column)) fail(`${table} is missing column ${column}`);
    else if (!columns.get(column).includes("NOT NULL")) {
      fail(`${table}.${column} must be NOT NULL`);
    }
  }
}

for (const foreignKey of foreignKeys) {
  for (const column of ["owner_id", "tenant_id"]) {
    if (!foreignKey.childColumns.includes(column)) {
      fail(
        `foreign key ${foreignKey.childTable}(${foreignKey.childColumns.join(",")}) ` +
          `does not include ${column}`,
      );
    }
  }
  if (foreignKey.childColumns.length !== foreignKey.parentColumns.length) {
    fail(`foreign key arity mismatch for ${foreignKey.childTable}`);
  }
}

const hasUnique = (table, tuple) =>
  uniqueIndexes.some(
    (index) =>
      index.table === table &&
      index.columns.length === tuple.length &&
      tuple.every((column) => index.columns.includes(column)),
  );

const hasIndex = (table, prefix) =>
  [...uniqueIndexes, ...ordinaryIndexes].some(
    (index) =>
      index.table === table &&
      prefix.every((column) => index.columns.includes(column)),
  );

// Exact ordering and uniqueness invariants: (table, column tuple, why).
const REQUIRED_UNIQUE = [
  ["message", ["session_id", "ordinal"], "session append order"],
  ["event", ["run_id", "sequence"], "per-run event order"],
  ["checkpoint", ["run_id", "state_version"], "safe boundary per state version"],
  ["approval", ["execution_id", "proposal_hash"], "single-use approval binding"],
  ["effect_attempt", ["effect_id", "attempt_number"], "attempt numbering"],
  ["schedule_occurrence", ["schedule_id", "occurrence_key"], "schedule firing key"],
  ["worker_lease", ["task_id", "fencing_version"], "fencing token"],
  ["effect", ["owner_id", "idempotency_ref"], "owner idempotency key"],
];
for (const [table, tuple, why] of REQUIRED_UNIQUE) {
  if (!hasUnique(table, tuple)) fail(`${table} is missing unique(${tuple.join(", ")}) for ${why}`);
}

if (!hasIndex("effect", ["owner_id", "state"])) fail("effect is missing index(owner_id, state)");
if (!hasIndex("schedule", ["enabled", "next_due"])) fail("schedule is missing index(enabled, next_due)");
if (!hasIndex("schedule_occurrence", ["status", "due_at"])) {
  fail("schedule_occurrence is missing index(status, due_at)");
}
if (!hasIndex("approval", ["expires_at"])) fail("approval is missing index(expires_at)");

// The Event foreign key must pin run and session together.
const eventForeignKey = foreignKeys.find((foreignKey) => foreignKey.childTable === "event");
if (
  eventForeignKey === undefined ||
  !["run_id", "session_id"].every((column) => eventForeignKey.childColumns.includes(column))
) {
  fail("event foreign key must include run_id and session_id");
}

// Raw credentials must never be columns.
const FORBIDDEN_COLUMN = /^(token|access_token|refresh_token|password|secret|api_key|private_key|client_secret)$/;
for (const [table, columns] of tables) {
  for (const column of columns.keys()) {
    if (FORBIDDEN_COLUMN.test(column)) fail(`${table}.${column} looks like a raw credential column`);
  }
}

// The Python contract serializes run state as lowercase strings.
if (!/CREATE TYPE "RunState" AS ENUM \('created',/.test(sql)) {
  fail("RunState enum does not serialize the Python contract's lowercase values");
}
for (const value of ["'ACCEPTED'", "'CONFIRMED'", "'PARTIAL'", "'FAILED'", "'UNKNOWN'"]) {
  if (!sql.includes(value)) fail(`ReceiptState is missing settlement value ${value}`);
}

// Reproducibility: the committed SQL must equal a fresh diff from the schema.
if (failures.length === 0) {
  const npx = process.platform === "win32" ? "npx.cmd" : "npx";
  const diff = spawnSync(
    npx,
    [
      "--no-install",
      "prisma",
      "migrate",
      "diff",
      "--from-empty",
      "--to-schema",
      "prisma/schema.prisma",
      "--script",
    ],
    {
      cwd: root,
      encoding: "utf8",
      env: { ...process.env, DATABASE_URL: "postgresql://127.0.0.1:1/yantra_schema" },
    },
  );
  if (diff.error !== undefined || diff.status !== 0) {
    fail(`prisma migrate diff failed: ${diff.error?.message ?? diff.stderr?.trim()}`);
  } else {
    const regenerated = diff.stdout.replace(/\r\n/g, "\n").trimEnd();
    const committed = sql.replace(/\r\n/g, "\n").trimEnd();
    if (regenerated !== committed) {
      fail("committed migration.sql differs from a fresh `prisma migrate diff` output");
    }
  }
}

const digest = createHash("sha256").update(sql).digest("hex");

if (failures.length > 0) {
  console.error(`Migration invariant check failed (${failures.length}):`);
  for (const failure of failures) console.error(`- ${failure}`);
  process.exit(1);
}

console.log(
  `Migration invariants hold: ${tables.size} tables, ${foreignKeys.length} composite owner-scoped FKs, ` +
    `${uniqueIndexes.length} unique indexes, ${ordinaryIndexes.length} indexes.`,
);
console.log(`migration.sql sha256 ${digest}`);
