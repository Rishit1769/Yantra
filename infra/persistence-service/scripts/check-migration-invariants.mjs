#!/usr/bin/env node
// Migration invariant check for the PostgreSQL migration set.
//
// Verifies that the reviewed SQL, across every committed migration in order,
// contains the owner/tenant scoping and ordering constraints required by
// dream_build.md 12.3-12.5, pins the immutable initial migration by checksum,
// and checks that the union of all DDL equals what `prisma migrate diff`
// regenerates from the current schema with the pinned Prisma version.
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

// The initial migration is immutable: later work must add a new directory, not
// rewrite or regenerate this file. The pinned digest makes an accidental edit a
// hard failure rather than a silent change to already-applied DDL.
const INIT_MIGRATION = "20261202000000_init";
const INIT_SHA256 = "baa2597c4c5d7a9fd1e2b5e0d22ab8c3acc23900222ebd9b0299c358fa38946c";

function migrationFiles() {
  if (process.argv[2]) return [resolve(process.argv[2])];
  const migrationsDir = join(root, "prisma", "migrations");
  const directories = readdirSync(migrationsDir, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => entry.name)
    .sort();
  if (directories.length === 0) throw new Error("no migration directories found");
  return directories.map((directory) => join(migrationsDir, directory, "migration.sql"));
}

function splitStatements(source) {
  // Prisma-generated PostgreSQL DDL has no procedural bodies, so statement
  // boundaries are semicolons outside comments. Normalize whitespace and
  // compare as multisets: later additive migrations can be emitted in a
  // different global order than `migrate diff --from-empty`, but they must
  // contain exactly the same DDL.
  const withoutComments = source.replace(/^\s*--.*$/gm, "");
  return withoutComments
    .split(";")
    .map((statement) => statement.replace(/\s+/g, " ").trim())
    .filter(Boolean)
    .sort();
}

let sqlPaths;
let sql;
let sqlSources;
let customSql = "";
try {
  sqlPaths = migrationFiles();
  sqlSources = sqlPaths.map((path) => readFileSync(path, "utf8"));
  // Custom DDL that Prisma cannot express declaratively is wrapped in
  // `-- yantra:custom-begin` / `-- yantra:custom-end` markers. The
  // reproducibility comparison below only covers the Prisma-managed statements;
  // the custom block is asserted against explicit expectations instead.
  const split = splitCustomBlocks(sqlSources.join("\n"));
  sql = split.prisma;
  customSql = split.custom;
} catch (error) {
  console.error(`Cannot read migrations: ${error.message}`);
  process.exit(1);
}

function splitCustomBlocks(source) {
  const CUSTOM_BEGIN = "-- yantra:custom-begin";
  const CUSTOM_END = "-- yantra:custom-end";
  const prismaParts = [];
  const customParts = [];
  let rest = source;
  while (rest.includes(CUSTOM_BEGIN)) {
    const start = rest.indexOf(CUSTOM_BEGIN);
    const end = rest.indexOf(CUSTOM_END, start);
    if (end === -1) throw new Error("unterminated yantra:custom block");
    prismaParts.push(rest.slice(0, start));
    customParts.push(rest.slice(start + CUSTOM_BEGIN.length, end));
    rest = rest.slice(end + CUSTOM_END.length);
  }
  prismaParts.push(rest);
  return { prisma: prismaParts.join("\n"), custom: customParts.join("\n") };
}

// When validating the repository's migration set, the initial migration must
// remain byte-identical. A custom path argument is treated as a focused probe
// and skips the repository-wide pin.
if (process.argv[2] === undefined) {
  const initIndex = sqlPaths.findIndex((path) => path.includes(INIT_MIGRATION));
  if (initIndex === -1) {
    fail(`the immutable ${INIT_MIGRATION} migration directory is missing`);
  } else if (digestOf(sqlSources[initIndex]) !== INIT_SHA256) {
    fail(`${INIT_MIGRATION}/migration.sql was modified; add a new migration instead`);
  }
}

function digestOf(source) {
  return createHash("sha256").update(source).digest("hex");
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
  ["transition_receipt", ["owner_id", "tenant_id", "idempotency_key"], "exact transition replay key"],
  ["execution_receipt", ["execution_id", "owner_id", "tenant_id"], "one settlement per tool execution"],
  ["execution_receipt", ["owner_id", "tenant_id", "idempotency_key"], "exact execution-outcome replay key"],
  ["execution_evidence", ["execution_id", "owner_id", "tenant_id"], "write-once trusted evidence per execution"],
  ["effect_outbound_intent", ["effect_id", "attempt_number"], "one outbound intent per attempt"],
  ["effect_outbound_intent", ["owner_id", "invocation_id"], "one outbound intent per invocation"],
  ["effect_evidence", ["effect_id", "attempt_number"], "write-once host-owned evidence per attempt"],
  ["effect_settlement", ["effect_id", "attempt_number"], "exactly-once settlement per attempt"],
  ["effect_observation", ["effect_id", "attempt_number"], "one committed observation per attempt"],
  ["memory_index_epoch", ["owner_id", "tenant_id"], "one authoritative retrieval epoch per scope"],
  ["memory_index_entry", ["memory_id", "owner_id", "tenant_id", "source_epoch"], "one index entry per memory and epoch"],
  ["memory_retention_evidence", ["memory_id", "owner_id", "tenant_id", "source_epoch"], "one retention evidence per memory and epoch"],
  ["memory_revocation", ["revocation_id", "owner_id", "tenant_id"], "addressable revocation evidence"],
  ["coordination_task", ["task_id", "owner_id", "tenant_id"], "scoped exact coordination task tuple"],
  ["coordination_lease", ["task_id", "fence"], "strictly increasing fence per task"],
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

// The derived lexical index must be GIN-backed (Prisma emits USING GIN, which
// the B-tree index parser above intentionally ignores).
if (!/CREATE INDEX "memory_index_entry_lexemes_idx" ON "memory_index_entry" USING GIN \("lexemes"\);/.test(sql)) {
  fail("memory_index_entry is missing its GIN lexemes index");
}
for (const table of ["memory_index_epoch", "memory_index_entry", "memory_retention_evidence", "memory_revocation"]) {
  if (!tables.has(table)) fail(`protected memory foundation table ${table} is missing`);
}
for (const table of ["coordination_task", "coordination_lease", "coordination_effect"]) {
  if (!tables.has(table)) fail(`distributed coordination table ${table} is missing`);
}

// Custom (non-Prisma-expressible) invariants for protected keyword memory. The
// full-text access path must pin an explicit text search configuration, and the
// bounded-derivation CHECK constraints must exist. These run only for the
// repository-wide set, not for a focused single-file probe.
if (process.argv[2] === undefined) {
  const CUSTOM_REQUIRED = [
    [
      "a stored tsvector generated from lexemes with the pinned simple configuration",
      /CREATE FUNCTION "yantra_memory_lexemes_tsv"\("terms" text\[\]\) RETURNS tsvector\s+LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE\s+AS \$\$ SELECT to_tsvector\('pg_catalog\.simple'::regconfig, array_to_string\(\$1, ' '\)\) \$\$;/,
    ],
    [
      "a generated search_vector column derived from lexemes",
      /ALTER TABLE "memory_index_entry" ADD COLUMN "search_vector" tsvector\s+GENERATED ALWAYS AS \("yantra_memory_lexemes_tsv"\("lexemes"\)\) STORED;/,
    ],
    [
      "a GIN index on the stored full-text vector",
      /CREATE INDEX "memory_index_entry_search_vector_idx"\s+ON "memory_index_entry" USING GIN \("search_vector"\);/,
    ],
    [
      "a lexeme count/byte/cardinality consistency check",
      /ADD CONSTRAINT "memory_index_entry_lexeme_bounds" CHECK \(\s*"term_count" >= 0\s+AND "term_count" <= 512\s+AND cardinality\("lexemes"\) = "term_count"/,
    ],
    [
      "a source digest format check",
      /ADD CONSTRAINT "memory_index_entry_source_digest_format" CHECK \("source_digest" ~ '\^\[0-9a-f\]\{64\}\$'\)/,
    ],
    [
      "a nonnegative index-entry epoch check",
      /ADD CONSTRAINT "memory_index_entry_source_epoch_nonnegative" CHECK \("source_epoch" >= 0\)/,
    ],
    [
      "a nonnegative epoch check on the scope authority row",
      /ADD CONSTRAINT "memory_index_epoch_epoch_nonnegative" CHECK \("epoch" >= 0\)/,
    ],
    [
      "a nonnegative retention-evidence epoch check",
      /ADD CONSTRAINT "memory_retention_evidence_source_epoch_nonnegative" CHECK \("source_epoch" >= 0\)/,
    ],
    [
      "a retention-evidence digest format check",
      /ADD CONSTRAINT "memory_retention_evidence_digest_format" CHECK \("evidence_digest" ~ '\^\[0-9a-f\]\{64\}\$'\)/,
    ],
    [
      "a nonnegative revocation epoch check",
      /ADD CONSTRAINT "memory_revocation_source_epoch_nonnegative" CHECK \("source_epoch" >= 0\)/,
    ],
    [
      "a single ACTIVE coordination lease per task",
      /CREATE UNIQUE INDEX "coordination_lease_single_active_idx"\s+ON "coordination_lease"\("task_id"\) WHERE "state" = 'active';/,
    ],
    [
      "a strictly monotonic coordination lease fence trigger",
      /CREATE FUNCTION "yantra_coordination_lease_fence_monotonic"\(\) RETURNS trigger[\s\S]*?RAISE EXCEPTION 'coordination lease fence must increase monotonically';[\s\S]*?END;[\s\S]*?CREATE TRIGGER "coordination_lease_fence_monotonic_trigger"\s+BEFORE INSERT ON "coordination_lease"/,
    ],
    [
      "a nondecreasing coordination task fence trigger",
      /CREATE TRIGGER "coordination_task_fence_monotonic_trigger"\s+BEFORE UPDATE OF "fence" ON "coordination_task"/,
    ],
  ];
  for (const [label, pattern] of CUSTOM_REQUIRED) {
    if (!pattern.test(customSql)) fail(`custom DDL is missing ${label}`);
  }
  // Custom statements must stay inside the marked block: if any leaked into the
  // Prisma-managed section, the reproducibility comparison above reports it.
  if (!customSql.includes("GENERATED ALWAYS AS")) {
    fail("the yantra:custom block must contain the full-text generated column");
  }
}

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

// Reproducibility: the union of all migration DDL must equal a fresh diff from
// the current schema. Ordering is not compared because `migrate diff
// --from-empty` may emit additive tables in a different global position than a
// later migration file, while the resulting schema is identical.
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
    const committed = splitStatements(sql);
    const regenerated = splitStatements(diff.stdout);
    if (committed.length !== regenerated.length) {
      fail(
        `migration set has ${committed.length} DDL statements but a fresh diff has ${regenerated.length}`,
      );
    } else {
      const mismatch = committed.findIndex((statement, index) => statement !== regenerated[index]);
      if (mismatch !== -1) {
        fail(
          "migration set differs from a fresh `prisma migrate diff` output; " +
            `first differing statement: ${committed[mismatch].slice(0, 160)}`,
        );
      }
    }
  }
}

const digests = sqlSources.map((source) => createHash("sha256").update(source).digest("hex"));

if (failures.length > 0) {
  console.error(`Migration invariant check failed (${failures.length}):`);
  for (const failure of failures) console.error(`- ${failure}`);
  process.exit(1);
}

console.log(
  `Migration invariants hold: ${tables.size} tables, ${foreignKeys.length} composite owner-scoped FKs, ` +
    `${uniqueIndexes.length} unique indexes, ${ordinaryIndexes.length} indexes.`,
);
for (const [index, path] of sqlPaths.entries()) {
  console.log(`${path.slice(root.length + 1)} sha256 ${digests[index]}`);
}
