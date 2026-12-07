# Bounded Artifact Sweep

Status: implemented and tested for explicit, host-invoked cleanup over one
SQLite artifact store. No periodic scheduler, no transport, no restore or
backup change and no automatic runtime wiring exists.

`yantra.storage.artifact_cleanup` implements the physical cleanup half of the
approved artifact transaction protocol (dream_build.md §12.1, §12.8):
tombstone metadata revokes access immediately, while bytes are removed only by
a later, explicit sweep that re-proves store-wide eligibility.

## Two separate cases

An **orphan** has bytes at a content address but no committed metadata row. It
is removable only after the caller's grace and when no live lease exists for
that digest anywhere in the store. A completed publication whose metadata
commit never happened is the main source. The same pass can reclaim unpublished
staging files after the grace. Their private temporary names never serve as
artifact content addresses or lease targets.

A **tombstone** has a committed metadata row in state `tombstoned`. Its blob is
removable only when the store-wide cleanup verdict is eligible:

* at least one reference exists;
* no `active` reference exists for that digest for **any** owner or tenant
  (deduplicated content may be shared);
* no live lease protects the digest;
* every tombstone is at least `orphan_grace` old;
* no reference declares a deletion dependency (dependencies remain unproven
  until a dedicated proof unit resolves them).

An active duplicate anywhere therefore blocks removal even when the caller's
own reference is tombstoned. A live cross-owner lease blocks removal the same
way.

## Exclusive boundary

`SQLiteArtifactStore.sweep` runs `sweep_artifact_bytes` as one ordinary
`submit_write` command and opens `BEGIN EXCLUSIVE` around the whole pass. Every
compliant publication, tombstone, lease acquisition and lease release is
another writer command on the same bounded FIFO lane, so none can interleave
between the eligibility recheck and the unlink. The same evidence calculation
used by `evaluate_artifact_cleanup_eligibility` is re-run inside that boundary
via `evaluate_artifact_cleanup_eligibility_in_transaction`; no cached verdict
is trusted.

## Filesystem rules

`ArtifactByteSweeper` is a trusted-host, read/remove-only companion over the
same protected root the writer already opened:

* only `.stage-<32 hex>.partial` names in `.staging` and 64-lowercase-hex names
  inside two-hex partitions under `artifacts` are candidates;
* each candidate must be a private (no group/world bits), single-link, regular
  file on the store device; the root, store, staging and partition directory
  identities are revalidated before every operation;
* symlinks, directories, side files, unknown partition names and non-private
  entries are deferred and never removed;
* the exact node identity is rechecked immediately before `unlink`; a replaced
  node refuses the removal; partition, store and root directories are flushed
  after each successful unlink;
* nothing is ever created, written, renamed or truncated.

## Bounded progress

One bound `ArtifactByteSweeper` keeps private, host-local progress so that
repeated small passes eventually consider every entry, even those queued behind
recent, malformed, already-absent or otherwise retained candidates:

* the staging and content directories are traversed with retained,
  descriptor-relative `os.scandir` iterators. Each `list_*` call consumes at
  most one scan window (`limit × 8` directory names) from the retained
  iterator, so a pass never materialises a directory or re-lists from a growing
  offset. A later pass resumes exactly where the previous one stopped;
* an exhausted iterator is closed and dropped so the next pass wraps to the
  beginning, which makes the traversal repeatable rather than terminal; the
  iterators are also closed explicitly on `close` or when their scan fails;
* tombstone candidates use a keyset cursor over `(MIN(tombstoned_at), digest)`
  rather than `LIMIT` from the head. A tombstone whose bytes are permanently
  absent therefore cannot pin the query head and starve newer candidates; a
  full page keeps the cursor and a short page resets it so the next pass wraps.
  Each eligibility check still reads the stored references and leases for the
  candidate digest;
* the progress cursor, like the iterators, is private to the bound sweeper and
  is never included in `ArtifactSweepReport`. Directory names and digests are
  not exposed through the public surface.

The configuration rechecks the sweeper's exact root directory device/inode
against the stager bound by the host, not merely the path string. A root
replaced at the same path (a new inode) and a missing writer root both fail
closed before any pass may run.

## Crash and retry behavior

Tombstone rows are durable and never deleted. If a process stops after an
unlink but before the transaction ends, the row remains and the next sweep
finds the entry already absent and reports it as such; reads return the
unavailable-not-success outcome. If evidence is undecodable, the digest is
retained/deferred rather than treated as absent. If the layout or a node
identity changed, the sweep aborts with a typed error after rolling back the
(empty) database transaction; bytes not yet unlinked and all tombstones remain
for a later identical retry.

## Report and trust boundary

`ArtifactSweepReport` carries only:

| Field | Meaning |
|---|---|
| `observed_at` | trusted time sampled inside the writer command |
| `orphan_grace`, `limit` | applied bounds |
| `scanned` | validated candidate entries examined |
| `removed_orphans` | staging files and metadata-free blobs removed |
| `removed_tombstoned` | eligible tombstoned blobs removed |
| `retained` | candidates deliberately left for a later pass |
| `deferred` | non-conforming names skipped and left untouched |
| `already_absent` | eligible entries whose bytes were already gone |
| `evidence_digest` | digest binding the counts and bounds |

No path, digest, owner, tenant, artifact id or lease id is returned. The sweep
accepts no caller path, principal, digest list, callback or database handle;
the protected root and the shared writer are bound once at host composition
(`bind_sweep`), and a sweeper root that differs from the configured artifact
root is refused.

## Deliberate limits

* `SQLiteStorage.artifacts` does not yet bind a sweeper; the host calls
  `bind_sweep(ArtifactByteSweeper.open(root))` on the principal-bound store.
  Threading it through `SQLiteStorage.open` belongs to the host-composition
  unit.
* The sweep is explicit and bounded: no timer, daemon, background task,
  network call or queue. Calling it again is safe and idempotent.
* Tombstones are retained indefinitely as deletion evidence; no retention
  policy or metadata compaction is implemented here.
* No backup, restore admission, manifest or migration change is included, and
  the migration checksums are untouched.
* Blocking filesystem and SQLite work runs on the writer thread; there is no
  additional concurrency inside one sweep.
