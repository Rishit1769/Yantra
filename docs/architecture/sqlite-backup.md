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

### Retained-evidence merge

`src/yantra/storage/sqlite_restore_retained_evidence.py` implements the
reconciliation seam over a quarantined file. It is not a release operation: the
marker is never removed, and ordinary `SQLiteStorage.open` keeps refusing the
file before migration or writer admission.

One merge runs a single `BEGIN IMMEDIATE` transaction on the restored file and:

* opens the existing database in read-write mode without permitting creation
  and requires the protected destination directory used by restore;
* requires a host-owned `RestoreEvidenceAuthority`. The authority receives the
  canonical digest of the exact evidence bundle (scope, provenance, every
  outcome field including executor trust, every tombstone), the exact quarantine
  marker and the exact owner/tenant/run scope, and returns a
  `RetainedEvidenceAttestation` only when the host actually retained that bundle
  for that marker and scope. An absent authority, a `None` verdict, an exception
  or an attestation for a different bundle is refused, so a caller cannot
  manufacture a trusted confirmation by setting a boolean or supplying a
  well-formed SHA-256 string. `canonical_retained_evidence_digest` is public so a
  host can compute the same digest over its own retained records.
* samples the host clock after the write lock is held and refuses evidence
  generated, observed or revoked after it; expired evidence is refused.
* re-reads the durable quarantine marker and requires the caller's exact marker;
  requires the run to exist in the authenticated owner/tenant scope.
* requires every attempt the snapshot left unresolved to be covered by exactly
  one retained outcome keyed by the exact effect, attempt, invocation and claim
  digest. Missing, duplicate, contradictory or unclassifiable evidence refuses
  the merge and writes nothing.
* classifies each outcome conservatively: only trusted provider confirmation,
  trusted rejection, trusted pre-dispatch failure or a proven partial outcome is
  final. A bare provider acknowledgment, a dispatch-uncertain report or an
  untrusted rejection leaves the effect `reconciling`; an effect with any
  unresolved attempt is never recorded as `confirmed`.
* records a durable per-claim invalidation and applies only monotone tombstones,
  refusing an incoming set that would withdraw evidence already merged.

Ordinary claim redemption enforces the invalidation. `redeem_effect_claim`
re-reads `yantra_restore_claim_invalidation` inside its own write transaction
through `invalidated_restore_claim_digest` and denies the redemption with
`EffectJournalDenied`, so a worker that survived the restore cannot reuse an old
claim even after a restart. A store that was never restored has no such table
and is unaffected.

The authority/source and clock are host wiring; this unit does not choose or
construct them. Authorized release from quarantine and verified backup rotation
remain separate units.

### Whole-snapshot host reconciliation

`reconcile_restored_effect_evidence` is the host entry point above the per-run
merge. A per-run call can reconcile one run the caller names; it cannot show
that the rest of the restored file was considered. This entry point derives the
complete restore scope from the file and reconciles all of it in one writer
transaction.

* `inspect_restore_effect_inventory` reads the quarantined file read-only and
  reports every run that has an effect row, every effect id it knows, and every
  attempt still unresolved (with its exact invocation and claim digest). The
  inventory carries a canonical digest; inspection creates nothing.
* `RestoreReconciliationEvidence` must echo that inventory digest and answer the
  inventory run for run: one `RestoreRunReconciliationEvidence` per run, no
  duplicates, no foreign run, no missing run. A bundle assembled for a different
  or older snapshot, or for an incomplete view of this one, is refused.
* `RetainedPostBackupAttempt` covers work that happened after the snapshot was
  taken and therefore has no row inside it. Each is bound to its run, must be
  absent from the snapshot's attempt rows, and carries the same exact digests,
  executor trust and validity window as any other retained outcome. A
  post-backup attempt that is still potentially completed is recorded as
  `reconciling` and listed in `RestoreReconciliationReport.outstanding`; its
  claim is durably invalidated so nothing can replay it.
* `RetainedPostBackupRun` covers a run the host created entirely after the
  snapshot. Such a run has no session, run, task or effect row in the restored
  file, so its evidence cannot answer the snapshot inventory. The host declares
  the exact owner/tenant/run scope and the exact retained attempts instead, and
  the merge records only restore-ledger rows: one durable claim invalidation per
  attempt and one conservative disposition per effect. It never inserts a
  session, run, task or effect row, so the file stays a faithful copy of the
  backup. A later-only run must belong to the authenticated principal, be
  absent from the snapshot, be declared once, carry at least one attempt, and
  not reuse a snapshot effect id, an attempt key or a claim digest. Several
  distinct attempt sequences for one effect inside the same run are allowed;
  the same effect id in a different run is refused, as is a duplicate exact
  attempt. Because the snapshot inventory cannot see the restore ledger, a
  newer bundle that omits a previously merged later-only run is refused as an
  attempted withdrawal: the durable merge scopes are re-read under the writer
  lock before any mutation, so a re-merge cannot drop claims or make the
  outstanding report falsely empty. Any attempt still possibly completed
  leaves its effect `reconciling` and listed as outstanding. Generic tombstones
  declared on a later-only run are not merged here; exact artifact revocations
  go through the whole-snapshot bundle described below.
* `RestoreReconciliationAuthority` attests one exact
  `canonical_restore_reconciliation_digest` over the whole bundle and inventory.
  The verdict is sampled after the write lock is held. An absent authority, a
  negative verdict or an attestation for another bundle, marker, inventory or
  run set is refused.
* Every run's merge, plus any post-backup attempt rows, commits in a single
  `BEGIN IMMEDIATE` transaction. The file is re-inventoried under that lock and
  must still match the inventory the evidence answers, so a snapshot that
  changed between inspection and merge is refused. Any refusal rolls back to the
  unchanged quarantined file.

The report is a statement of what was recorded, not a release: the quarantine
marker is untouched, ordinary opens still fail closed, and an empty
`outstanding` tuple means reconciliation is complete, not that the store may be
resumed. Authorized release remains a separate unit.

### Retained artifact deletions

A generic digest tombstone cannot distinguish two owner-scoped artifact ids
that alias the same content, so the whole-snapshot bundle also accepts exact
`RetainedArtifactDeletion` proposals. Each names the owner, tenant, artifact
id, current version, content digest, normalized content reference and the
immutable evidence digest that covers the stored lineage, plus the tombstone
reason, time and optional expiry. The host constructs them from its retained
deletion record; the merge never derives an artifact id from a digest.

* The bundle's canonical digest covers every deletion field, so one
  whole-bundle attestation cannot be reused for a different deletion set.
  Deletions additionally require a host-owned
  `RestoreArtifactDeletionAuthority`. Its verdict must echo the exact bundle
  digest, marker, inventory and the complete sorted artifact-id set. An absent
  authority, a negative verdict or an attestation for another set is refused;
  effect reconciliation alone never authorizes a revocation.
* Every proposal must match one current `artifact_metadata` row exactly on
  owner, tenant, id, version, digest, content reference and immutable evidence
  digest. A missing or foreign artifact, a stale version or digest, a duplicate
  proposal, a future-dated or expired record and a malformed content reference
  are refused before any write.
* Deletion uses the established metadata compare-and-set: the exact row moves
  `active -> tombstoned` with `version + 1`, and normal retrieval denies it
  immediately. Only that artifact id is touched. Another artifact aliasing the
  same content digest stays active and readable, and no deletion is inferred
  from content or from a cross-reference.
* The durable `yantra_restore_artifact_deletion` ledger records the applied
  evidence. An identical replay is idempotent (`changed = false`); a bundle that
  withdraws or contradicts a previously applied deletion is refused. A row that
  is already tombstoned without a matching restore record is refused rather
  than silently accepted.
* Deletions are applied inside the same `BEGIN IMMEDIATE` transaction as the
  effect merges. A stale or foreign artifact proposal rolls back the effect
  ledger too, leaving the quarantined file unchanged.
* This is metadata revocation only. Physical bytes are not unlinked, no cleanup
  is scheduled here, no network call is made and the quarantine marker is never
  removed. Ordinary `SQLiteStorage.open` continues to fail closed.

Limits: completeness of the host's revocation/deletion record is attested by the
authority over the exact bundle; this seam cannot independently re-derive the
host's artifact store. Artifact-manifest reconciliation, physical cleanup and
authorized release remain open. A run created entirely after the backup is
reconciled only from the typed retained record the host attests: the merge can
fence its claims and keep its effects outstanding, but it cannot prove the run's
session or task metadata, which the restored file does not contain. Nothing
creates those rows, and ordinary opens keep refusing the file.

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

`tests/unit/test_v1_sqlite_restore_retained_evidence.py` covers the per-run
merge; `tests/unit/test_v1_sqlite_restore_host_reconciliation.py` covers the
whole-snapshot entry point: a read-only inventory of two runs, complete coverage
merging both in one transaction while the marker survives, idempotent replay of
identical evidence, and refusal (with no table created) for missing run
coverage, a foreign run, a stale inventory digest, a stale claim digest, an
unreadable revocation, a missing or negative host authority, a post-backup
attempt that contradicts the snapshot and a post-backup attempt that belongs to
another run. A post-backup-only attempt that is still potentially completed is
recorded as `reconciling`, listed as outstanding, and its claim is denied on
redemption. The same file covers a run created only after the backup: an
attested later-only run with an ambiguous attempt is recorded as `reconciling`,
listed as outstanding, has its exact claim fenced, leaves the session/run/effect
row counts unchanged and keeps the file quarantined; replay is idempotent; and
it refuses a later-only run from another owner, one duplicating a snapshot run,
one reusing a snapshot effect id or claim digest, a duplicate declaration, an
attempt-free declaration, and an attestation that echoes only the snapshot runs.
The later-only path also accepts several distinct attempt sequences for one
effect inside the same run while refusing the same effect in another run and a
duplicate exact attempt, and it refuses an otherwise valid attested bundle that
omits an already merged later-only run (proving the withdrawal refusal is atomic
and the outstanding report is unchanged). The same file covers exact retained
artifact deletions: an attested deletion tombstones only the named metadata row,
denies normal retrieval and keeps the quarantine marker; one content alias can
be deleted while a sibling with the same digest stays active; a stale version
rolls back the effect merge as well; a foreign owner, a missing artifact, a
duplicate proposal, a missing or mismatched artifact attestation are refused
without writes; identical evidence is idempotent; a later bundle cannot withdraw
an applied deletion; and an artifact already tombstoned without a restore record
is refused. `tests/unit/test_v1_artifact_metadata.py` covers the exact-digest
compare-and-set and the tombstoned-row read used by that path.

## Remaining work

* lifecycle wiring beyond the pre-migration snapshot: restore rehearsal and
  authorized release from quarantine, plus host construction of the retained
  evidence authority and clock used by the merge seam;
* backup rotation, scheduling, retention and expiry, with an explicit
  limitation statement for expired backups;
* snapshot encryption and key management;
* artifact manifest and hash references alongside the database snapshot;
* effect reconciliation and resumption after a merge: the merge records
  dispositions, invalidations and post-backup evidence across the whole restored
  snapshot, but nothing acts on them and nothing can resume the store;
  authorized release, artifact-manifest merging and host wiring of the
  reconciliation authority remain open;
* later-only runs are reconciled as retained claims only: their session/task
  metadata does not exist in the restored file and this unit never fabricates
  it, so how such a run is re-provisioned or retired remains host policy outside
  this seam. Exact artifact deletions are applied from the whole-snapshot
  bundle; physical cleanup of revoked bytes and artifact-manifest reconciliation
  remain open;
* dedicated Windows and Linux verification.

Backup copying has a 30-second watchdog between SQLite page batches. Publication rejects an existing database or journal sidecar at the destination. Restore requires a self-contained snapshot and checks that its source digest stays unchanged during copying.
