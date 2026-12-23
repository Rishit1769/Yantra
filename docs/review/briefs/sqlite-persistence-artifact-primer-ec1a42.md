Domain: sqlite-persistence
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
Initial scope: src/yantra/storage/sqlite.py, tests/unit/test_v1_sqlite_storage.py, docs/architecture/sqlite-storage.md
Use the approved task's acceptance checks and verify current state before implementation.

SQLiteStorage implements existing owner/tenant-bound session, message and ordered event methods. Writer and bounded readers own their connections. WAL/FULL/foreign-key and migration-ledger checks fail closed. Startup/close cancellation settles resources. Async writer and reader private helpers can integrate additive migrations and typed CAS next.


DiskReserve owns same-volume proof, pressure snapshots and guarded single release. Test tests/unit/test_v1_disk_reserve.py. Admission rechecks reserve file identity and allocated blocks and denies stale evidence. Unsupported statvfs or guarded allocation fails closed. Writer demand ledger, shutdown wiring and live Windows evidence remain separate.


Schema ledger v2 adds run state, checkpoint and receipt tables, preserving the exact v1 checksum. One writer transaction performs owner validation, idempotent replay, state CAS, next event and checkpoint. Tests run in tests/unit/test_v1_sqlite_transitions.py. Host wiring, verified backup/restore and effects remain separate.


sqlite_backup.py provides blocking verified backup/restore functions for private paths. Backup uses the SQLite API and includes WAL data, bounds copy retries, and rejects an existing destination or sidecar. Offline restore requires a self-contained source and reports reconciliation required. Test tests/unit/test_v1_sqlite_backup.py. Connect these primitives to writer migration and fenced restore separately.


The SQLite writer owns one connection and separate ordinary and 32-slot settlement lanes, each with its own semaphore and FIFO. At most 16 ordinary commands run between waiting critical commands. Only private _run_settlement can select critical work. It reserves queue capacity only. The disk reserve and effect writer integration are separate.


SQLite startup verifies filesystem writer exclusion before touching the ledger. An older ledger triggers a verified sibling snapshot under the migration writer lock before any DDL. WAL uses BEGIN EXCLUSIVE and rollback journal uses BEGIN IMMEDIATE to admit the separate read-only backup connection. Test tests/unit/test_v1_sqlite_migration_backup.py. Backup rotation and restore reconciliation remain open.


WAL on the real writer is explicitly configured and verified, with passive checkpoint triggered by physical length and pressure measured by logical pinned frames. Probe failure pauses ordinary work and recovers after a reliable probe. Reserved settlement bypasses pressure but does not prove available disk. Test tests/unit/test_v1_sqlite_wal_pressure.py. Disk reserve integration and reader expiry remain open.


SQLiteStorage.open accepts optional host-owned SQLiteReserveConfig. Writer measures disk demand on the actual volume; ordinary writes stop if the reserve cannot be proved and critical settlement may use measured full demand after one guarded release. Recreate and verify before ordinary admission. No reserve capacity implies no proven consequential durability. Test tests/unit/test_v1_sqlite_reserve_writer.py.


SQLite main migration v3 freezes the v6 effect-table DDL and preserves old hash and backup conventions. SQLiteEffectJournal binds host authority and principal, checks that run ownership exists on the single writer, admits A/B only with measured reserve and uses critical C/predispatch settlement. Actual connector dispatch/retry and restore fencing are separate.


Restore writes its quarantine marker into the staged SQLite file before publication. Writable opens refuse it before migration or writer admission. Offline snapshot verification preserves the marker. Authorized release is separate.


Quarantined SQLite retained evidence merge requires exact host bundle attestation, marker and owner/tenant/run scope, samples protected time after BEGIN IMMEDIATE, and persists monotone evidence and old-claim invalidations. Production redemption rechecks the exact invalidation in its writer transaction. Ordinary open still refuses the marker. Host retained-source composition and authorized release are separate. Test tests/unit/test_v1_sqlite_restore_retained_evidence.py and test_v1_effect_sql_redeem.py.


Whole-snapshot restore reconciliation derives and rechecks the known-run inventory under the writer lock, requires exact bundle attestation, and atomically persists later attempts for known runs. It refuses missing/foreign runs and effect IDs reused across runs. The marker survives. Host source wiring, runs created after backup, artifact tombstone enforcement and authorized release remain pending. Test tests/unit/test_v1_sqlite_restore_host_reconciliation.py.


Later-only restore runs carry attested attempts and claim invalidations without creating run/session rows. Whole-store merge rejects withdrawal of any prior later-only scope inside the writer transaction. Distinct sequences on one effect are valid in its exact run. Keep quarantine until host source, tombstone enforcement and release are verified.


Restore artifact deletions are exact owner/tenant/artifact/version/content/immutable lineage matches, accepted only through both whole-restore and artifact-specific host attestation. Existing metadata tombstone CAS runs in the restore writer; monotone deletion ledger prevents withdrawal, aliases and bytes survive, marker stays.
