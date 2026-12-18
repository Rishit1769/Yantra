# PostgreSQL protected-memory hydration

Status: implemented as a **private** module of the optional TypeScript/Prisma
service (`src/memory-hydration.ts`). It is not exported from `index.ts`, not a
route, not a capability and not wired to `POST /v1/memory/search`.
`keywordSearch` stays `false` in `PERSISTENCE_CAPABILITIES`, the default Prisma
store still has no protected retrieval and the route continues to fail closed
with 503. This unit is **not** enabled memory search: a deployment must still
supply (and be separately verified for) a protected content resolver, a
purpose/destination authority and protected payload storage.

No migration, no Prisma schema change, no OpenAPI/route change and no Python
change. `docs/database/memory-storage.md` is unchanged.

## Purpose

`PostgresMemoryCandidateQuery` (`docs/database/postgres-memory-candidate-query.md`)
selects the authorized candidate set for a verified scope: ids, ranking,
epoch/digest/retention evidence and nothing else. This module is the sibling
step that composes that exact evidence with protected content hydration
(dream_build.md 12.6-12.7, 14.2-14.5). Query and hydration have separate
authority bounds; neither can turn candidate metadata into content on its own.

## Seam

```ts
new PostgresMemorySearchStore({ client, authority, resolver })
  .searchMemory(identity, input): Promise<StoredMemorySearchResult>
```

The class implements the existing `MemorySearchStore` port, so a future
deployment composition can inject it without changing the route, the contract
artifact or the capability flags. It is still deliberately unexported from
`index.ts`.

Two host-owned ports are required:

- `MemoryHydrationAuthority.authorizeHydration(identity, candidates)` — decides
  the current `purpose` (≤ 128 chars, no control characters), the `destination`
  (a bounded scheme-prefixed reference) and the exact authorized candidate ids.
  It is consulted for every query, including an empty candidate set, and again
  after hydration for the exact set about to be released. A `null` answer is a
  403; the renewal must repeat the same purpose/destination and still cover
  every hydrated id.
- `ProtectedMemoryContentResolver.resolveProtectedContent(request)` — resolves
  protected payload text for one exact, already-authorized tuple
  `(memoryId, ownerId, tenantId, sourceEpoch, sourceDigest, evidenceDigest,
  purpose, destination)`. The returned envelope must restate the same
  `evidenceDigest`, `purpose` and `destination` (plus the identity tuple); a
  mismatch fails closed. `null` means "no longer available"; an exception means
  "backend unavailable".

The caller supplies only the typed `MemorySearchInput`. It cannot name a
purpose, destination, owner, tenant or candidate set: `parseMemorySearch`
rejects unknown body fields, and the request handed to the resolver is built
entirely from candidate evidence and the host grant.

## Flow (fail closed)

1. Select candidates with `PostgresMemoryCandidateQuery.selectCandidates`.
2. Ask the host authority for `purpose`, `destination` and the exact authorized
   ids. An id outside the live candidate set, a duplicate id, an out-of-bounds
   purpose or a malformed destination is an integrity failure (generic 503).
3. Pre-hydration re-check of the authorized ids against the live schema with a
   fresh `clock_timestamp()` sample: current epoch row, exact
   `(memory_id, owner_id, tenant_id, source_epoch)` retention evidence with the
   record's current retention label, both expiry fences and no applicable
   record or scope-wide tombstone. A candidate that lost any of these between
   selection and this check is dropped.
4. Hydrate only the surviving candidates through the host resolver, one bounded
   call each. A response that misstates the exact identity tuple, epoch,
   `evidenceDigest`, purpose or destination, returns locator-shaped content, or
   exceeds either content ceiling (`MAX_HYDRATION_CONTENT_CHARS` UTF-16 code
   units, `MAX_HYDRATION_CONTENT_BYTES` UTF-8 bytes) fails the whole result
   closed. A resolver exception is a generic 503; a `null` response drops that
   candidate.
5. Re-authorize, after the awaited resolver calls and before any hit is built,
   the exact purpose, destination and hydrated candidate set. When composed as
   the opt-in serving store, host serving admission is confirmed before
   candidate selection and again after step 4 and before step 5; a revocation
   or expiry that happens while that confirmation is awaited is observed by
   step 6's final live database re-check. The HTTP handler verifies and
   minimizes the returned result synchronously, with no further awaited
   serving callback after step 6. A revoked grant, a changed
   purpose/destination, a candidate dropped from the renewal or a malformed
   renewal fails the whole result with a generic 403: content resolved under a
   policy that has since changed is never released.
6. Post-hydration re-check of the hydrated ids with a second database clock
   sample. A tombstone, epoch bump, evidence digest change or expiry observed
   during the fetch or during the serving-admission await drops that candidate —
   deleted derived data never resurfaces.
7. Build `StoredMemorySearchHit`s from the post-check row: DB-authoritative
   `sourceRefs` and `confidence`, the candidate's keyword `score`, a
   deterministic normalized snippet (control characters collapsed, whitespace
   collapsed) bounded per hit by `MAX_MEMORY_SNIPPET_CHARS` (512) and overall by
   `tokenBudget × MEMORY_SNIPPET_CHARS_PER_TOKEN`. `retentionActive` is true only
   because the live evidence/expiry check just passed; `expiresAt` comes from
   the authoritative retention evidence.

The adapter never reads `memory_record.content_ref`, never opens protected
storage itself, never makes an external request and never logs. Errors carry no
query text, record id, locator or content.

## What is still not implemented

- Protected payload storage/retrieval, backup restore ordering and any
  deployment composition that injects these two ports.
- Enabling `keywordSearch`, a capabilities announcement, a route change or a
  contract-artifact change.
- Writer paths (index writes, epoch bumps, tombstone/revocation appends).
- Session-wide event query and lifecycle negotiation.

## Verification

`tests/memory-hydration.test.mjs` drives the adapter against a migrated
PostgreSQL from `scripts/verify-postgres-fixture.sh` (or skips the live cases
when `YANTRA_FIXTURE_POSTGRES_URL` is unset) and covers: DB-authoritative
provenance and bounded normalized snippets; forged resolver identity, epoch,
digest, evidence digest, purpose, destination and locator-shaped content, plus
a multibyte payload over the UTF-8 byte ceiling; out-of-scope/duplicate/
malformed host grants; purpose/destination denial with no fetch; renewal
revocation or change during the fetch (revoked, purpose, destination, dropped
record, malformed) with no content released and a same-policy renewal that does
release; a bounded partial grant; unavailable resolver versus a per-record
`null`; evidence digest change before and during the fetch, epoch bump and
tombstone during the fetch, and an entry deleted after selection; complete
no-leak checks for locators, foreign ids and terms outside a snippet; snippet
character/token bounds. Static assertions pin that the module stays private,
never reads `content_ref`, never logs and derives its purpose/destination from
the host grant.
