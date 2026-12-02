# Artifact Metadata and Tombstones

Status: implemented and tested as a standalone primitive. No runtime or main
SQLite adapter wiring is included; `yantra.storage.sqlite` and its migration
ledger are owned by a parallel lane.

`yantra.storage.artifact_metadata` implements the metadata half of the approved
artifact transaction protocol (dream_build.md §12.1 and §12.8):

> write temp file under protected same-volume directory, validate digest and
> size, flush/fsync, atomic rename to content-addressed location, then commit
> metadata/reference with lineage and state. Never expose before metadata
> commit.

Bytes are published first by `yantra.storage.artifact_bytes`, which returns a
private digest/size/fsync receipt. This module then commits one owner-scoped
SQLite row that references those bytes. Metadata is the visibility gate: until
the registration transaction commits, the row cannot be read, and a tombstone
revokes it immediately without touching the filesystem.

## Sequence

```mermaid
sequenceDiagram
  participant H as Host worker
  participant B as ArtifactByteStager
  participant M as artifact_metadata
  participant DB as SQLite

  H->>B: stage(bytes, digest, size)
  B-->>H: receipt (digest, size, ref, fsync facts)
  H->>M: register(principal, request)
  M->>DB: BEGIN IMMEDIATE
  M->>DB: owner/tenant + active + evidence checks
  M->>DB: INSERT artifact_metadata
  M->>DB: COMMIT
  M-->>H: ArtifactRegistrationReceipt (version 1)
  H->>M: get(principal, artifact_id)
  M->>DB: SELECT scoped row
  M-->>H: active record, or NotFound
  H->>M: tombstone(principal, expected_version, reason)
  M->>DB: BEGIN IMMEDIATE; CAS active -> tombstoned, version + 1
  M-->>H: tombstone receipt (bytes untouched)
```

## Public surface

```python
from yantra.storage.artifact_metadata import (
    ArtifactMetadataNotFound,
    ArtifactRegistrationRequest,
    ArtifactTombstoneReason,
    ArtifactTombstoneRequest,
    ensure_artifact_metadata_schema,
    get_artifact_metadata,
    register_artifact_metadata,
    tombstone_artifact_metadata,
)

ensure_artifact_metadata_schema(connection)          # idempotent, idle connection

request = ArtifactRegistrationRequest(
    artifact_id=artifact_id,
    receipt=byte_receipt,                            # from ArtifactByteStager
    lineage=lineage,                                 # yantra.core.lineage.Lineage
    registered_at=trusted_now,
)
receipt = register_artifact_metadata(connection, principal=principal, request=request)

record = get_artifact_metadata(connection, principal=principal, artifact_id=artifact_id)
receipt = tombstone_artifact_metadata(
    connection,
    principal=principal,
    request=ArtifactTombstoneRequest(
        artifact_id=artifact_id,
        expected_version=record.version,
        reason=ArtifactTombstoneReason.USER_DELETED,
        tombstoned_at=trusted_now,
    ),
)
```

All functions are blocking; run them through a worker thread. The connection is
caller-owned. Registration and tombstoning require an idle connection and take
the write lock with `BEGIN IMMEDIATE`; retrieval is a single scoped `SELECT`.

| Type | Purpose |
|---|---|
| `ArtifactRegistrationRequest` | artifact id, durable byte receipt, typed lineage, UTC registration time |
| `ArtifactRegistrationReceipt` | committed version, evidence digest, `created` (false for an exact replay) |
| `ArtifactMetadataRecord` | active owner/tenant-scoped record with reconstructed lineage |
| `ArtifactTombstoneRequest` | artifact id, expected version, bounded reason, UTC tombstone time |
| `ArtifactTombstoneReceipt` | committed version, reason, content reference and digest for later cleanup |

`normalize_content_ref(digest)` is the only accepted content reference:
`artifacts/<first two hex digits>/<digest>`. The bytes module's directory name
is imported, so the two records cannot drift to different layouts.

## Registration rules

Registration binds the exact scope and evidence in one transaction:

* the authenticated principal is the only source of owner and tenant; the
  request cannot carry or override them;
* `request.lineage.owner_id` must equal the authenticated owner, otherwise
  `ArtifactMetadataDenied` is raised and nothing is written;
* the byte receipt must carry a canonical lowercase SHA-256, a non-negative
  size, the exact normalized content reference and **both** flush flags, so
  metadata cannot be committed before bytes are durable;
* if the lineage declares `content_digest`, it must equal the artifact digest;
* timestamps must be timezone-aware UTC.

Commit semantics:

* a new artifact id inserts one row with `state='active'`, `version=1`;
* registering byte-identical evidence for the same artifact id is an idempotent
  replay: `created=False`, the committed version and evidence digest are
  returned, and no row is written;
* different evidence for the same artifact id is `ArtifactMetadataConflict`;
  nothing is overwritten;
* a tombstoned artifact id can never be registered again (no revival);
* another owner may register the same artifact id; rows are keyed by
  `(owner_id, artifact_id)`;
* the same owner under a different tenant is hidden from the row and receives
  `ArtifactMetadataNotFound`.

Purposes, destinations and deletion dependencies are stored sorted, so
re-declaring the same sets in another order produces the same evidence digest.

## Retrieval rules

`get_artifact_metadata` is scoped to the authenticated principal and returns
only an active row:

| Stored situation | Result |
|---|---|
| no row | `ArtifactMetadataNotFound` |
| row owned by another owner | `ArtifactMetadataNotFound` |
| row under another tenant | `ArtifactMetadataNotFound` |
| tombstoned row | `ArtifactMetadataNotFound` |
| active row that violates its evidence digest | `ArtifactMetadataIntegrityError` |
| active, consistent row | `ArtifactMetadataRecord` |

The first four cases share one typed result (`record_not_found`) and one
message, so a caller cannot distinguish a foreign id from a revoked one. The
tenant check happens before decoding, so a foreign row is reported as missing
even if its stored columns are corrupt.

Every read reconstructs the typed `Lineage` from stored columns, recomputes the
canonical evidence digest and requires it to equal the stored digest. It also
requires the stored content reference to be exactly the normalized form derived
from the stored digest, the stored lineage owner to equal the row owner, and a
declared lineage content digest to equal the artifact digest. Any mismatch is
`ArtifactMetadataIntegrityError`; the record must be treated as unavailable.

## Metadata is not byte availability

`ArtifactMetadataRecord` deliberately has no availability or readability field.
A valid row proves the metadata commit; it does not prove the bytes still exist,
are readable, or match the digest. The access path must resolve `content_ref`,
read the bytes and verify the digest, and treat a missing, truncated or
mismatched file as unavailable even when metadata is valid. Metadata remains
necessary: without an active scoped row the bytes must not be served.

`yantra.storage.artifact_read.read_artifact_bytes` is that access path: it
requires this module's active scoped row, evaluates the stored lineage with the
existing access-decision helper, reads through
`yantra.storage.artifact_bytes.ArtifactByteReader` (full size and digest
verification, no path exposure) and re-reads the row before returning bytes.
See `artifact-verified-read.md`.

## Tombstones

`tombstone_artifact_metadata` performs one compare-and-set transition:

```sql
UPDATE artifact_metadata
SET state = 'tombstoned', version = version + 1,
    tombstoned_at = ?, tombstone_reason = ?
WHERE owner_id = ? AND tenant_id = ? AND artifact_id = ?
  AND state = 'active' AND version = ?
```

* a stale `expected_version`, an already tombstoned row, or a row that changed
  before the update is `ArtifactMetadataConflict`;
* a missing, foreign or other-tenant artifact is `ArtifactMetadataNotFound`;
* a tombstone time before the recorded registration is `ArtifactMetadataDenied`;
* retrieval denies the row immediately after commit;
* no filesystem call is made. Physical bytes are never deleted here, and a
  concurrent registration cannot revive the row;
* the schema constraint requires tombstone time and reason whenever the state
  is `tombstoned`, and forbids them while it is `active`.

## Retained state for later work

The row keeps the minimum audit and cleanup evidence that the later lifecycle
needs, without exposing a read/list API for unpublished or orphaned bytes:

| Column group | Consumer |
|---|---|
| `owner_id`, `tenant_id`, `artifact_id` | scoped retrieval and leases |
| `content_ref`, `digest`, `size_bytes` | byte resolution, orphan sweep and backup manifest |
| `state`, `version`, `tombstoned_at`, `tombstone_reason` | revocation audit and deferred cleanup |
| lineage columns and `evidence_digest` | provenance, tamper detection and disclosure decisions |
| `registered_at` | retention windows and audit |

Two indexes support later work without adding a query surface:
`(owner_id, digest, state)` for content/orphan reconciliation and
`(state, tombstoned_at)` for tombstone cleanup ordering.

## Concurrency and transactions

* Registration and tombstoning each run in one `BEGIN IMMEDIATE` transaction
  with rollback on any exception, including a failed `COMMIT`.
* A registration that fails mid-transaction leaves no row, so staged bytes stay
  invisible orphans until a later sweep (which must honour a grace period and
  live leases).
* A tombstone that fails leaves the row active and unchanged.
* Two connections racing registration and tombstoning serialise on the write
  lock. Whichever order wins, the final state cannot be active after a
  committed tombstone: registration either replays before the tombstone or
  conflicts after it.
* The exact replay check is evidence-based (canonical digest over immutable
  columns), not caller-trusted.

## Error taxonomy

| Error | Meaning |
|---|---|
| `ArtifactMetadataError` | base class; messages contain no payloads or paths |
| `ArtifactMetadataInitializationError` | schema setup failed or the connection was in a transaction |
| `ArtifactMetadataDenied` | lineage owner mismatch or a tombstone before registration |
| `ArtifactMetadataConflict` | version, evidence, state or write-lock conflict; nothing changed |
| `ArtifactMetadataNotFound` | absent, foreign, other-tenant or tombstoned (`record_not_found`) |
| `ArtifactMetadataIntegrityError` | stored columns no longer match the immutable evidence digest |

## Platform and limits

* Verified on macOS arm64 (APFS) with CPython 3.12.15 and the repository's
  SQLite. The module uses only portable SQL and the standard `sqlite3` API, but
  no dedicated Linux or Windows run exists here; no cross-platform parity is
  claimed.
* It does not configure journal mode, synchronous mode, busy timeout, WAL or
  the migration ledger. The caller's connection configuration applies, and the
  main adapter's writer pool is not integrated.
* It does not encrypt the database. Row contents are typed metadata and
  digests, never artifact payloads.
* It does not defend against a process that writes the SQLite file directly;
  the database file is host-trusted. Row-level tampering is detected through
  the evidence digest.
* It does not decide disclosure. Classification, purposes, destinations,
  expiry and provider policy version are stored as lineage evidence for the
  existing access-decision helpers, which are not called here.

## Verification in this repository

`tests/unit/test_v1_artifact_metadata.py` covers, on temporary stores only:

* staged bytes published to disk are invisible through metadata until the
  registration transaction commits, then readable as the exact scoped record;
* exact owner/tenant binding, typed lineage round-trip, row audit columns and
  isolation of the same artifact id under another owner;
* idempotent exact replay, changed size/lineage/time conflicts, and unordered
  lineage terms producing the same evidence;
* request refusal for non-durable receipts, non-normalized or path-like content
  references, non-canonical digests, mismatched lineage content digests and
  naive timestamps;
* lineage owner mismatch denial;
* tombstone revocation with immediate denial, byte retention on disk, no
  revival by re-registration, repeated-tombstone conflict and stale-version
  conflict;
* absent, foreign, other-tenant and tombstoned lookups returning the same
  `record_not_found` category and message;
* tamper refusal for evidence digest, size, content reference, digest, purposes
  and lineage source;
* rollback of a failed insert and a failed tombstone using SQLite triggers;
* metadata remaining readable after the bytes file is removed, demonstrating
  that metadata does not assert availability;
* concurrent registration and tombstoning through two connections, with the
  final row always tombstoned;
* idempotent schema setup and refusal on an open transaction.

Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_metadata.py
uv run ruff check src/yantra/storage/artifact_metadata.py tests/unit/test_v1_artifact_metadata.py
uv run ruff format --check src/yantra/storage/artifact_metadata.py tests/unit/test_v1_artifact_metadata.py
uv run pyright src/yantra/storage/artifact_metadata.py
```

## Remaining work

* wire `ensure_artifact_metadata_schema` into the main adapter's migration
  ledger and writer queue, including schema-version reporting;
* leases and in-flight read/write tracking that defer tombstone cleanup; the
  verified read path (`yantra.storage.artifact_read`) closes revocation at the
  end of its own call but takes no lease, so a tombstone landing after that
  check cannot recall bytes already returned;
* orphan sweep consuming `.staging` leftovers and tombstoned rows after a
  grace period, with physical deletion as a separate authorized step;
* retention policy and backup manifests that record referenced content
  digests;
* runtime registration after a real artifact-producing tool call;
* dedicated Linux and Windows verification.
