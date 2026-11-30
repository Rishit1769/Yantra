# Lineage Contract

Status: implemented in `src/yantra/core/lineage.py`; tested in
`tests/unit/test_v1_lineage.py`. Specification reference: v1.0.0 §3.4 and §27.3.

This module defines typed, immutable provenance records, derived payload lineage,
payload references, configuration epochs and a fail-closed access decision. It
performs no I/O, reads no OS identity and never reads the clock. Callers pass an
already-asserted authenticated owner, resolved current provider policy,
live policy/epoch and an aware `now`.

## Records

`Lineage` is the per-source record a producer declares:

    owner_id, account_id?, source_kind, source_ref, source_version,
    classification, purposes[], destinations[], provider_policy_version,
    expires_at?, deletion_dependency_ids[], content_digest?

`owner_id` is a `UUID` (`uuid.UUID`), the same value carried by
`Principal.owner_id`; free-form identifier strings are rejected. An owner UUID
may begin with a digit, because owner identity is not an identifier pattern.
`source_ref` and `account_id` remain bounded opaque identifier strings.

`source_kind` is always explicit:

- `local` — local-only source; `account_id` must be absent.
- `account` — account-bound source; `account_id` is required.
- `unknown` — provenance is not established; `account_id` must be absent.

`content_digest` is optional and only retained when the caller supplies it. The
runtime never computes or copies a digest automatically.

`DerivedLineage` is the aggregate produced by `derive_lineage`. It keeps the
complete `sources` tuple, in input order, so the account, version, expiry and
deletion dependencies of every input remain inspectable. It is not itself a
`Lineage`; a stored envelope may be referenced by `PayloadRef.lineage_id`.

`PayloadRef` (`ref`, `size`, `media_type`, `lineage_id`, `version`) is metadata
only. It carries no owner, purpose or authority, and passing one to the access
function raises `TypeError`.

## Derivation rules

`derive_lineage(sources)` is pure and deterministic:

- At least one source is required; at most `MAX_SOURCES` (32).
- All sources must share one `owner_id`; otherwise `LineageDerivationError`.
- All sources must declare the same `provider_policy_version`; conflicting
  policy versions cannot be intersected and are rejected.
- `purposes` and `destinations` are the sorted set intersection of the inputs.
  A term absent from any input is absent from the aggregate, so an empty
  intersection grants nothing.
- `expires_at` is the earliest non-null expiry (shortest retention). All-null
  inputs keep no expiry.
- `classification` is the highest severity under §27.3:
  `public < user-private < sensitive < credential`.
- `deletion_dependency_ids` is the sorted union; more than
  `MAX_DEPENDENCIES` (64) is rejected.
- `content_digest` on the aggregate is always `None`.
- `source_kind`/`account_id`: all-local stays `local`; all account-bound with one
  account stays `account`; anything mixed or multi-account becomes `unknown`,
  which prevents authority.

## Access decision

`authorize_lineage_access(lineage, owner_id=..., current_provider_policy_version=...,
purpose=..., destination=..., surface=..., snapshot=..., current=..., now=...)`
returns `AccessDecision(allowed, reasons)`. All arguments after `lineage` are
keyword-only. It denies when any of these hold:

- `OWNER_MISMATCH` — `lineage.owner_id` differs from the authenticated
  `owner_id` supplied by the caller.
- `STALE_AUTHORIZATION` — `current` differs from `snapshot` in `version`
  (rollback), `policy_version`, `grant_version` or `resource_ceiling_version`.
  A fresh live authorization is required; replaying the pinned snapshot cannot
  restore revoked authority.
- `POLICY_VERSION_MISMATCH` — `lineage.provider_policy_version` differs from
  `current_provider_policy_version`. This is an explicit caller input resolved
  from current source/account policy, not `ConfigEpoch.policy_version`; the two
  are compared independently. Policy is checked again on every call.
- `UNKNOWN_PROVENANCE` — `source_kind` is `unknown`.
- `EXPIRED` — `now >= expires_at`; the deadline itself is already expired.
- `PURPOSE_NOT_PERMITTED` / `DESTINATION_NOT_PERMITTED` — the request is outside
  the (intersected) declarations.
- `CREDENTIAL_DISCLOSURE` — credential material on a `model` or `remote`
  surface. Only the `local` surface may proceed, and only with matching
  purpose and destination.

`owner_id` must be a `UUID` (else `TypeError`) and
`current_provider_policy_version` a positive `int` (else `ValueError`). The
caller authenticates the owner and resolves the current provider policy; when it
cannot resolve either, it must deny before calling. This module cannot detect an
identity or policy the caller fails to assert.

`now` and `expires_at` must be timezone-aware: both a `tzinfo` and a concrete
`utcoffset()` are required, so an offset-less `tzinfo` is rejected.

Reasons are emitted in that fixed order, so identical inputs produce identical
results. Values in the payload, reference IDs and digests are never consulted as
authority, and validation messages are bounded and do not echo rejected values.

## Configuration epochs

`ConfigEpoch` is frozen with typed integer versions:

    version, schema_version, preference_digest (lowercase hex),
    policy_version, grant_version, resource_ceiling_version

A change to `policy_version`, `grant_version` or `resource_ceiling_version` (or a
`version` rollback) makes a pinned authorization stale. A preference update
alone changes only `preference_digest` and does not invalidate a pinned run.

## Boundaries and limitations

- No storage, hydration, dispatch, model-context or network wiring exists here.
  Later hydration/dispatch work must call these controls and verify the actual
  boundaries.
- The caller is trusted to assert the authenticated `owner_id`,
  `current_provider_policy_version` and `current` epoch from live state. This
  module cannot detect a revocation, identity change or policy change that the
  caller fails to report; passing the pinned epoch as `current` defeats replay
  protection.
- Credential material is denied for model and remote surfaces. Local handling is
  still gated by purpose and destination and does not authorize persistence.
- Mixed local/account or multi-account aggregation degrades to `unknown` rather
  than guessing a narrower scope.
