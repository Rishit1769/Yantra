# Artifact Metadata and Tombstones

Status: implemented and tested as a standalone primitive, and wired into the
main SQLite adapter by migration 4 through
`yantra.storage.sqlite_artifacts.SQLiteArtifactStore`. The adapter integration
is documented in
[sqlite-artifact-writer.md](sqlite-artifact-writer.md); this document remains
the contract for the metadata and lease primitives themselves.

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

## Read leases and cleanup eligibility

`yantra.storage.artifact_leases` adds the lease and cleanup half of the same
protocol. It is a separate module so this committed primitive and its evidence
digest stay unchanged.

> Deletion marks tombstone in DB, revokes access immediately, removes physical
> bytes only after refs/leases end; record pending cleanup.

### Lease lifecycle

* `acquire_artifact_lease` opens one `BEGIN IMMEDIATE` transaction, resolves
  the row through `get_artifact_metadata` and requires an active, owner- and
  tenant-scoped artifact at the caller's exact `expected_version`. The content
  digest and version are copied from the committed row; the request carries
  neither.
* A lease is bounded: the caller supplies a trusted UTC `issued_at` and a
  positive `lifetime` of at most 15 minutes; `expires_at` is derived by this
  module. `release_artifact_lease` records a trusted `released_at`, refuses a
  time before the issue and is idempotent by lease id.
* A tombstone hides the row from `get_artifact_metadata`, so acquisition after
  a tombstone is `record_not_found`. A lease issued before the tombstone keeps
  protecting the digest for cleanup until it is released or expires. It never
  preserves read access: tombstoning revokes reads regardless of any lease, and
  the read path does not consult leases.
* Lookup, release and acquisition are filtered by both owner and tenant, so a
  foreign lease is indistinguishable from a missing one.

### Store-wide eligibility for one digest

`evaluate_artifact_cleanup_eligibility` is the privileged calculation for old
content. It runs in one `BEGIN IMMEDIATE` transaction and observes every
metadata reference and every lease for the digest across all owners and
tenants. `eligible` is true only when all of the following hold:

| Gate | Blocker when violated |
|---|---|
| at least one metadata reference exists for the digest | `no_reference` |
| no reference is still `active` anywhere in the store | `active_reference` |
| no lease for the digest is live at `now` anywhere in the store | `live_lease` |
| every tombstone is at least `orphan_grace` old (a future tombstone cannot prove grace) | `grace_not_elapsed` |
| no reference declares an unproven deletion dependency | `dependency_unproven` |

Deduplicated content makes this store-wide: two owners may register the same
content address under different artifact ids, and tombstoning one says nothing
about the other. A digest with no reference at all is never eligible here; that
is orphan-sweep territory with its own staging evidence.

The verdict is a bounded value: digest, observation time, an ordered tuple of
blockers and one evidence digest. It contains no foreign owner, tenant,
artifact id, reference count or lease count. The evidence digest hashes the
complete observation plus the grace and blockers, so a verdict cannot be
assembled from partial state; unreadable lease or reference rows raise
`ArtifactLeaseIntegrityError` instead of producing a result.

### Stale proofs and the later purge

Eligibility is evidence, not an action. This module never unlinks, moves or
truncates bytes and exposes no purge entry point. A verdict is bound to
`observed_at` and `evidence_digest`; because the transaction ends when the
function returns, a new reference or lease can be committed immediately
afterwards. The purge unit must therefore:

1. re-run eligibility under the same trusted authority, grace and clock;
2. refuse to remove anything unless the recomputed verdict is eligible and its
   evidence digest matches the proof being acted on (or simply use the fresh
   verdict);
3. hold the store-level writer exclusion while the final check and unlink run,
   which this SQLite module cannot provide;
4. journal pending cleanup before unlinking, per the artifact transaction
   protocol.

### Lease and eligibility errors

| Error | Meaning |
|---|---|
| `ArtifactLeaseError` | base class; messages contain no payloads or paths |
| `ArtifactLeaseInitializationError` | lease schema setup failed or the connection was in a transaction |
| `ArtifactLeaseNotFound` | lease or artifact absent, foreign, other-tenant or tombstoned (`record_not_found`) |
| `ArtifactLeaseConflict` | version, release-time, write-lock or state conflict; nothing changed |
| `ArtifactLeaseIntegrityError` | stored lease or cleanup evidence is undecodable; never a verdict |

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

`tests/unit/test_v1_artifact_read_leases.py` covers, on a temporary database
only:

* acquisition and release round-trip with copied digest/version, derived
  expiry, live/released state and idempotent re-release;
* exact active matching (missing, foreign owner, other tenant, stale expected
  version, post-tombstone), with no lease row left behind on refusal;
* bounded lifetime and typed UTC clocks, and release times before the issue;
* a tombstone blocking new leases while the pre-existing lease keeps the digest
  from becoming eligible until release, and expired leases ceasing to protect
  without a release;
* the tombstone/lease race resolved in both orders;
* the same digest registered by two owners: an active cross-owner reference
  blocks, and so does a live cross-owner lease, until each ends;
* grace measured per tombstone, including a future tombstone time failing to
  prove grace, and an absent reference never being eligible;
* declared deletion dependencies blocking until proven;
* multiple blockers reported together, and the verdict disclosing no foreign
  owner, tenant, artifact id or count;
* a stale eligible proof becoming ineligible after a new same-digest
  registration, with a different evidence digest;
* bounded digest/grace/time inputs, idle-connection refusal, idempotent schema
  setup, and tampered lease or reference evidence raising integrity instead of
  producing a verdict.

`tests/unit/test_v1_sqlite_artifact_writer.py` covers the adapter composition
through the real writer on a temporary database and artifact root: the frozen
v1-v4 ledger and a v3 upgrade with a verified pre-migration snapshot,
staged-but-uncommitted invisibility, exact replay, missing/changed bytes,
owner/tenant scoping, tombstone/lease ordering, fail-closed enablement, reserve
admission that includes the payload, and a reopen.

Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_metadata.py tests/unit/test_v1_artifact_read_leases.py
uv run ruff check src/yantra/storage/artifact_metadata.py \
  src/yantra/storage/artifact_leases.py \
  tests/unit/test_v1_artifact_metadata.py tests/unit/test_v1_artifact_read_leases.py
uv run ruff format --check src/yantra/storage/artifact_metadata.py \
  src/yantra/storage/artifact_leases.py \
  tests/unit/test_v1_artifact_metadata.py tests/unit/test_v1_artifact_read_leases.py
uv run pyright src/yantra/storage/artifact_metadata.py src/yantra/storage/artifact_leases.py
```

## Adapter composition and later coordination

`yantra.storage.sqlite_artifacts.SQLiteArtifactStore`, reached as
`SQLiteStorage.open(...).artifacts`, composes these primitives with the real
single-writer adapter (see [sqlite-artifact-writer.md](sqlite-artifact-writer.md)):

* `publish` derives the payload bound, then stages, hashes, validates and
  flushes bytes and commits the metadata row in one ordinary writer command;
  that command is admitted for the payload plus the configured ordinary DB/WAL
  growth, and filesystem staging runs before the metadata transaction opens.
  The receipt alone is never treated as proof: the stager proves any existing
  bytes and the commit happens after them.
* `tombstone`, `acquire_lease` and `release_lease` are ordinary writer commands
  too, so they serialise with publication and with every other write.
* `get_artifact` and `get_lease` use the bounded reader pool.

Future work must coordinate through this same composition:

* **Reads.** The verified read path must acquire a lease through
  `SQLiteArtifactStore.acquire_lease` before returning bytes, and release it
  through the same store; it must not open its own transaction or read a
  caller-supplied path. This unit does not wire `ArtifactByteReader`.
* **Purge.** A purge must call `evaluate_artifact_cleanup_eligibility` under the
  same trusted clock, then hold the store-level writer exclusion (a command on
  the shared writer, or an equivalent exclusive lease) across the final check
  and the unlink. It must journal pending cleanup before unlinking, and never
  unlink from a reader thread. Tombstones are already retained as that pending
  cleanup evidence.
* **Orphan sweep.** A publication that stages bytes but never commits metadata
  leaves durable orphans. The sweep that collects them is separate from
  metadata/lease eligibility and must use its own staged-byte evidence and
  grace.

## Remaining work

* runtime wiring of `acquire_artifact_lease` / `release_artifact_lease` into
  the verified read path, so a caller's in-flight use of returned bytes is
  covered by a live lease; the read path currently closes revocation at the end
  of its own call but takes no lease, so a tombstone landing after that check
  cannot recall bytes already returned;
* the purge step itself: re-run `evaluate_artifact_cleanup_eligibility` under
  the same trusted authority and grace, hold the store-level writer exclusion
  across the final check and unlink, journal pending cleanup, and unlink only
  in a separate authorized operation — none of that exists in this unit;
* a trusted deletion-dependency proof seam so `dependency_unproven` can be
  cleared deliberately rather than never;
* orphan sweep consuming `.staging` leftovers with its own staged-byte
  evidence, distinct from this metadata/lease eligibility;
* retention policy and backup manifests that record referenced content
  digests;
* runtime registration after a real artifact-producing tool call;
* dedicated Linux and Windows verification.
