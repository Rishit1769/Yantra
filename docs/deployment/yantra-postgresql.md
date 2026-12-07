# YANTRA PostgreSQL Deployment Runbook

## Scope and status

This runbook deploys only the PostgreSQL database container. It does not deploy the YANTRA runtime, Prisma persistence service, Redis, or pgvector. The repository includes `compose.yaml`, `.env.example`, initialization SQL wrapper, and PostgreSQL-native backup/restore scripts. A deployment was completed on `staging-vm` on 2026-10-10; the verification report below records observed results and known limitations.

## Host access and inventory

Connect through the approved SSH path when reachable; do not put a password on a command line. Prefer an SSH key or an interactive prompt. First collect `uname -a`, `lsb_release -a`, `df -hT`, `free -h`, `lsblk -f`, `docker --version`, `docker compose version`, `docker ps -a`, and `docker volume ls`. Record existing services, mounts, disk availability, memory, Docker versions, and firewall/provider network rules. Stop if `yantra-postgres` or `yantra_postgres_data` already exists; inspect and obtain explicit approval before changing existing data.

If Docker is absent, use the official Docker Engine for Ubuntu instructions: <https://docs.docker.com/engine/install/ubuntu/>. Install only missing Engine/Compose components from Docker's official apt repository. Do not remove existing volumes or containers. Confirm Compose plugin availability and that Docker daemon is enabled/running only after reviewing impact on the host.

## Deploy

Copy these files preserving paths: `compose.yaml`, `.env.example`, `infra/postgres/init/10-create-application-role.sh`, `scripts/postgres-backup.sh`, and `scripts/postgres-restore.sh`. Then run from the deployment directory:

```sh
test ! -e yantra-postgres
docker ps -a --format '{{.Names}}' | awk '$0 == "yantra-postgres" { found=1 } END { exit found }'
docker volume ls --format '{{.Name}}' | awk '$0 == "yantra_postgres_data" { found=1 } END { exit found }'
cp .env.example .env
chmod 600 .env
```

Edit `.env` with unique randomly generated admin, migration, and runtime passwords using a protected editor. Do not use a password shared in chat, shell arguments, command-line flags, or committed files. `.gitignore` excludes `.env`. Verify the chosen port is unused and the host has sufficient free space/memory for PostgreSQL plus other services. Compose defaults to localhost port 55432, with 512 MiB memory and 0.5 CPU limits.

Validate and start only after the inventory shows no conflict:

```sh
docker compose config --quiet
docker compose pull postgres
docker compose up -d
docker compose ps
docker inspect --format '{{.State.Health.Status}}' yantra-postgres
docker port yantra-postgres
```

Pinned image is `postgres:16.13-bookworm` with its OCI manifest-list SHA-256 digest in `compose.yaml`, not `latest`. Update only through a reviewed patch/upgrade plan and backup. Confirm `docker port` reports `127.0.0.1:55432` (or the configured localhost port), not a wildcard/public interface. Confirm host firewall/cloud rules do not expose the configured port. The published port is loopback-only; a future Compose-hosted Prisma service can use the private `yantra_db` network instead.

Authenticated checks without printing secrets:

```sh
docker compose exec -T postgres pg_isready -U "$POSTGRES_ADMIN_USER" -d "$YANTRA_DB"
docker compose exec -T postgres psql -U "$POSTGRES_ADMIN_USER" -d "$YANTRA_DB" -Atc 'SELECT current_database(), version()'
docker compose exec -T postgres psql -U "$POSTGRES_ADMIN_USER" -d "$YANTRA_DB" -Atc "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname IN ('$YANTRA_MIGRATOR_USER', '$YANTRA_APP_USER')"
```

Do not use `set -x`, print environment values, or place passwords in command arguments. Verify migration and application role access with `psql` inside container, prompting securely; a safe automated verifier should use a protected `PGPASSFILE` with mode 0600 or a secret manager, never `PGPASSWORD` in shell tracing. Test `SELECT 1`, `current_user`, and `current_database()`. Confirm both roles have `rolsuper=false`; only the migration role owns the database/schema. Never use `docker compose down -v`.

## Persistence verification

Record the named volume mount from `docker inspect`. To prove persistence safely, create a uniquely named marker table/row in the YANTRA database as the application role, then recreate only the container (`docker compose up -d --force-recreate postgres`) after confirming the volume mapping and that no migration/update is in progress. Verify the marker remains and remove only that test marker. Do not delete the volume. Container recreation is not an upgrade and must not change the volume.

## Prisma connection and recovery

The standalone Python host supports SQLite and in-memory storage. PostgreSQL is owned by the optional TypeScript persistence service. The root Compose `.env` configures the database container. The persistence service and Prisma CLI both read `DATABASE_URL` from their process environments. Supply the `yantra_app` URL to the service and the `yantra_migrator` URL as `DATABASE_URL` only in the controlled migration job. Store the two URLs separately and percent-encode the username and password components individually. Keep `yantra_admin` for database administration.

On the staging host, use `127.0.0.1:5433` for the recovered instance. A container attached to `yantra_db` uses `yantra-postgres:5432`. A service on another machine needs a loopback SSH forward or other approved private route. Its URL must use the local forward's actual port. The repository's local Compose default remains `55432`.

An empty `public` schema is consistent with the database-only deployment recorded below. Check `public._prisma_migrations` and inventory application relations before deciding whether migration is required. Review the committed migration set, back up the staging database and validate the migrations on an isolated fixture before running `prisma migrate deploy` as `yantra_migrator`. The local SQLite databases are outside this recovery procedure.

The bootstrap default grants also apply to the Prisma migration ledger. After deploying the schema and before starting the service, run the following as `yantra_migrator` using the standard role names:

```sql
REVOKE ALL PRIVILEGES ON TABLE public._prisma_migrations FROM yantra_app;
```

Verify over TCP that the runtime role can perform the required application operations and is denied schema creation and migration ledger access. Verify the migration role separately and keep the two credentials in separate process environments.

## Backups and restore drills

Run `scripts/postgres-backup.sh` daily via a protected scheduler. It uses `pg_dump --format=custom --no-owner --no-acl`, stores under `backups/`, applies 14-day local retention, and sets restrictive directory/file modes. Local backups on the same disk do not protect against disk/server loss. Copy encrypted backups off-host to access-controlled storage with a separately selected retention policy (suggested starting policy: 14 daily, 8 weekly, 12 monthly; confirm applicable privacy/legal needs). Restrict access and test backup integrity.

Restore with `scripts/postgres-restore.sh <dump-file>` only after confirming the target is a disposable restore-test database or an approved recovery target. Script demands typing `RESTORE`. Prefer a separate instance with the same PostgreSQL major version, then run schema/application integrity checks. Record timestamp, dump checksum, source server/image version, target version, restore duration/result, and validation result. A backup is not verified until this restore drill succeeds. A major-version upgrade requires separate compatibility testing; use matching `pg_dump`/`pg_restore` major where practical and review official PostgreSQL upgrade guidance.

## Report template

Record Docker Engine/Compose versions, host OS/kernel, PostgreSQL image digest and server version, health, authenticated admin/app-role checks, database existence, volume name/mount, persistence-marker test, published address/firewall review, disk/memory before and after, backup file/checksum, restore test status, and any changed services. Redact secrets. Unknown/unperformed checks must be marked **Not verified**, not passed.

## Deployment verification report (2026-10-10)

- Host: `staging-vm`, Ubuntu 26.04 LTS, kernel `7.0.0-38-generic`.
- Existing Docker Engine 29.1.3 and Compose v5.4.0 were used; no software packages were installed.
- YANTRA container: PostgreSQL 16.13 Bookworm, pinned by OCI manifest-list digest in Compose; healthy after startup/recreation; restart policy `unless-stopped`.
- Bind: `127.0.0.1:55432 -> 5432/tcp` only for `yantra-postgres`.
- Storage: named volume `yantra_postgres_data` mounted at `/var/lib/postgresql/data`; no existing volume was reused or removed.
- Database `yantra` exists. Runtime role authenticated over TCP/SCRAM, can connect and use `public`, has DML access to the migration-created probe table, is not a superuser, and cannot create schema objects. The separate migration role is non-superuser and owns the database.
- Persistence: a temporary marker survived `docker compose up -d --force-recreate postgres`; the test table was then removed.
- Backup/restore: created a custom-format PostgreSQL dump and restored it successfully into a temporary validation database; marker data matched. The temporary validation database was removed. A sample backup remains in the host's ignored `backups/` directory. This verifies one restore test, not an ongoing backup service.
- Resources: root filesystem reported 6.4 GiB free before pull and 5.8 GiB immediately after pull (88% used); container is limited to 512 MiB and 0.5 CPU. Continue monitoring disk and memory; database growth is not quota-limited.
- Existing services: the deployed YANTRA database is separate. No existing containers or volumes were intentionally modified or removed.
- **Security finding:** pre-existing container `prometheus-postgres` remains published on `0.0.0.0:5432` and `[::]:5432`. It was not changed to avoid disrupting another service. This deployment confirms only that the new YANTRA container is loopback-bound; it does not establish that the host has no publicly reachable PostgreSQL service. Review firewall/cloud exposure and remediate the pre-existing binding in a separately approved change.
- Not configured: scheduled backups, encrypted off-host backup replication, restore drill automation, firewall changes, or an automated capacity alert. The provided backup script and retention behavior require an operator scheduler and off-host policy.
- Credentials: generated randomly on the host and stored only in `/home/rishit/yantra-postgres/.env` with mode `0600`; values are intentionally not reported. Rotate the SSH password shared in the conversation and prefer key-based SSH.

## Recovery verification (2026-12-07)

- SSH to `rishit@staging-vm` succeeded with host verification enabled. PostgreSQL 16.13 Bookworm was healthy on the original `yantra_postgres_data` volume and `yantra_db` network. The listener published only `127.0.0.1:5433`, with restart policy `unless-stopped` and Docker log rotation at three 10 MB files. Server logs recorded completed crash recovery.
- A loopback SSH forward from MacBook port `15433` returned a PostgreSQL SCRAM-SHA-256 challenge. The original credentials were absent from the inspected deployment directory, container configuration, and local YANTRA configuration. Password authentication and service configuration remain pending an approved credential source or rotation. Use a running SSH forward for a remote runtime URL and port `5433` for an on-host runtime URL.
- The staging database was owned by `yantra_migrator` and had zero public tables and no Prisma ledger. The runtime role had neither database nor public-schema CREATE privileges. Both non-admin roles had no superuser, role-creation, database-creation, replication, or bypass-RLS attributes. `yantra_app` had TEMP access through effective database grants.
- Logical database and roles backups are in `/home/rishit/yantra-logical-backups/recovery-LYvqUANt`. The directory is mode `0700` and `yantra.dump`, `roles.sql` and `SHA256SUMS` are mode `0600`. Both checksums passed. The dump inventory was readable and both backups restored successfully in a disposable, network-isolated container using the staging image. The roles backup contains sensitive authentication material. The original physical backups were preserved.
- The three committed migration SQL files applied in order as the migration owner on the exact staging image. This SQL-only trial created 27 application tables, 91 indexes and 53 constraints. Prisma's deployment job adds its ledger table and primary key, giving the 28 total tables, 92 indexes and 54 constraints previously observed with `prisma migrate deploy`.
- The current working-tree service requires the untracked fourth migration for confirmed execution evidence. Its recorder writes `execution_evidence` and its successful settlement path reads it. Keep staging migration and service deployment paused until the service revision and its migration chain are approved together.
- The host had four CPUs, 2.2 GiB available memory, and 8.6 GiB free disk at 82% usage. PostgreSQL used about 50 MiB of its 768 MiB container limit. No YANTRA user cron entry or named system timer was observed. Schedule the existing protected backup procedure once the deployment identity and scheduler scope are established.

No staging schema, role grants or service units changed during this recovery verification. A future rollback of a failed deployment should stop the persistence service and preserve the original volume. Verify the selected backup in isolation before any separately authorized staging restore.

## Staging credential rotation and backup schedule

On 2026-12-07, no active consumers were found for the three YANTRA database roles. Each role received an independent 256-bit password stored with SCRAM-SHA-256. The published staging TCP listener accepted all three new credentials and rejected a wrong password for each role. The MacBook authenticated as `yantra_app` through its loopback SSH forward.

Staging stores the Compose settings in `/home/rishit/yantra-postgres/.env` and the separate runtime and migration URLs in `.env.runtime` and `.env.migration` in the same directory. Each file is mode `0600`. The MacBook uses the ignored `infra/persistence-service/.env.staging` runtime file with local port `15433`. No service uses the administrative role.

The post-rotation database and roles backups are in `/home/rishit/yantra-logical-backups/predeploy-cbLCfjOw`. Both SHA-256 checks passed, and both backups restored successfully on the exact PostgreSQL 16.13 image in isolation. The earlier logical and physical recovery backups remain separate.

The `rishit` crontab runs `/home/rishit/yantra-postgres/bin/postgres-backup-staging.sh` daily at 03:25 server time. The script uses a lock, logs failures to syslog under `yantra-postgres-backup`, verifies the archive inventory and SHA-256, and retains seven daily and four ISO-weekly copies under `/home/rishit/yantra-logical-backups/scheduled`. Retention applies only inside that managed directory. The scheduled database dump uses the migration role over the local container socket to preserve ownership and grants.

To rehearse a restore, verify the chosen directory with `sha256sum -c SHA256SUMS`, check the archive with `pg_restore --list yantra.dump`, then restore to an isolated matching PostgreSQL instance with the required roles provisioned. Use the separate protected pre-deployment role export only when restoring roles is necessary. Same-machine backups do not protect against total disk or server failure.

### Four-migration deployment gate

Prisma fresh deployment and a three-to-four migration upgrade succeeded on the exact staging image. The upgrade preserved a seeded application record. All four ledger checksums matched the SQL files, with 28 application tables plus the ledger, 95 indexes, and 56 constraints. A concurrent settlement regression exposed PostgreSQL serialization failures wrapped as Prisma raw-query errors. Mapping those failures to the existing retry path restored the expected conflict response in the live suite.

Staging schema deployment remains paused. The candidate's runtime grants allow update and delete on evidence that the recorder contract treats as write-once. The repository also lacks a production host caller that verifies evidence, a Python settlement operation, and a configured staging workload verifier. Fixture identities and evidence insertion do not establish those runtime guarantees. Approve the recorder authority and workload authentication before deploying the matching service revision and migration chain.
