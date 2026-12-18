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
* There is no unquarantine switch and no configuration flag. Only the explicit
  host-authorized release described below retires the marker, and it does so
  only inside one protected writer transaction over a fully reconciled file.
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
construct them. Verified backup rotation and host construction of those sources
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
resumed. Authorized release is a separate, explicitly attested transaction (see
below) and is not implied by an empty `outstanding` report.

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
authorized release is now implemented as the separately attested transaction
described above; artifact-manifest reconciliation and physical cleanup remain
open. A run created entirely after the backup is
reconciled only from the typed retained record the host attests: the merge can
fence its claims and keep its effects outstanding, but it cannot prove the run's
session or task metadata, which the restored file does not contain. Nothing
creates those rows, and ordinary opens keep refusing the file.

### Retained-memory reconciliation

`src/yantra/storage/sqlite_restore_memory.py` is the private seam that re-applies
the host's current retained-memory tombstone ledger and scope epoch to a
quarantined restore before memory may ever be served. It is not a release
operation: the quarantine marker is untouched, `keyword_search` stays `false`,
and ordinary `SQLiteStorage.open` keeps refusing the file.

* One reconciliation addresses one exact owner/tenant `MemoryRestoreScope`.
  The host supplies a complete bounded `RetainedMemoryEvidence` bundle (provenance,
  current epoch, record tombstones with exact id/time/reason/evidence/source
  epoch, generation time and expiry) and a host-owned `RestoreMemoryAuthority`.
  The authority attests the exact `canonical_retained_memory_evidence_digest`
  for that exact quarantine marker and scope; an absent authority, negative
  verdict, exception or any echoed mismatch is refused, and a malformed
  attestation is rejected without exposing callback data or chained errors. The
  clock is sampled after `BEGIN IMMEDIATE` is held, the durable quarantine
  marker, memory schema and evidence freshness are validated before the
  authority is consulted, and the clock is sampled again after attestation: a
  regressed clock or an expiry crossed during attestation is refused before any
  mutation.
* Fields are validated locally before any write: at most
  `MAX_RESTORE_MEMORY_TOMBSTONES` (4096) tombstones, unique memory ids,
  UTC instants, the writer's bounded reason and evidence-digest forms, no
  tombstone source epoch beyond the current scope epoch, no tombstone newer than
  its evidence generation time, and non-future, unexpired evidence. A restored
  ledger over the same bound is refused.
* The durable quarantine marker is re-read and must equal the supplied marker,
  the frozen migration-5 memory tables must exist, and the scope must already be
  present in the restored snapshot. Persisted tombstone identifiers must be in
  canonical UUID form and unique after normalization; duplicate or malformed
  rows are refused rather than collapsed in a map. Restored `memory_tombstone`
  rows must be an exact subset of the incoming evidence; the incoming evidence
  must also retain every previously merged tombstone exactly. A restored scope
  epoch higher than the attested current epoch is refused as a regression. When
  a restored scope has records but no `memory_epoch` row, the first merge writes
  the explicit row, including epoch zero, so an empty attested ledger is
  exactly replayable.
* Inside the same transaction, missing tombstones are inserted; each revived
  active record is marked `tombstoned` with the host tombstone's time and reason,
  its embedding references are cleared and its restored keyword and content rows
  are deleted; an already tombstoned skeleton keeps its stronger existing time
  and reason while stray embedding references are cleared; and `memory_epoch`
  advances monotonically to the attested current epoch. Only the named scope is
  touched.
* Durable replay evidence is recorded in `yantra_restore_memory_merge` and
  `yantra_restore_memory_tombstone`. An identical replay writes nothing
  (`changed = false`) only after the stored and applied ledgers are proven equal
  to the attested ledger and every attested deletion is verified still enforced
  on the live record, embeddings, content and keyword rows in the same
  transaction; ledger or enforcement drift is refused and preserves quarantine.
  Newer evidence may add tombstones but can never withdraw or contradict an
  already merged one.
* A refusal, exception or mid-transaction failure rolls the whole transaction
  back, leaving the quarantined file unchanged. This seam contacts no provider,
  removes no physical backup and cannot make a store serve memory. Authorized
  release now requires this exact memory proof before retiring quarantine for a
  memory-bearing restore (see below); the merge still never removes the marker.

## Authorized release from quarantine

`src/yantra/storage/sqlite_restore_release.py` is the only seam that retires the
marker. It runs after reconciliation and requires an explicit host decision; a
path, a reconciliation report or a boolean is never enough.

* `inspect_restore_release_state` reads the quarantined file read-only and
  returns `RestoreReleaseState`: the exact marker, the exact snapshot inventory,
  the exact run ids, the applied artifact-deletion ids, the generic revocation
  tokens, the effects still pending, and a canonical `digest` over every durable
  merge, invalidation, disposition, tombstone and artifact-deletion row.
* The host returns a `RestoreReleaseAttestation` from a
  `RestoreReleaseAuthority`. The verdict must echo the exact state digest,
  marker digest, provenance, inventory digest, run set and artifact-id set, and
  must name the complete set of generic revocations an existing consumer can
  prove it enforces. It also carries `valid_until`. An absent authority, a
  negative verdict, an exception, an expired verdict or any echoed mismatch is
  refused, including a revocation the host cannot prove is enforced.
* Inside one `BEGIN IMMEDIATE` transaction the marker, inventory and whole
  durable ledger are re-read and must still match the attested state digest.
  Every snapshot run must have a merge row bound to the same marker; every
  unresolved attempt must have its exact durable invalidation; every
  invalidation must be resolved; every effect disposition must be final with
  zero unresolved attempts; a snapshot run with no effect attempts still needs
  its merge row; every later-only scope must have at least one resolved
  invalidation, must be absent from `sessions`/`runs`, and must have no
  disposition for an effect its claims do not name; no orphan ledger row may
  exist without a merge record.
* Every applied artifact deletion is re-proved against the live
  `artifact_metadata` row: same owner, tenant, id, resulting version, digest,
  normalized reference, immutable evidence digest, tombstone time and reason.
  A row that was reactivated or altered refuses the release.
* Retained-memory state is detected in bounded queries across every primary
  memory table (`memory_record`, `memory_content`, `memory_keyword`,
  `memory_tombstone`, `memory_epoch`) and both durable memory reconciliation
  tables, never assuming an empty backup merely because the merge tables are
  absent. A snapshot with memory rows for more than one owner/tenant scope is
  refused; a single scope must match the authenticated owner/tenant. A
  genuinely memory-empty snapshot releases through the original path.
* A memory-bearing restore additionally requires the complete current
  `RetainedMemoryEvidence` bundle and a fresh host-owned `RestoreMemoryAuthority`
  verdict over its exact canonical bundle digest, quarantine marker and
  owner/tenant scope, called inside the held write transaction. The trusted
  ledger must equal the durable `yantra_restore_memory_merge` row, the restored
  `memory_tombstone` ledger, the applied `yantra_restore_memory_tombstone`
  ledger and the scope `memory_epoch`; every attested deletion must still be
  enforced on the live record, embeddings, content and keyword rows. Release is
  read-only for memory and never auto-merges a newer ledger. The release clock
  is sampled again after both authority callbacks and the memory evidence
  expiry and release verdict expiry are revalidated; a partial, stale, corrupt
  or foreign proof refuses and preserves quarantine.
* The exact durable memory state (scope, occupied tables, merge row, restored
  and applied tombstone ledgers and epoch) is part of the release state digest,
  so a memory change after inspection refuses the release.
* On success the transaction expires any still-live restored worker leases
  without resetting their fencing generations, inserts one
  `yantra_restore_release` audit row, and
  drops the `yantra_restore_quarantine` table. Only after that commit can
  ordinary `SQLiteStorage.open` succeed. A refusal, exception or crash before
  the commit rolls back: the marker stays readable, no release row exists and
  every reconciliation row survives.
* Claim invalidations are never deleted. `require_restore_claim_admissible`
  and `redeem_effect_claim` keep denying an old restored claim after the
  release and across every restart, so a released store cannot replay a
  redeemed or pre-restore claim.

The release is a local host act: it contacts no provider, dispatches no effect,
removes no artifact bytes and performs no cleanup. The host constructs the
authority, clock and retained records; this unit only revalidates the durable
store against them. A store with an effect still awaiting provider evidence or
review, a generic revocation whose enforcement cannot be proven, or an artifact
whose metadata no longer matches its deletion remains quarantined.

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

`tests/unit/test_v1_sqlite_restore_memory.py` covers the private retained-memory
reconciliation seam: an attested current tombstone removes revived restored
memory content/keyword rows and marks the record tombstoned while the quarantine
marker survives; exact replay is idempotent only while both ledgers and live
enforcement are unchanged, and refuses ledger, epoch, record, embedding, content
or keyword drift; an empty attested ledger at epoch zero writes the explicit
baseline epoch row and replays exactly; the clock is re-sampled after
attestation and refuses expiry crossed during attestation or a regressed clock;
the durable marker and freshness are validated before the authority is
consulted; malformed attestations and authority exceptions are refused without
leaking callback data or chained errors; duplicate or non-canonical persisted
identifiers are refused; and missing, stale, foreign, duplicate, malformed,
over-bound, regressing or failing evidence leaves the quarantined snapshot
unchanged (including rollback on an injected mid-transaction failure
and preservation of another owner/tenant scope).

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

The same file covers authorized release. A fully reconciled two-run restore
releases only after an attested state: the marker disappears, the release audit
row is durable, ordinary opens succeed on repeated restarts, and every restored
claim remains denied. Release refuses an absent, negative, raising, expired or
mismatched authority; a state digest from before the last ledger change; an
effect still `reconciling` or an effect whose disposition was removed; an
unknown effect row; a generic revocation the host cannot prove is enforced (and
accepts the same state once it can); an artifact-id set the host did not review
and an artifact whose metadata no longer matches its deletion; a later-only run
with no resolved invalidation; and a database that is not quarantined. Every
refusal leaves the marker readable, creates no release row and preserves the
claim invalidations.

## Remaining work

* lifecycle wiring beyond the pre-migration snapshot: restore rehearsal and
  host construction of the release authority, retained-evidence authority and
  clocks used by the reconciliation and release seams;
* backup rotation, scheduling, retention and expiry, with an explicit
  limitation statement for expired backups;
* snapshot encryption and key management;
* artifact manifest and hash references alongside the database snapshot;
* resumption policy after a release: release proves reconciliation and retires
  quarantine, but how a host chooses to resume runs, and how it re-provisions or
  retires later-only runs, remains host policy outside this seam; host wiring of
  the reconciliation authority, artifact-manifest merging and physical cleanup
  of revoked bytes remain open;
* later-only runs are reconciled as retained claims only: their session/task
  metadata does not exist in the restored file and this unit never fabricates
  it. Exact artifact deletions are applied from the whole-snapshot bundle;
* dedicated Windows and Linux verification.

Backup copying has a 30-second watchdog between SQLite page batches. Publication rejects an existing database or journal sidecar at the destination. Restore requires a self-contained snapshot and checks that its source digest stays unchanged during copying.
