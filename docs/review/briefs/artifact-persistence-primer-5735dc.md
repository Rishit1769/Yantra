Domain: artifact-persistence
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:2236–2626 · Default SQLite, explicit in-memory state and optional Prisma/PostgreSQL through the shared persistence port
Initial scope: src/yantra/storage/artifact_bytes.py, tests/unit, docs/architecture
Use the approved task's acceptance checks and verify current state before implementation.

Artifact byte staging produces a private hash/size publication receipt under protected same-volume directories. Verify both input and existing bytes before deduplication, and flush partition/store/root before receipt. Use metadata transaction to expose any reference. Test tests/unit/test_v1_artifact_bytes.py. Native unsupported hosts fail closed; no Windows parity evidence.


artifact_metadata.py is a trusted synchronous SQLite primitive. It records private durable-byte receipts with canonical owner-scoped lineage metadata. Exact initial evidence may replay, and tombstones atomically stop reads and cannot revive. Metadata alone does not prove bytes remain available. Test tests/unit/test_v1_artifact_metadata.py. Writer migration, read/lease authorization and physical cleanup remain open.


ArtifactByteReader and read_artifact_bytes form the internal authorized read seam. Resolve active scoped metadata, sample host authority/deletion evidence twice, prove bytes by digest and size, and re-read metadata outside a stale snapshot. No bytes or authorized size result before lineage authorization. Physical lease lifecycle and writer integration still pending.


Artifact leases bind exact active owner/tenant/version evidence. Cleanup eligibility examines committed references and leases across deduplicated content, fails closed on undecodable evidence and never deletes. Keep microsecond grace bound in proof; later purge needs writer exclusion and a fresh verdict.


Migration 4 freezes artifact_metadata and artifact_leases DDL and is supported by snapshot verifier. Artifact payload bound and lineage owner are checked before copying/writing. One writer command measures reserve before trusted blob staging, which occurs before opening the metadata transaction; keep sweep mutually exclusive on that writer.


The host-only manifest anchors the exact verified SQLite snapshot hash and each active scoped artifact evidence record. Canonical row decode and original digest are rechecked; each distinct blob is verified once within explicit limits. A manifest verifies evidence, not physical backup or restore admission.


Physical backup copy re-verifies exact scoped snapshot/manifest and independently reconstructs digest coverage from target bytes before issuing a receipt. Distinct protected roots only; retained immutable blobs without a verified receipt do not constitute a complete backup.


Bind verified reads only through a trusted host sampler and protected root. Check explicit reader directory identity, scoped exact lease at issue/expiry interval, live authority and committed metadata both before and after full byte verification.


Explicit SQLite sweep holds the writer barrier through eligibility and unlink. It compares exact configured root identity, retains bounded dir-relative scan progress and pages tombstones so absent head entries cannot starve later candidates. POSIX primitive availability is required.
