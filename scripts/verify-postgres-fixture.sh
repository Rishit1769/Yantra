#!/usr/bin/env bash
#
# One-command live PostgreSQL verification for YANTRA.
#
# Boots a fresh, disposable PostgreSQL, applies the optional service's committed
# Prisma migrations, then runs the Node service tests and the Python
# transition/checkpoint parity test against it. Everything lives under a private
# temporary directory owned by this process; the cluster is stopped and the
# directory removed on exit.
#
# The script deliberately ignores any ambient DATABASE_URL (or
# YANTRA_FIXTURE_POSTGRES_URL) and never connects to a caller-supplied server.
#
# PostgreSQL binaries come from one of:
#   1. YANTRA_PG_BINDIR (explicit, must contain initdb, pg_ctl and postgres);
#   2. initdb and pg_ctl discovered together on PATH;
#   3. on macOS arm64 only, the pinned @embedded-postgres/darwin-arm64 package,
#      after verifying its SHA-256 before unpacking.
#
# Advisory not required for normal use:
#   YANTRA_PG_FIXTURE_TARBALL=/path/to/darwin-arm64-16.16.0-beta.19.tgz
#       Use an already-downloaded copy of the pinned package instead of curl.
#       The same SHA-256 check still applies.
#
# Exit status is non-zero if any setup, migration, Node or Python check fails.
#
set -euo pipefail
IFS=$'\n\t'
umask 077

readonly EMBEDDED_PACKAGE="@embedded-postgres/darwin-arm64"
readonly EMBEDDED_VERSION="16.16.0-beta.19"
readonly EMBEDDED_SHA256="ebbd3298ae83e47bcb5f6966969e67505a9c8e42657d6e263c616fb083bd0dea"
readonly EMBEDDED_URL="https://registry.npmjs.org/@embedded-postgres/darwin-arm64/-/darwin-arm64-16.16.0-beta.19.tgz"
readonly MINIMUM_PG_MAJOR=16
readonly FIXTURE_USER="fixture"
readonly FIXTURE_DB="yantra_fixture"

readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
readonly REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
readonly SERVICE_DIR="$REPO_ROOT/infra/persistence-service"
readonly PARITY_TEST="tests/unit/test_v1_persistence_transition_parity.py"
readonly STORE_PARITY_TEST="tests/unit/test_v1_distributed_store_parity.py"

log() { printf '[verify-postgres] %s\n' "$*" >&2; }
die() { printf '[verify-postgres] ERROR: %s\n' "$*" >&2; exit 1; }

# Refuse to inherit a caller database. This run only ever targets the fixture it
# creates below.
unset DATABASE_URL YANTRA_FIXTURE_POSTGRES_URL PGHOST PGPORT PGUSER PGDATABASE PGPASSWORD
unset PGSERVICE PGSERVICEFILE PGOPTIONS PGSSLMODE

WORK=""
PG_BIN=""
PG_SOURCE=""

cleanup() {
  local status=$?
  if [ -n "$PG_BIN" ] && [ -n "$WORK" ] && [ -f "$WORK/data/postmaster.pid" ]; then
    if ! "$PG_BIN/pg_ctl" -D "$WORK/data" -m fast -w -t 30 stop >/dev/null 2>&1; then
      if "$PG_BIN/pg_ctl" -D "$WORK/data" status >/dev/null 2>&1; then
        log "a disposable PostgreSQL process is still running; retained its private data directory"
        exit 1
      fi
    fi
  fi
  if [ -n "$WORK" ] && [ -d "$WORK" ]; then
    rm -rf -- "$WORK"
  fi
  return "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

require_command() {
  command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"
}

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    die "need shasum or sha256sum to verify the embedded PostgreSQL package"
  fi
}

# --- Preflight -------------------------------------------------------------

require_command uname
require_command tar
require_command mktemp
require_command node
require_command npm
require_command uv
require_command openssl
require_command awk

[ -f "$SERVICE_DIR/package-lock.json" ] || die "missing $SERVICE_DIR/package-lock.json"
[ -f "$SERVICE_DIR/prisma/schema.prisma" ] || die "missing Prisma schema"
[ -d "$SERVICE_DIR/prisma/migrations" ] || die "missing Prisma migrations"
[ -f "$REPO_ROOT/$PARITY_TEST" ] || die "missing $PARITY_TEST"
[ -f "$REPO_ROOT/$STORE_PARITY_TEST" ] || die "missing $STORE_PARITY_TEST"

# A short, fixed base keeps the Unix socket within the platform address limit.
WORK="$(mktemp -d /tmp/yantra-pg-fixture.XXXXXX)"
[ -n "$WORK" ] && [ -d "$WORK" ] || die "could not create a private temporary directory"

# --- Resolve PostgreSQL binaries ------------------------------------------

resolve_host_postgres() {
  local bindir="${YANTRA_PG_BINDIR:-}"
  if [ -n "$bindir" ]; then
    [ -d "$bindir" ] || die "YANTRA_PG_BINDIR is not a directory: $bindir"
    PG_BIN="$(cd -- "$bindir" && pwd)"
  else
    local initdb_path pgctl_path
    initdb_path="$(command -v initdb || true)"
    pgctl_path="$(command -v pg_ctl || true)"
    if [ -n "$initdb_path" ] && [ -n "$pgctl_path" ]; then
      [ "$(dirname -- "$initdb_path")" = "$(dirname -- "$pgctl_path")" ] ||
        die "initdb and pg_ctl resolve to different installations; set YANTRA_PG_BINDIR explicitly"
      PG_BIN="$(dirname -- "$initdb_path")"
    elif [ -n "$initdb_path" ] || [ -n "$pgctl_path" ]; then
      die "found only one of initdb/pg_ctl on PATH; install a complete PostgreSQL or set YANTRA_PG_BINDIR"
    else
      return 1
    fi
  fi

  [ -x "$PG_BIN/initdb" ] || die "not executable: $PG_BIN/initdb"
  [ -x "$PG_BIN/pg_ctl" ] || die "not executable: $PG_BIN/pg_ctl"
  [ -x "$PG_BIN/postgres" ] || die "not executable: $PG_BIN/postgres"
  PG_SOURCE="host binaries at $PG_BIN"
}

prepare_embedded_postgres() {
  [ "$(uname -s)" = "Darwin" ] || die "no PostgreSQL found; install one or set YANTRA_PG_BINDIR"
  [ "$(uname -m)" = "arm64" ] ||
    die "no PostgreSQL found; the embedded fallback only covers macOS arm64, so install one or set YANTRA_PG_BINDIR"

  local tarball="${YANTRA_PG_FIXTURE_TARBALL:-}"
  local download_dir="$WORK/embedded"
  mkdir -p "$download_dir"

  if [ -n "$tarball" ]; then
    [ -f "$tarball" ] || die "YANTRA_PG_FIXTURE_TARBALL is not a file: $tarball"
    log "using local embedded package: $tarball"
  else
    require_command curl
    tarball="$download_dir/darwin-arm64-${EMBEDDED_VERSION}.tgz"
    log "downloading $EMBEDDED_PACKAGE@$EMBEDDED_VERSION"
    curl -fsSL --retry 2 --connect-timeout 15 --max-time 600 \
      -o "$tarball.part" "$EMBEDDED_URL" ||
      die "failed to download $EMBEDDED_PACKAGE@$EMBEDDED_VERSION"
    mv -- "$tarball.part" "$tarball"
  fi

  local actual
  actual="$(sha256_of "$tarball")"
  if [ "$actual" != "$EMBEDDED_SHA256" ]; then
    die "SHA-256 mismatch for $tarball (expected $EMBEDDED_SHA256, got $actual); refusing to unpack"
  fi
  log "embedded package integrity verified ($EMBEDDED_SHA256)"

  mkdir -p "$download_dir/unpacked"
  tar -xzf "$tarball" -C "$download_dir/unpacked" || die "failed to unpack the embedded package"

  PG_BIN="$download_dir/unpacked/package/native/bin"
  [ -d "$PG_BIN" ] || die "embedded package has no expected binary directory: package/native/bin"
  for binary in initdb pg_ctl postgres; do
    [ -f "$PG_BIN/$binary" ] && [ ! -L "$PG_BIN/$binary" ] && [ -x "$PG_BIN/$binary" ] ||
      die "embedded package is missing executable native/bin/$binary"
  done
  PG_SOURCE="embedded $EMBEDDED_PACKAGE@$EMBEDDED_VERSION"
}

if ! resolve_host_postgres; then
  prepare_embedded_postgres
fi

PG_VERSION="$("$PG_BIN/postgres" --version | awk '{print $3}')"
PG_MAJOR="${PG_VERSION%%.*}"
[ -n "$PG_MAJOR" ] || die "could not determine the PostgreSQL version"
[ "$PG_MAJOR" -ge "$MINIMUM_PG_MAJOR" ] ||
  die "PostgreSQL $PG_VERSION is too old; >= $MINIMUM_PG_MAJOR is required"
log "PostgreSQL $PG_VERSION ($PG_SOURCE)"

# --- Install dependencies before any listener starts ----------------------

log "installing Node dependencies (npm ci)"
(
  cd "$SERVICE_DIR"
  npm ci --no-audit --no-fund
)

log "running service checks (npm run check)"
(
  cd "$SERVICE_DIR"
  npm run check
)

log "syncing the Python environment (uv sync --locked)"
(
  cd "$REPO_ROOT"
  uv sync --locked
)

# --- Start a fresh disposable cluster -------------------------------------

readonly DATA_DIR="$WORK/data"
readonly SOCKET_DIR="$WORK/socket"
mkdir -p "$DATA_DIR" "$SOCKET_DIR"
chmod 700 "$WORK" "$DATA_DIR" "$SOCKET_DIR"

log "initialising a disposable cluster"
"$PG_BIN/initdb" -D "$DATA_DIR" -U "$FIXTURE_USER" -A trust --no-locale -E UTF8 \
  >"$WORK/initdb.log" 2>&1 || {
  cat "$WORK/initdb.log" >&2
  die "initdb failed"
}

# Unix-socket only: no TCP listener, and the socket lives in a 0700 directory
# that only this process can reach.
{
  printf "listen_addresses = ''\n"
  printf "unix_socket_directories = '%s'\n" "$SOCKET_DIR"
  printf "port = 5432\n"
} >>"$DATA_DIR/postgresql.auto.conf"

log "starting the disposable cluster (unix socket only)"
"$PG_BIN/pg_ctl" -D "$DATA_DIR" -l "$WORK/postgres.log" -w -t 60 start || {
  cat "$WORK/postgres.log" >&2
  die "pg_ctl start failed"
}

SOCKET_ENC="$(node -e 'process.stdout.write(encodeURIComponent(process.argv[1]))' "$SOCKET_DIR")"
FIXTURE_URL="postgresql://${FIXTURE_USER}@localhost:5432/${FIXTURE_DB}?host=${SOCKET_ENC}"

log "creating database $FIXTURE_DB"
(
  cd "$SERVICE_DIR"
  node --input-type=module - "$PWD" "$SOCKET_DIR" "$FIXTURE_USER" "$FIXTURE_DB" <<'NODE'
import { createRequire } from "node:module";
import path from "node:path";

const [serviceDir, socketDir, user, database] = process.argv.slice(2);
const require = createRequire(path.join(serviceDir, "package.json"));
const { Client } = require("pg");
const admin = new Client({
  connectionString: `postgresql://${user}@localhost:5432/postgres?host=${encodeURIComponent(socketDir)}`,
});
await admin.connect();
try {
  await admin.query(`CREATE DATABASE "${database.replaceAll('"', '""')}"`);
} finally {
  await admin.end();
}
NODE
)

log "applying the committed Prisma migrations"
(
  cd "$SERVICE_DIR"
  DATABASE_URL="$FIXTURE_URL" ./node_modules/.bin/prisma migrate deploy
)

# --- Run the checks against the fixture ------------------------------------

log "running Node service tests against the fixture"
(
  cd "$SERVICE_DIR"
  YANTRA_FIXTURE_POSTGRES_URL="$FIXTURE_URL" npm test
)

log "running Python transition/checkpoint parity against the fixture"
(
  cd "$REPO_ROOT"
  YANTRA_FIXTURE_POSTGRES_URL="$FIXTURE_URL" \
  YANTRA_REQUIRE_LIVE_PG=1 \
  uv run pytest "$PARITY_TEST" -q -p no:cacheprovider
)

log "running Python distributed-store parity against the fixture"
(
  cd "$REPO_ROOT"
  YANTRA_FIXTURE_POSTGRES_URL="$FIXTURE_URL" \
  YANTRA_REQUIRE_LIVE_PG=1 \
  uv run pytest "$STORE_PARITY_TEST" -q -p no:cacheprovider
)

log "live PostgreSQL verification passed (PostgreSQL $PG_VERSION, $PG_SOURCE)"
