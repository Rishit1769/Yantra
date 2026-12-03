# SQLite Backup and Restore

Status: implemented and tested. `backup_database` is wired into the adapter's
migration path as the mandatory pre-migration snapshot; restore is still a
standalone primitive with no lifecycle wiring.

This module implements the backup and restore requirements of the approved
specification (dream_build.md §12.7, §12.7.1 and §12.8): a verified backup
before migrations, `integrity_check` and `foreign_key_check` on restore,
quarantine-before-availability, and a truthful statement that a restored
snapshot is not a reconciled store.

The SQLite adapter (`yantra.storage.sqlite`) calls `backup_database` from inside
its migration transaction, exactly once, before it upgrades an older ledger
(see [sqlite-storage.md](sqlite-storage.md#pre-migration-snapshot)). Restore
wiring, scheduling, rotation, encryption and retention remain separate units.

## Public surface

```python
from yantra.storage.sqlite_backup import (
    backup_database,
    restore_database,
    verify_snapshot,
)

# Consistent snapshot of a possibly open database; destination must not exist.
report = backup_database(database_path, backup_path)

# Offline validation only; no files are created or modified.
report = verify_snapshot(backup_path, expected_schema_version=2)

# Restore onto a fresh path; the destination is published only if valid.
report = restore_database(backup_path, restored_path)
```

The functions are blocking (SQLite calls and file I/O). Host code should call
them through `asyncio.to_thread`, as the tests do; no SQLite call belongs on
the event loop.

`verify_snapshot` accepts a snapshot one ledger version behind the adapter
(for example a v1 backup taken before migration 2) and rejects a snapshot whose
ledger contains an unknown, newer, gapped or checksum-mismatched version.
`expected_schema_version` lets a caller require an exact version.

Reports:

| Type | Fields |
|---|---|
| `SQLiteSnapshotReport` | `path`, `schema_version`, `integrity_check`, `foreign_key_violations`, `session_count`, `run_count`, `message_count`, `event_count`, `size_bytes`, `sha256` |
| `SQLiteBackupReport` | `source`, `destination`, `snapshot`, `created_at` |
| `SQLiteRestoreReport` | `backup`, `destination`, `snapshot`, `restored_at`, `requires_effect_reconciliation` |

`SQLiteSnapshotReport.ok` is true only for `integrity_check` reporting exactly
`ok` and zero foreign-key violations. `SQLiteRestoreReport.requires_effect_reconciliation`
is always true; there is no way to obtain a restore report that claims the
store is reconciled.

## Snapshot consistency

Backups use the standard SQLite backup API (`sqlite3.Connection.backup`) from a
read-only connection to the live source. The API copies every committed page,
including committed frames still in the write-ahead log, and restarts the copy
if the source is written while a multi-step copy is in progress. The module
never copies `-wal` or `-shm` files and never opens the source for writing.

The staged copy is then switched to a rollback journal
(`PRAGMA journal_mode = DELETE`), which checkpoints it and makes the snapshot a
single self-contained file. Publication requires that no `-wal`/`-shm` sidecar
remains beside the staged file.

For a live adapter the source file identity (device and inode) is recorded
before the copy and checked again afterwards, so a database replaced underneath
the backup fails closed instead of producing a snapshot of the wrong file.

## Validation

Every produced or restored snapshot passes the same offline validation in a
read-only connection:

1. `PRAGMA integrity_check` must return exactly `ok` (not `quick_check`).
2. `PRAGMA foreign_key_check` must return no rows.
3. The migration ledger must be non-empty, contiguous from version 1, use a
   known version and match the immutable checksum of each applied migration.
4. The tables required by the recorded ledger version must exist, and tables
   introduced by later migrations must be absent, so a ledger that was edited
   down to look like an older schema is rejected.
5. Message ordinals must be contiguous per session from 1, run event sequences
   must be contiguous per run from 1, and event ordinals must increase with the
   run sequence (no reordered rows).
6. Every stored payload is decoded with the canonical readers and must match
   its identity columns: session ID and creation time, message ID, and event
   ID, session ID, run ID and sequence.

Validation is linear in database size and runs while the snapshot is offline
(`query_only` read-only connection), so it is not suitable on the event loop or
inside a write transaction.

Integrity, foreign-key, ledger, ordering and identity failures raise
`SQLiteBackupVerificationError`. A source that is missing, not a regular file,
not readable, or changes identity during the copy raises
`SQLiteBackupSourceError`.

## Restore procedure and publication

Restore is offline and takes a fresh destination path:

1. Validate the backup file; nothing is written if it fails.
2. Create a uniquely named hidden staging file beside the destination
   (`.yantra-sqlite-backup-*`, owner-only permissions).
3. Copy through the SQLite backup API, switch the copy to a rollback journal
   and check that no sidecar remains.
4. `fsync` the staged file, then run the full validation again on the staged
   copy and require its version and row counts to equal the validated backup.
5. Publish with a hard link, which fails instead of replacing an existing
   destination, then `fsync` the destination directory.

Filesystems without hard-link support fail closed: the module will not fall
back to a rename that could replace a file created concurrently. On any failure
before publication, the staging file and any sidecars are removed, so the
destination either does not exist or is a fully validated snapshot.

Existing destinations are never overwritten, including symlinks and broken
symlinks. Rotation must choose a new name. Restore targets must be on a
directory that exists and is not group- or world-writable on POSIX; the database file is
created with mode `0600`.

## Pre-migration snapshot (adapter integration)

When `SQLiteStorage.open` finds an existing database whose migration ledger is
older than the adapter, it takes one snapshot before the first migration
statement:

* the migration writer already holds the exclusive write transaction, so no
  other connection can commit and the copy is the committed pre-migration
  state; WAL uses `BEGIN EXCLUSIVE`, the rollback-journal fallback uses `BEGIN
  IMMEDIATE` because `EXCLUSIVE` would also block the snapshot reader;
* the destination is a fresh sibling named
  `<database>.pre-migration-v<from>-<UTC timestamp>-<random>.bak`, validated
  with `expected_schema_version` set to the version being migrated from;
* a snapshot that cannot be written, validated or published aborts the open
  before the migration runs; the old ledger, tables and rows remain readable
  and no runtime writer starts;
* a fresh database and an already current ledger produce no snapshot.

## Restore is not reconciliation

A validated restore proves that the database file is internally consistent. It
does not prove that the store may resume work:

* external effects committed after the backup are unknown;
* revocation and deletion tombstones written after the backup are missing;
* leases, claims and in-flight dispatches from before the backup may be stale;
* a restored snapshot may reference artifact bytes that are absent.

The lifecycle code must restore into quarantine, merge retained tombstones and
post-backup effect evidence, invalidate old claims and reconcile unresolved or
possibly completed effects before resumption, as required by §12.8. If newer
evidence is unavailable, no write may be replayed; the snapshot stays
quarantined until reconciliation is possible. The report's
`requires_effect_reconciliation` flag exists so this cannot be forgotten
silently.

### Durable restore quarantine

`restore_database` writes a one-row `yantra_restore_quarantine` marker into the
staged copy, after comparing it with the trusted backup and before publishing.
It records a format version, the backup's SHA-256, the backup's ledger version
and an integrity digest. It holds no paths, payloads or credentials, and the
migration ledger and its checksums are unchanged.

* `SQLiteStorage.open` and `LocalHost.open` refuse a marked file with
  `SQLiteQuarantinedError` before any writer, migration or reserve admission. A
  malformed or uninspectable marker raises `SQLiteInitializationError`.
* `verify_snapshot` and `backup_database` still read a marked file, and report
  it through `SQLiteSnapshotReport.quarantine`. Restoring a backup of a marked
  file keeps the original marker.
* There is no unquarantine operation. A restored store therefore cannot be
  resumed until authorized reconciliation is implemented.
* The marker is cooperative state, not tamper protection: anyone who can rewrite
  the database file can remove it.

## Error taxonomy

| Error | Meaning |
|---|---|
| `SQLiteBackupError` | base class for backup/restore failures |
| `SQLiteBackupSourceError` | source or snapshot missing, not a regular file, unreadable or replaced during the copy |
| `SQLiteBackupDestinationError` | destination exists, is a symlink, or the directory/filesystem cannot publish atomically |
| `SQLiteBackupVerificationError` | integrity check, foreign-key check, ledger, table set, ordering or payload identity failed |

Messages contain no SQL text, payloads, credentials or absolute host paths.

## Platform and filesystem limits

* Verified on macOS (APFS) only, with CPython 3.12.15 and SQLite 3.53.1.
* Windows is not verified in this repository. Hard-link publication, directory
  `fsync`, read-only WAL access and `st_ino` identity are capability-dependent
  and fail closed rather than being simulated. No Windows parity is claimed.
* Read-only access to a WAL database requires that the `-shm` file exists (a
  live adapter or a cleanly closed database provides this). A crashed database
  with a `-wal` but no `-shm` cannot be backed up read-only; the caller must
  recover it first.
* Linux shares the stdlib code path but has no dedicated run here.
* The snapshot is a plain, unencrypted SQLite file. Backup encryption and
  credential handling are separate concerns (FileVault/BitLocker or a tested
  encrypted backend remain host responsibilities).
* Network filesystems and shared-volume behavior are not tested; the adapter's
  own locking probe is the authority for whether a database location is
  acceptable.

## Verification in this repository

`tests/unit/test_v1_sqlite_backup.py` covers:

* a snapshot taken while the adapter holds uncheckpointed WAL frames, then
  restored and read back with identical session identity, message order and
  per-run event order;
* committed `integrity_check`/`foreign_key_check` evidence and the reported
  ledger version;
* a corrupt snapshot rejected before any destination is created;
* a snapshot with an injected orphan row rejected by `foreign_key_check`;
* a non-contiguous event sequence, a checksum-mismatched ledger and a ledger
  downgraded while newer tables remain, all rejected;
* an exact `expected_schema_version` requirement;
* existing, symlinked and group- or world-writable-directory destinations refused
  without modifying the target;
* a missing, directory or in-memory source refused;
* a v1 pre-migration snapshot verified and restored, then refused by the
  adapter and left unmigrated;
* quarantine refusal across repeated opens, with URI metacharacters in the path,
  across a second backup and restore, and with a tampered marker;
* no staging file or journal sidecar left behind after success or failure;
* the adapter's own migration gate
  (`tests/unit/test_v1_sqlite_migration_backup.py`): one verified sibling
  snapshot before a v1→v3 upgrade (or any older ledger), a corrupted snapshot
  aborting the upgrade with the old ledger still readable, no snapshot for a
  fresh or current database, concurrent opens serializing to one snapshot, and
  the rollback-journal path.

The tests use only temporary local files under `tmp_path`. No production
database, backup or credential is touched.

## Remaining work

* lifecycle wiring beyond the pre-migration snapshot: restore rehearsal and
  authorized release from quarantine;
* backup rotation, scheduling, retention and expiry, with an explicit
  limitation statement for expired backups;
* snapshot encryption and key management;
* artifact manifest and hash references alongside the database snapshot;
* tombstone and post-backup effect merging, claim invalidation and effect
  reconciliation before resumption;
* dedicated Windows and Linux verification.

Backup copying has a 30-second watchdog between SQLite page batches. Publication rejects an existing database or journal sidecar at the destination. Restore requires a self-contained snapshot and checks that its source digest stays unchanged during copying.
