# Backups

Production deployment must define encrypted backups, retention, access control, recovery point/recovery time objectives, and periodic restore drills before claiming operational readiness. Backups include PostgreSQL data and required artifact objects/keys with consistent references. Secrets are managed separately. Validate Prisma schema/migration compatibility during restore; coordinate point-in-time restore with external side effects because database rewind cannot undo tools.

A restored PostgreSQL copy is quarantined: its protected-memory revocation ledger and scope epoch are as old as the backup. `src/memory-reconciliation.ts` is the private seam that applies an independently attested current record/scope tombstone and epoch manifest to one exact owner/tenant scope before memory may be served. It only appends tombstones and advances the epoch monotonically, refuses stale, incomplete, conflicting, foreign or regressing evidence, and has no release path. Physical cleanup, reopening a revoked scope and capability enablement remain separate host-authorized operations.

Document data deletion expectations against backups and legal retention. Restore drills record measured results; no RPO/RTO is asserted until tested.
