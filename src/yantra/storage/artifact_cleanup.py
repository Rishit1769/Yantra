"""Bounded local artifact sweep for orphan bytes and eligible tombstones.

Scope
-----
This module is the cleanup half of the approved artifact transaction protocol
(dream_build.md §12.1, §12.8). One call:

* takes an exclusive writer transaction on the shared single-writer SQLite
  connection, so no compliant publication, tombstone or lease acquisition can
  commit while deletion decisions are made and applied;
* reclaims unpublished staging files (``.stage-*.partial``) after the
  caller's grace. These private temporary names never serve as artifact
  content addresses or lease targets;
* reclaims content-addressed blobs only when the store-wide cleanup verdict for
  that exact digest is eligible: at least one tombstone, no active reference
  from any owner or tenant, no live lease, every tombstone older than the
  grace, and no declared deletion dependency (those stay unproven);
* treats a blob with no metadata row as an orphan and removes it only when its
  exact protected entry is older than the grace and no live lease exists for
  that digest;
* removes nothing when the layout, a directory identity, a partition, a node
  identity or the privacy/type/link-count checks fail. Unknown names, side
  files, directories and symlinks are deferred, never removed;
* keeps tombstone metadata rows forever: the database is the durable record of
  what was deleted, so a crash between unlink and the next sweep is retried
  against the same tombstone.

Trust boundary
--------------
* The protected artifact root and the shared writer are host-bound once at
  composition. The sweep accepts no path, root, principal, digest list,
  callback or authority; only a bounded grace and batch limit.
* The trusted clock is sampled on the writer thread inside the command. The
  caller cannot supply, age or backdate ``now``.
* Report values are counts, the observation time, the applied bounds and one
  evidence digest. No path, digest, owner, tenant, lease id or artifact id is
  disclosed.
* Eligibility reuses the same store-wide evidence calculation the lease module
  exposes; undecodable metadata or lease evidence is treated as a blocker and
  defers cleanup instead of being read as absent.

What this module deliberately does not claim
--------------------------------------------
* It does not schedule itself, run periodically, contact another process or
  service, or change backup/restore. It is blocking and runs on the writer
  lane; callers invoke it explicitly with a bounded batch.
* It does not decrement a space accounting ledger, rewrite metadata or revive
  tombstones. Physical deletion is final; the tombstone is retained.
* It cannot make a filesystem unlink atomic with a database commit. A crash
  after unlink but before the transaction ends leaves committed tombstones
  referencing absent bytes: reads are unavailable and the next sweep reports
  the entry as already absent. That is the conservative pending state.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from pydantic import JsonValue

from yantra.core.errors import StorageError
from yantra.core.serialization import canonical_json_digest
from yantra.storage.artifact_bytes import ArtifactByteSweeper
from yantra.storage.artifact_leases import (
    MAX_ORPHAN_GRACE,
    ArtifactLeaseError,
    ArtifactLeaseIntegrityError,
    artifact_digest_has_live_lease,
    evaluate_artifact_cleanup_eligibility_in_transaction,
)

MAX_SWEEP_BATCH: Final = 4096
SWEEP_EVIDENCE_SCHEMA_VERSION: Final = "artifact.sweep/1"

_TOMBSTONE_CANDIDATES: Final = (
    "SELECT digest, MIN(tombstoned_at) AS first_tombstoned"
    " FROM artifact_metadata"
    " WHERE state = 'tombstoned'"
    " GROUP BY digest"
    " HAVING MIN(tombstoned_at) > ?"
    " OR (MIN(tombstoned_at) = ? AND digest > ?)"
    " ORDER BY first_tombstoned, digest"
    " LIMIT ?"
)


# ---------------------------------------------------------------------------
# Errors.
# ---------------------------------------------------------------------------


class ArtifactSweepError(StorageError):
    """Base class for bounded artifact sweep failures; no paths or payloads."""

    code = "artifact_sweep_error"


class ArtifactSweepUnavailable(ArtifactSweepError):
    """The writer boundary or the protected store layout is not available."""

    code = "artifact_sweep_unavailable"


class ArtifactSweepIntegrityError(ArtifactSweepError):
    """Stored or filesystem evidence is inconsistent; nothing further is removed."""

    code = "artifact_sweep_integrity"


# ---------------------------------------------------------------------------
# Public value type.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArtifactSweepReport:
    """Bounded, sanitized result of one sweep.

    Counts are aggregate: no path, digest, owner, tenant, artifact id or lease
    id is carried. ``retained`` covers candidates deliberately left for a later
    sweep (age, references, live leases, dependencies, corrupt evidence or an
    exhausted batch); ``deferred`` covers names the trusted layout checks
    refused to treat as removable entries.
    """

    observed_at: datetime
    orphan_grace: timedelta
    limit: int
    scanned: int
    removed_orphans: int
    removed_tombstoned: int
    retained: int
    deferred: int
    already_absent: int
    evidence_digest: str


# ---------------------------------------------------------------------------
# Validation.
# ---------------------------------------------------------------------------


def _require_grace(value: object) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0) or value > MAX_ORPHAN_GRACE:
        raise ValueError(
            "orphan_grace must be positive and at most"
            f" {MAX_ORPHAN_GRACE.total_seconds():g} seconds"
        )
    return value


def _require_now(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("now must be timezone-aware UTC")
    return value.astimezone(UTC)


def _require_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_SWEEP_BATCH:
        raise ValueError(f"limit must be between 1 and {MAX_SWEEP_BATCH}")
    return value


# ---------------------------------------------------------------------------
# Public surface.
# ---------------------------------------------------------------------------


def sweep_artifact_bytes(
    connection: sqlite3.Connection,
    *,
    sweeper: ArtifactByteSweeper,
    orphan_grace: timedelta,
    now: datetime,
    limit: int,
) -> ArtifactSweepReport:
    """Remove at most ``limit`` orphan or eligible tombstoned blobs.

    Runs in one ``BEGIN EXCLUSIVE`` writer transaction: a compliant publication,
    tombstone or lease write cannot commit between the eligibility recheck and
    the unlink. The caller owns the shared single-writer connection and must
    pass an idle one; this function starts and ends the transaction.

    Corrupt or undecodable stored evidence defers that digest. A missing blob
    is counted as already absent and is not an error. Any layout, identity or
    privacy failure aborts the sweep after a rollback; the durable tombstones
    and any bytes not yet unlinked remain for a later, identical retry.
    """
    grace = _require_grace(orphan_grace)
    observed_at = _require_now(now)
    bound = _require_limit(limit)

    counters = _Counters()
    try:
        with _exclusive_transaction(connection):
            _sweep_staged(
                sweeper, observed_at=observed_at, grace=grace, limit=bound, counters=counters
            )
            _sweep_tombstones(
                connection,
                sweeper,
                observed_at=observed_at,
                grace=grace,
                limit=bound,
                counters=counters,
            )
            _sweep_orphan_content(
                connection,
                sweeper,
                observed_at=observed_at,
                grace=grace,
                limit=bound,
                counters=counters,
            )
    except ArtifactLeaseIntegrityError:
        raise ArtifactSweepIntegrityError("artifact sweep evidence is not decodable") from None

    return ArtifactSweepReport(
        observed_at=observed_at,
        orphan_grace=grace,
        limit=bound,
        scanned=counters.scanned,
        removed_orphans=counters.removed_orphans,
        removed_tombstoned=counters.removed_tombstoned,
        retained=counters.retained,
        deferred=counters.deferred,
        already_absent=counters.already_absent,
        evidence_digest=_evidence_digest(
            observed_at=observed_at,
            grace=grace,
            limit=bound,
            counters=counters,
        ),
    )


# ---------------------------------------------------------------------------
# Sweep phases.
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Counters:
    scanned: int = 0
    removed_orphans: int = 0
    removed_tombstoned: int = 0
    retained: int = 0
    deferred: int = 0
    already_absent: int = 0

    @property
    def removals(self) -> int:
        return self.removed_orphans + self.removed_tombstoned


def _sweep_staged(
    sweeper: ArtifactByteSweeper,
    *,
    observed_at: datetime,
    grace: timedelta,
    limit: int,
    counters: _Counters,
) -> None:
    listing = sweeper.list_staged(limit=limit)
    counters.deferred += listing.deferred
    cutoff = observed_at - grace
    for entry in listing.entries:
        counters.scanned += 1
        if entry.modified_at > cutoff or counters.removals >= limit:
            counters.retained += 1
            continue
        removed = sweeper.remove_staged(entry)
        if removed:
            counters.removed_orphans += 1
        else:
            counters.already_absent += 1


def _sweep_tombstones(
    connection: sqlite3.Connection,
    sweeper: ArtifactByteSweeper,
    *,
    observed_at: datetime,
    grace: timedelta,
    limit: int,
    counters: _Counters,
) -> None:
    """Consider the next page of tombstone digests via a keyset cursor.

    Ordering by ``(first_tombstoned, digest)`` and resuming strictly after the
    previous page means an old tombstone whose bytes are permanently absent can
    never pin the head of the query and starve newer candidates. The cursor is
    host-local to the bound sweeper; a full page keeps it, a short page resets
    it so the next pass wraps and revisits every candidate.
    """
    cursor = sweeper.tombstone_cursor
    after_tombstoned, after_digest = cursor if cursor is not None else ("", "")
    rows = connection.execute(
        _TOMBSTONE_CANDIDATES, (after_tombstoned, after_tombstoned, after_digest, limit)
    ).fetchall()
    candidates = [(str(row[1]), str(row[0])) for row in rows]
    wrapped = len(candidates) < limit
    for _first_tombstoned, digest in candidates:
        counters.scanned += 1
        if counters.removals >= limit:
            counters.retained += 1
            continue
        try:
            verdict = evaluate_artifact_cleanup_eligibility_in_transaction(
                connection,
                digest=digest,
                orphan_grace=grace,
                now=observed_at,
            )
        except (ArtifactLeaseIntegrityError, ArtifactLeaseError):
            counters.retained += 1
            continue
        if not verdict.eligible:
            counters.retained += 1
            continue
        removed = sweeper.remove_content_digest(digest)
        if removed:
            counters.removed_tombstoned += 1
        else:
            counters.already_absent += 1
    sweeper.set_tombstone_cursor(None if wrapped or not candidates else candidates[-1])


def _sweep_orphan_content(
    connection: sqlite3.Connection,
    sweeper: ArtifactByteSweeper,
    *,
    observed_at: datetime,
    grace: timedelta,
    limit: int,
    counters: _Counters,
) -> None:
    listing = sweeper.list_content(limit=limit)
    counters.deferred += listing.deferred
    cutoff = observed_at - grace
    for entry in listing.entries:
        counters.scanned += 1
        if counters.removals >= limit:
            counters.retained += 1
            continue
        if entry.modified_at > cutoff:
            counters.retained += 1
            continue
        reference = connection.execute(
            "SELECT 1 FROM artifact_metadata WHERE digest = ? LIMIT 1",
            (entry.digest,),
        ).fetchone()
        if reference is not None:
            counters.retained += 1
            continue
        try:
            live = artifact_digest_has_live_lease(connection, digest=entry.digest, now=observed_at)
        except ArtifactLeaseIntegrityError:
            counters.retained += 1
            continue
        if live:
            counters.retained += 1
            continue
        removed = sweeper.remove_content(entry)
        if removed:
            counters.removed_orphans += 1
        else:
            counters.already_absent += 1


# ---------------------------------------------------------------------------
# Transaction and evidence.
# ---------------------------------------------------------------------------


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def _exclusive_transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    """One exclusive writer boundary; any failure rolls back every DB change."""
    if connection.in_transaction:
        raise ArtifactSweepUnavailable("artifact sweep requires an idle writer connection")
    try:
        connection.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        raise ArtifactSweepUnavailable("artifact sweep write lock is unavailable") from None
    try:
        yield
    except BaseException:
        _rollback_quietly(connection)
        raise
    else:
        try:
            connection.execute("COMMIT")
        except BaseException:
            _rollback_quietly(connection)
            raise


def _evidence_digest(
    *,
    observed_at: datetime,
    grace: timedelta,
    limit: int,
    counters: _Counters,
) -> str:
    document: dict[str, JsonValue] = {
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "orphan_grace_microseconds": grace // timedelta(microseconds=1),
        "limit": limit,
        "scanned": counters.scanned,
        "removed_orphans": counters.removed_orphans,
        "removed_tombstoned": counters.removed_tombstoned,
        "retained": counters.retained,
        "deferred": counters.deferred,
        "already_absent": counters.already_absent,
    }
    return canonical_json_digest(document, schema_version=SWEEP_EVIDENCE_SCHEMA_VERSION)


__all__ = [
    "ArtifactSweepError",
    "ArtifactSweepIntegrityError",
    "ArtifactSweepReport",
    "ArtifactSweepUnavailable",
    "MAX_SWEEP_BATCH",
    "SWEEP_EVIDENCE_SCHEMA_VERSION",
    "sweep_artifact_bytes",
]
