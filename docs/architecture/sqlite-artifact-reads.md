# SQLite Artifact Reads

Status: implemented and tested as the composed, principal-bound read seam on
the SQLite artifact surface. The read requires a live lease issued by the
artifact writer, is re-authorized before and after the bytes, and fails closed
when the host did not bind a trusted authority sampler and a protected reader
(or the host-bound artifact root).

The standalone primitives remain documented in `artifact-verified-read.md`,
`artifact-metadata.md`, the lease module docstring and
`artifact-byte-staging.md`. This document covers only the composition in
`yantra.storage.sqlite_artifacts.SQLiteArtifactStore.read`.

## What the composition adds

`SQLiteArtifactStore.read(request=..., lease_id=...)` runs one
`read_artifact_bytes` call on a single bounded reader-pool connection:

1. `ArtifactReadRequest` is re-validated (artifact id, explicit `max_bytes`
   bound, immutable access terms). No owner, tenant, path, digest, callback or
   SQL text is accepted from the request.
2. If a host reader was bound, it is used; otherwise an `ArtifactByteReader`
   is opened from the artifact root that the host bound with the stager, used
   for this call and closed. No caller path is involved.
3. The lease id names one lease that the writer already issued through
   `acquire_artifact_lease` against an exact active owner/tenant/version row.
   The read requires it to match the resolved record's owner, tenant, artifact
   id, version and digest, to be `live`, and to be unexpired at the pre-read
   trusted time.
4. Existing metadata authorization, dependency evidence and full byte
   verification run unchanged.
5. After the bytes, the authority sample must agree with the first sample, the
   lease is re-read in a fresh autocommit snapshot and must be the same
   committed evidence and still live at the post-read trusted time, and the
   metadata row plus access decision are re-read.

A lease protects the digest from cleanup for the duration of the read. It is
never an authority: a tombstoned, revoked, epoch-drifted, expired or
foreign-owner read fails closed exactly as it would without a lease, and
nothing is disclosed before the existing authorization and full byte
verification.

## Errors

| Outcome | Error |
|---|---|
| Missing/foreign/tombstoned metadata | `ArtifactMetadataNotFound` |
| Lineage/purpose/destination denial | `ArtifactReadDenied` |
| Missing, foreign, stale or mismatched lease (pre-read) | `ArtifactReadLeaseUnavailable` |
| Unprovable dependency evidence before the read | `ArtifactReadAuthorityUnavailable` |
| Truncated, corrupt or absent bytes | `ArtifactReadUnavailable` |
| Lease released/expired, tombstone, epoch change or metadata change during the read | `ArtifactReadRevoked` |
| Host did not bind a sampler/root/reader | `ArtifactStoreUnavailableError` |

Errors carry no filesystem path, payload, digest or credential. Byte-layer
detail is collapsed into the single unavailable outcome.

## Trust boundary

* The authenticated `Principal` bound to the SQLite view is the only source of
  owner and tenant. `bind_verified_read` is a trusted host-composition entry
  point for the reader and the live authority sampler; neither is accepted
  from a request, model surface or transport caller.
* The artifact root is host-provisioned and validated by
  `ArtifactByteStager.open` at `SQLiteStorage.open`. Each read checks the reader
  against the stager's recorded directory identity before reading content.
* A read requires matching scoped lease evidence within the issue and expiry
  interval. A tombstone revokes access immediately.
* The connection used is the adapter's reader pool connection, configured in
  autocommit with `query_only`. The read refuses any connection that is in a
  transaction, so the post-read metadata and lease checks cannot be served
  from a stale snapshot.

## Deliberate limits

* `SQLiteStorage.artifacts` does not yet bind a sampler or reader; hosts that
  need the read call `bind_verified_read` on a store obtained for the
  authenticated principal. The adapter, migration ledger, manifest and backup
  modules are unchanged by this unit.
* Physical cleanup/purge, lease sweep, retention, artifact backup/restore
  admission and any network path remain outside this unit. A lease keeps
  protecting bytes after a tombstone only as cleanup evidence; it never
  reopens reads.
* A revocation committed after the final sample/metadata/lease recheck but
  before the caller uses returned bytes is a residual in-flight window. Bytes
  already returned cannot be recalled.
* Blocking: the whole read runs on a reader worker thread. There is no
  Windows or macOS parity evidence recorded here beyond the suite being run on
  the current host; unsupported hosts fail closed at reader open.
