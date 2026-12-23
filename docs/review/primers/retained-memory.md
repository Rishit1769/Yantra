Use approved §14 memory lifecycle. MemoryRecord keeps opaque references and exact Lineage. No working retention. Explicit host-only consent and broader-scope authority are independent of deserializable claims; locally validate principal policy, classification, bounds and expiry before consulting authority. Keyword is the only active strategy. Test tests/unit/test_v1_memory_contract.py. Storage, ranking and tombstone enforcement pending.


Trusted candidate port supplies owner/tenant-scoped keyword matches; retrieval independently rechecks scope, retention, provenance purpose/destination, and host authority before/after hydration. At most cap+1 feed items are inspected and snippets count each UTF-8 byte. Test tests/unit/test_v1_memory_keyword_retrieval.py. Durable index/backing and enforced tombstones pending.


LocalMemoryStore is an explicit host port, process-local and non-durable. Run protected disclosure through retrieve_memory for current policy, purpose and destination checks around hydration. Exact live object identity blocks stale snapshots; tombstone exhaustion seals admission. Do not treat this as the durable SQLite or PostgreSQL feature. Focused checks: tests/unit/test_v1_memory_local_store.py.


8c9938b adds immutable SQLite migration 5 and independent backup table map. Scoped ordinary keyword index is portable without FTS5. Separate metadata, bounded snippet, indexed terms, tombstones and epoch. Writers must cap token cardinality, authorize consent and use the single SQLite writer. No durable memory serving until exact post-hydration and restore ledger reapplication are verified. Focused: tests/unit/test_v1_sqlite_memory_schema.py.


40b0899 adds private SQLiteMemoryStore write. Host binds clock, live retention authority and exact payload authority; all sampled under BEGIN IMMEDIATE on ordinary single writer. Exact record digest + snippet SHA-256/bytes are independent of opaque PayloadRef metadata. Retry reauthorizes and is idempotent; tombstoned IDs denied. Shared keyword tokenizer. Tests: tests/unit/test_v1_sqlite_memory_writer.py.


5273cb9 adds private SQLiteMemoryCandidateReader (bound clock and live query authority). Scoped stored retention/provider policy, expiry, tombstone, kind/time/source checks and deterministic 512-hit pre-rank sample. Never reads memory_content. (Superseded by migration 6 per-term bound.) No public capability or restore/hydration. Tests: tests/unit/test_v1_sqlite_memory_candidates.py.


b091f52 SQLiteMemoryStore.invalidate takes exact scoped record, reason/evidence and independently authorizes after BEGIN IMMEDIATE. Atomically bumps epoch, keeps tombstone/record metadata, removes snippet/keyword and clears embeddings. Replay requires retained record proof and current consent; purged IDs still cannot be written. tests/unit/test_v1_sqlite_memory_invalidation.py.


4a4b697 SQLiteMemoryHydrator binds exact scoped candidate metadata/digest and purpose/destination before content read, then re-samples policy and reauthorizes exact bounded payload. Final autocommit DB snapshot verifies epoch, tombstone, digest and expiry without rereading payload. Missing, mutated or revoked evidence releases nothing. tests/unit/test_v1_sqlite_memory_hydration.py.


SQLite memory restore (9f09f42): sqlite_restore_memory.merge_restored_memory_evidence reapplies exact scoped current ledger and epoch under quarantine with typed independent attestation, durable marker check, and pre/post authority clock. Exact replay proves both ledgers, epoch, absent revoked content/index and embedding fences. The quarantined marker remains and release policy must separately prove each scope. test_v1_sqlite_restore_memory.py.


SQLite release (7251074): Existing release txn includes bounded retained-memory state, requires single visible scope to equal principal and exact matched durable memory ledger/epoch with trusted current attestation. Effect/artifact proofs remain mandatory. Memory-empty snapshots keep the existing route. All seven memory scope probes use first/last covered index entries. test_v1_sqlite_restore_memory.py covers proof/refusal.

Migration 6 (1fd1a0a): additive covering memory_keyword_term_lookup(owner,tenant,token,memory_id); per-term bounded seeks merged to the prior global 512 prefix, then one metadata join, all inside one _read_transaction. Open and snapshot verification fail closed on malformed or pre-existing same-name index (_verify_v6_memory_schema). Backup table map has version 6.

Serving (8aa3f44): SQLiteStorage.open(memory_serving=True) plus clock/query/hydration authorities exposes storage.memory_serving (SQLiteMemoryServing) implementing retrieve_memory ports; keyword_search capability true only then. Restore quarantine checked at serve time; never reads memory_content in candidates. Use await serving.retrieve(...) (sync port calls on the loop thread raise). tests/unit/test_v1_sqlite_memory_serving.py.
