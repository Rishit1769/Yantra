# Verified Artifact Reads

Status: implemented and tested as a standalone trusted seam. No runtime
wiring, no lease, no main SQLite writer/migration integration and no physical
cleanup is included.

`yantra.storage.artifact_read` implements the access half of the approved
artifact transaction protocol (dream_build.md §3.4, §12.1 and §12.8):

> artifact access ... checks current policy on every hydrate, inference,
> artifact access, replay, export or remote transfer. Unknown provenance
> defaults to restricted use. ... Reference IDs and digests never convey
> authority.

> DB references missing/corrupt bytes are unavailable, not success. Deletion
> marks tombstone in DB, revokes access immediately ...

Bytes are staged by `yantra.storage.artifact_bytes` and made visible by
`yantra.storage.artifact_metadata`. This module is the only path that turns an
artifact id into bytes: it requires an active, owner- and tenant-scoped
metadata row, takes a fresh trusted authority sample, evaluates the stored
lineage with the existing `authorize_lineage_access` helper against immutable
requested terms, reads the content address through `ArtifactByteReader` with
full size and digest verification, takes a second fresh sample, and re-reads
metadata plus access on an idle connection before returning anything.

## Sequence

```mermaid
sequenceDiagram
  participant H as Host worker
  participant S as Authority sampler
  participant R as artifact_read
  participant M as artifact_metadata
  participant B as ArtifactByteReader
  participant DB as SQLite

  H->>R: read(principal, reader, sampler, request)
  R->>DB: idle check (no transaction, autocommit)
  R->>M: get_artifact_metadata(principal, artifact_id)
  M->>DB: SELECT scoped row
  M-->>R: active record, or NotFound
  R->>R: size <= max_bytes?
  R->>S: sample(dependency_ids) before the read
  S-->>R: live epoch, policy version, now, proofs
  R->>R: proofs complete and active?
  R->>R: authorize_lineage_access(lineage, terms, sample)
  R-->>H: Denied (no bytes) on any reason
  R->>B: read_verified(digest, size, max_bytes)
  B->>B: root/partition no-follow, size + SHA-256 verify
  B-->>R: bytes, or unavailable
  R->>S: sample(dependency_ids) after the read
  S-->>R: fresh epoch, policy version, now, proofs
  R->>R: same epoch/policy, time not regressed, proofs active?
  R->>M: get_artifact_metadata again (new statement, idle connection)
  M-->>R: unchanged record, or NotFound/Integrity
  R->>R: authorize_lineage_access(lineage, terms, second sample)
  R-->>H: Revoked (no bytes) if anything changed
  R-->>H: ArtifactReadResult(data, verified facts)
```

## Public surface

```python
from yantra.storage.artifact_bytes import ArtifactByteReader
from yantra.storage.artifact_read import (
    ArtifactAccessTerms,
    ArtifactAuthoritySample,
    ArtifactAuthoritySampler,
    ArtifactReadRequest,
    DeletionDependencyProof,
    DeletionDependencyState,
    read_artifact_bytes,
)


class HostAuthoritySampler:
    """Host-owned, local, bounded; reads live state on every call."""

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        return ArtifactAuthoritySample(
            current=live_epoch(),
            current_provider_policy_version=policy_version(),
            now=trusted_now(),
            dependencies=tuple(prove(dependency_id) for dependency_id in dependency_ids),
        )


with ArtifactByteReader.open("/var/lib/yantra/artifacts") as reader:
    result = read_artifact_bytes(
        connection,                                  # caller-owned, idle, autocommit
        principal=principal,                         # host-authenticated
        reader=reader,
        sampler=HostAuthoritySampler(),               # host-trusted seam
        request=ArtifactReadRequest(
            artifact_id=artifact_id,
            max_bytes=4 * 1024 * 1024,               # mandatory bound
            access=ArtifactAccessTerms(
                purpose="artifact.inspect",
                destination="local",
                surface=DisclosureSurface.LOCAL,
                snapshot=pinned_epoch,               # immutable across the read
            ),
        ),
    )
    payload = result.data                            # verified bytes
```

`ArtifactReadResult` carries `artifact_id`, `owner_id`, `tenant_id`, `digest`,
`size_bytes`, `content_ref`, `version`, `evidence_digest`, `lineage` and
`data`. It contains no filesystem path and grants no later access by itself.

The call is blocking; run it on a worker thread with a caller-owned idle
connection, exactly like the metadata and staging primitives.

## Requested terms versus sampled authority

The split is deliberate and is the point of the correction:

* `ArtifactAccessTerms` holds only what the caller requested and what was
  pinned at admission — `purpose`, `destination`, `surface` and `snapshot`.
  It is never re-sampled, so the sampler cannot widen the request, substitute
  a different disclosure surface or resurrect a different pin.
* `ArtifactAuthoritySampler` contributes only live host state: the current
  `ConfigEpoch`, the current provider policy version, the trusted `now` and one
  `DeletionDependencyProof` per dependency id it was asked about. It receives
  nothing else except the committed dependency identifiers.
* Both samples are validated before use. A sampler that raises, returns a
  foreign type, an epoch of the wrong type, a non-UTC time, a policy version
  that is not a positive integer, duplicate proofs or proofs for an id the
  lineage did not declare fails closed.

## Refusal matrix

| Situation | Result | Bytes read? |
|---|---|---|
| connection holds an open transaction or uses deferred autocommit | `ArtifactReadSnapshotError` (`artifact_read_snapshot_error`) | no |
| no row, foreign owner, other tenant, tombstoned row | `ArtifactMetadataNotFound` (`record_not_found`) | no |
| row no longer matches its evidence digest | `ArtifactMetadataIntegrityError` | no |
| recorded size exceeds `max_bytes` | `ArtifactReadLimitExceeded` | no |
| sampler raises, returns a foreign type or an invalid sample | `ArtifactReadAuthorityUnavailable` before the read, `ArtifactReadRevoked` after it | no / discarded |
| a declared dependency has no proof, an undeclared proof appears, or a dependency is already revoked | `ArtifactReadAuthorityUnavailable` (`artifact_read_authority_unavailable`) | no |
| owner, purpose, destination, expiry, provenance, policy version, epoch or credential-surface denial | `ArtifactReadDenied` (`reasons`) | no |
| absent partition or entry, truncated, extended or digest-mismatched bytes | `ArtifactReadUnavailable` | attempted, never returned |
| symlink, directory, group/world-accessible bytes, cross-device entry | `ArtifactReadUnavailable` (byte-layer path rejection collapsed) | attempted, never returned |
| epoch, policy version or trusted time changed between the samples; a dependency became unproven or revoked; tombstone or tampering committed during the read | `ArtifactReadRevoked` | read, then discarded |
| reader closed | `ArtifactByteStateError` via the byte layer | no |

Every byte-layer failure is collapsed into one `ArtifactReadUnavailable`
outcome with a single bounded message, so a caller cannot distinguish an
absent artifact from a corrupt one. Denial messages contain only the bounded
`DenialReason` values, never payload, digest or path.

## Ordering and the revocation window

1. The connection must be idle and autocommit; otherwise nothing is read.
2. Active, scoped metadata must resolve first; otherwise no authorization
   decision or filesystem call happens.
3. The read limit is enforced before the byte layer runs.
4. A fresh authority sample is validated and its dependency proofs must cover
   exactly the declared ids and all be active.
5. The lineage decision runs against the immutable terms and that sample,
   before any byte is opened.
6. Bytes are read, bounded and fully hashed.
7. A second fresh sample is compared with the first: the live epoch and
   provider policy version must be byte-for-byte equal, trusted time must not
   regress, and the dependency proofs must still be complete and active.
8. Metadata and the access decision are re-evaluated with the second sample;
   any change discards the bytes and raises `ArtifactReadRevoked`.

Step 8 is a separate statement on an idle autocommit connection, so it cannot
be served from a snapshot retained by an earlier read in the same call. That is
why an already-open transaction or a deferred-autocommit connection is refused
outright: either could hide a tombstone committed by another connection and
turn the recheck into a stale read.

### Residual in-flight races (precise)

This unit takes **no lease**. The following windows remain open and belong to a
later read/lease lifecycle unit:

* **After the final recheck.** A tombstone, dependency revocation or policy
  change committed after step 8 but before the caller uses `result.data` is not
  observed. Bytes that were already returned cannot be recalled; only a lease
  that keeps the read live and defers physical deletion can close this.
* **After the final sample.** A revocation that lands between the second
  sample and the final metadata recheck, or immediately after it, is invisible
  until the next read. The second sample is a point observation, not a lock.
* **Expiry after the sample.** `now` is only as fresh as the sampler. An
  `expires_at` that passes immediately after the final sample is enforced at
  the next access, not retroactively. A sampler that returns a cached clock
  weakens the whole check; it must read host time at call time.
* **Bytes already in worker memory.** A revocation observed after the read is
  enforced by discarding the buffer before return, but the read itself already
  happened. No encryption-at-rest claim is made and the process memory is
  host-trusted.
* **Directory and byte-store races.** Content addressing, no-follow opens and
  full digest verification mean a replaced or tampered file is detected as
  unavailable, not served; a file mutated after the digest check but before
  the caller uses the returned copy cannot affect that copy.

## Deletion dependencies

A `deletion_dependency_ids` entry is retention-ordering evidence, not a
capability. This unit now requires positive proof rather than assuming the
dependencies never matter:

* before the read, an artifact that declares dependencies is refused with
  `ArtifactReadAuthorityUnavailable` unless the sampler returns exactly one
  proof per declared id and every proof is active;
* after the read, the same completeness is required and any revoked
  dependency raises `ArtifactReadRevoked`;
* an artifact that declares no dependencies must receive no proofs; a sampler
  that volunteers an undeclared id is rejected rather than trusted.

The sampler does not receive the artifact, the lineage or the purpose, so it
cannot infer or fabricate a per-request answer; it is given only the committed
ids. This module still does not order or perform physical cleanup.

## Assumptions recorded for review

* **Classification is evaluated by the existing helper.** A credential
  classification is readable only on the `local` surface; `model` and `remote`
  surfaces are denied with `credential_disclosure`.
* **Unknown provenance denies.** A lineage with `source_kind=unknown` is
  refused with `unknown_provenance`, matching "unknown provenance defaults to
  restricted use".
* **Any live change between samples revokes.** Even an epoch version bump that
  keeps policy, grant and resource-ceiling versions identical revokes the
  read; the bytes were authorized under an authority that no longer holds.
  This is intentionally stricter than the helper, which would still allow a
  forward version move.

## Metadata is still the visibility gate

Nothing here can be reached without an active metadata row, and nothing here
can publish or revive one. Conversely, valid metadata alone never yields
bytes: absence, truncation, corruption, symlinks and permission drift are all
unavailable outcomes. This is the "DB references missing/corrupt bytes are
unavailable, not success" requirement in executable form.

## Platform and limits

* Verified on macOS arm64 (APFS) with CPython 3.12.15.
* Linux shares the stdlib path but has no dedicated run here. Hosts without
  directory-relative no-follow opens are rejected by
  `ArtifactByteReader.open` with `ArtifactByteUnsupportedError`; nothing is
  emulated. No Windows parity is claimed.
* The whole result is held in memory and bounded by `max_bytes` and the
  1 GiB ceiling.
* Bytes are not encrypted; OS ACLs and volume encryption remain host
  responsibilities.
* It does not take a lease, sweep orphans, delete bytes, write the SQLite file,
  apply migrations or decide retention.

## Verification in this repository

`tests/unit/test_v1_artifact_verified_read.py` covers, on temporary stores and
databases only:

* an authorized read returning exactly the staged bytes with the scoped
  metadata facts and no path field, plus a larger limit and a zero-byte
  artifact;
* the read limit refusing before any byte-layer call, and the byte reader
  rechecking digest, size and limit inputs;
* absent entry, absent partition, truncated, extended, same-size corrupt
  bytes, symlinked entry, directory entry and group-readable bytes all mapping
  to one unavailable outcome, with the store left untouched;
* foreign owner and other tenant hidden as `record_not_found`, with the byte
  layer never reached for tombstoned or tampered metadata;
* purpose, destination, expiry, stale epoch, policy-version mismatch, unknown
  provenance and credential-surface denials carrying bounded reasons and no
  bytes;
* declared deletion dependencies requiring exactly one active proof per id,
  with missing, undeclared and already revoked evidence refused before any
  byte is read;
* a raised sampler, foreign sampler output and incomplete or revoked
  dependency evidence all failing closed;
* an epoch advancing, the provider policy changing, trusted time regressing,
  an expiry passing, a dependency revoking and dependency evidence going
  missing **during** the byte read, each returning `ArtifactReadRevoked` with
  no result;
* a tombstone and a tampering update committed by a second connection *during*
  the read, both returning `ArtifactReadRevoked` and no result;
* an already-open read transaction and a deferred-autocommit connection both
  refused with `ArtifactReadSnapshotError` before the byte layer is reached;
* reader creation never creating a missing store layout, symlinked and replaced
  roots refused, closed reader refused, and an unchanged store after failed
  reads.

Run with:

```bash
uv run pytest tests/unit/test_v1_artifact_verified_read.py
uv run ruff check src/yantra/storage/artifact_read.py \
  src/yantra/storage/artifact_bytes.py tests/unit/test_v1_artifact_verified_read.py
uv run ruff format --check src/yantra/storage/artifact_read.py \
  src/yantra/storage/artifact_bytes.py tests/unit/test_v1_artifact_verified_read.py
uv run pyright src/yantra/storage/artifact_read.py src/yantra/storage/artifact_bytes.py
```

## Remaining work

* in-flight leases that keep a read valid across the caller's use of the bytes
  and defer physical deletion;
* wiring the read seam into the runtime and the artifact-producing tool path;
* main SQLite writer, migration ledger and schema-version reporting;
* orphan sweep and tombstone-driven physical cleanup after the grace period;
* retention policy, quotas and backup manifests referencing verified content
  digests;
* dedicated Linux and Windows verification.
