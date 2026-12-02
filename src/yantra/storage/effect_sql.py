"""Durable SQLite transactions A and B for the effect journal (spec 12.5 / 13.4).

Transaction A is the only commit that happens before a consequential external
call. In one ``BEGIN IMMEDIATE`` transaction it:

* verifies the authenticated principal against the owner/tenant effect binding;
* rejects caller-authored clock drift and a stale policy version or authority
  epoch by comparing the request with a host-trusted ``TrustedAuthority``;
* verifies the supplied lease fence against the host-recorded live lease,
  including its policy/epoch stamp and expiry relative to the trusted clock;
* compares the stored effect digest, policy version, authority epoch, attempt
  sequence and record version so a stale scope or replay is refused;
* consumes one fresh ``GRANTED`` approval exactly once, binding it to the exact
  owner/tenant, run/task, immutable proposal digest, policy version, authority
  epoch and expiry, and records the actual invocation that consumed it;
* for a bounded retry, requires a predecessor attempt carrying durable
  pre-dispatch failure evidence and an independently persisted original retry
  authority, never a still-issued claim or a caller-invented retry budget;
* inserts or advances the logical effect, records the attempt whose claim
  digest is derived from the supplied invocation and claim identifiers, and
  appends one ordered authorization event;
* verifies the persisted claim metadata re-derives the exact claim digest
  before the transaction commits.

Transaction B (``redeem_effect_claim``) is the last commit before the network
boundary is crossed. In one ``BEGIN IMMEDIATE`` transaction it:

* re-checks the authenticated principal against the claim's owner/tenant scope;
* refuses a ``redeemed_at`` that is ahead of the host-trusted clock and
  revalidates the live policy version and authority epoch;
* loads the persisted effect and attempt, rebuilds the exact ``DispatchClaim``
  from persisted metadata and refuses unless its digest and every field match
  the request's claim, so a changed claim cannot redeem;
* revalidates the persisted live lease fence and the claim expiry against the
  trusted clock;
* conditionally flips the attempt ``CLAIMED -> REDEEMED`` exactly once and
  advances the effect ``AUTHORIZED -> IN_PROGRESS`` with ``version + 1``;
* persists one ``OutboundIntent`` row and appends one ordered
  ``effect.redeemed`` event.

The external network call stays outside the transaction. A repeated redemption
never mints a second dispatch permit: the attempt CAS loses and the caller gets
a typed conflict, while the already-persisted outbound intent remains readable
for recovery. Every authoritative read (lease, effect, attempt) is sampled
inside the one write transaction; transaction A samples its lease the same way,
so a lease or state change committed between an out-of-band read and the
transaction cannot be smuggled in. The trusted clock is injected for tests and
is the authority for every expiry decision; ``redeemed_at`` may not be in the
future relative to it.

Only typed metadata and canonical digests are persisted. The raw claim, raw
arguments and credential payloads never reach the database. A failure at any
point rolls the whole transaction back, so an approval debit and the journal
rows commit together or not at all.

Scope
-----
Transactions A and B only. Transaction C (receipt settlement), reconciliation,
recovery and the database writer pool are not implemented here. The host
supplies SQLite connections and seeds the ``effect_journal_lease``,
``effect_journal_approval`` and ``effect_journal_retry_authority`` rows from its
own lease, approval and retry subsystems; this module neither mints leases,
approvals nor retry authority. Writer integration follows once the SQLite
foundation is committed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from yantra.core.errors import StorageConflictError, StorageError
from yantra.core.identity import Principal
from yantra.storage.effect_contract import (
    MAX_EFFECT_ATTEMPTS,
    ApprovalState,
    AttemptState,
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    DispatchClaim,
    DispatchClaimState,
    EffectAttempt,
    EffectBinding,
    EffectState,
    EvidenceKind,
    LeaseFence,
    OutboundIntent,
    RedeemClaimReceipt,
    RedeemClaimRequest,
)
from yantra.tools.policy import CanonicalResource, ResourceKind, proposal_digest

EFFECT_JOURNAL_SCHEMA_VERSION: Final = 3
# Short-lived claim bound; a later redemption must still revalidate fence and
# policy, so this only limits how long an unredeemed claim stays attemptable.
CLAIM_LIFETIME: Final = timedelta(seconds=30)

_AUTHORIZED_EVENT_KIND: Final = "effect.authorized"
_REDEEMED_EVENT_KIND: Final = "effect.redeemed"


class EffectJournalError(StorageError):
    """Base class for effect-journal SQL failures; messages carry no payloads."""

    code = "effect_journal_error"


class EffectJournalInitializationError(EffectJournalError):
    """Effect-journal schema setup failed or the connection is unusable."""

    code = "effect_journal_initialization_error"


class EffectJournalDenied(EffectJournalError):
    """The journal refuses the authorization; no state was changed."""

    code = "effect_journal_denied"


class EffectJournalConflict(StorageConflictError):
    """The journal conflicts with committed state; no state was changed."""

    code = "effect_journal_conflict"


@dataclass(frozen=True, slots=True)
class TrustedAuthority:
    """Host-trusted clock plus live policy version and authority epoch.

    ``now`` must come from the host clock and ``policy_version`` /
    ``authority_epoch`` from the host's live policy state. Transaction A never
    trusts the timestamps or authority values carried inside a caller-built
    ``AuthorizeAttemptRequest``, so a caller cannot back-date an expiry or claim
    an obsolete epoch.
    """

    now: datetime
    policy_version: str
    authority_epoch: int

    def __post_init__(self) -> None:
        if self.now.tzinfo is None or self.now.utcoffset() != timedelta(0):
            raise ValueError("trusted authority time must be timezone-aware UTC")
        if self.authority_epoch < 0:
            raise ValueError("trusted authority epoch must be non-negative")


_EFFECT_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_effect (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    account TEXT,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    effect_class TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_identifier TEXT NOT NULL,
    operation TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    idempotency_reference TEXT,
    state TEXT NOT NULL,
    current_attempt_sequence INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL CHECK (version >= 0),
    binding_digest TEXT NOT NULL,
    effect_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id),
    UNIQUE (owner_id, tenant_id, effect_id)
)
"""

_LEASE_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_lease (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    holder_id TEXT NOT NULL,
    fence INTEGER NOT NULL CHECK (fence >= 1),
    expires_at TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    PRIMARY KEY (owner_id, run_id)
)
"""

_APPROVAL_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_approval (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 0),
    state TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    authority_epoch INTEGER NOT NULL CHECK (authority_epoch >= 0),
    effect_id TEXT,
    invocation_id TEXT,
    consumed_at TEXT,
    PRIMARY KEY (owner_id, approval_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_RETRY_AUTHORITY_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_retry_authority (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    max_attempts INTEGER NOT NULL CHECK (max_attempts >= 1),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_ATTEMPT_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_attempt (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    invocation_id TEXT NOT NULL,
    state TEXT NOT NULL,
    claim_id TEXT NOT NULL,
    claim_digest TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    claim_issued_at TEXT NOT NULL,
    claim_expires_at TEXT NOT NULL,
    fence_holder_id TEXT NOT NULL,
    fence_token INTEGER NOT NULL CHECK (fence_token >= 1),
    fence_expires_at TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    approval_version INTEGER NOT NULL CHECK (approval_version >= 0),
    authorization_digest TEXT NOT NULL,
    evidence_kind TEXT,
    evidence_digest TEXT,
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, sequence),
    UNIQUE (owner_id, invocation_id),
    UNIQUE (owner_id, claim_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_OUTBOUND_INTENT_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_outbound_intent (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_identifier TEXT NOT NULL,
    operation TEXT NOT NULL,
    idempotency_reference TEXT,
    intent_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    UNIQUE (owner_id, invocation_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_EVENT_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_event (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 1),
    effect_id TEXT NOT NULL,
    invocation_id TEXT,
    kind TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, run_id, sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_SCHEMA_STATEMENTS: Final[tuple[str, ...]] = (
    _EFFECT_DDL,
    _LEASE_DDL,
    _APPROVAL_DDL,
    _RETRY_AUTHORITY_DDL,
    _ATTEMPT_DDL,
    _OUTBOUND_INTENT_DDL,
    _EVENT_DDL,
)


def ensure_effect_journal_schema(connection: sqlite3.Connection) -> None:
    """Create the transaction-A tables on an idle connection; idempotent."""
    if connection.in_transaction:
        raise EffectJournalInitializationError("schema setup requires an idle connection")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        row = connection.execute("PRAGMA foreign_keys").fetchone()
        if row is None or int(str(row[0])) != 1:
            raise EffectJournalInitializationError("foreign-key enforcement is unavailable")
        for statement in _SCHEMA_STATEMENTS:
            connection.execute(statement)
    except sqlite3.Error as exc:
        raise EffectJournalInitializationError("effect journal schema setup failed") from exc


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise EffectJournalError("effect journal timestamp is not timezone-aware")
    return parsed.astimezone(UTC)


def _fetch_one(
    connection: sqlite3.Connection, statement: str, parameters: tuple[object, ...]
) -> tuple[object, ...] | None:
    row = connection.execute(statement, parameters).fetchone()
    if row is None:
        return None
    return tuple(row)


def _rollback_quietly(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass


@contextmanager
def _immediate_transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    """One bounded write transaction; any failure rolls back every journal row."""
    if connection.in_transaction:
        raise EffectJournalError("authorize requires an idle connection")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise EffectJournalConflict("effect journal write lock is unavailable") from exc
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


def _require_trusted_authority(request: AuthorizeAttemptRequest, trusted: TrustedAuthority) -> None:
    """Reject caller-authored time drift and a stale policy version or epoch."""
    if request.authorized_at != trusted.now:
        raise EffectJournalDenied("authorization time does not match the trusted clock")
    binding = request.effect.binding
    if binding.policy_version != trusted.policy_version:
        raise EffectJournalDenied("effect policy version is stale")
    if binding.authority_epoch != trusted.authority_epoch:
        raise EffectJournalDenied("effect authority epoch is stale")


def _require_live_lease_for(
    connection: sqlite3.Connection,
    binding: EffectBinding,
    lease_fence: LeaseFence,
    trusted: TrustedAuthority,
) -> None:
    """Verify a persisted live lease against a binding and fence snapshot."""
    row = _fetch_one(
        connection,
        "SELECT tenant_id, holder_id, fence, expires_at, policy_version, authority_epoch"
        " FROM effect_journal_lease WHERE owner_id = ? AND run_id = ?",
        (str(binding.owner_id), str(binding.run_id)),
    )
    if row is None:
        raise EffectJournalDenied("lease fence is not live for this run")
    tenant_id, holder_id, fence_token, expires_at, policy_version, authority_epoch = row
    if str(tenant_id) != str(binding.tenant_id):
        raise EffectJournalDenied("lease fence is not live for this run")
    stored_fence = lease_fence
    if str(holder_id) != str(stored_fence.holder_id) or int(str(fence_token)) != stored_fence.fence:
        raise EffectJournalDenied("lease fence does not match the live lease")
    if str(policy_version) != trusted.policy_version:
        raise EffectJournalDenied("lease policy version is stale")
    if int(str(authority_epoch)) != trusted.authority_epoch:
        raise EffectJournalDenied("lease authority epoch is stale")
    stored_expiry = _parse_utc(str(expires_at))
    if stored_expiry != stored_fence.expires_at:
        raise EffectJournalDenied("lease fence does not match the live lease")
    if stored_expiry <= trusted.now:
        raise EffectJournalDenied("lease fence has expired")


def _require_live_lease(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    trusted: TrustedAuthority,
) -> None:
    _require_live_lease_for(connection, request.effect.binding, request.lease_fence, trusted)


def _assert_identifiers_unused(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
    claim_id: UUID,
) -> None:
    row = _fetch_one(
        connection,
        "SELECT 1 FROM effect_journal_attempt"
        " WHERE owner_id = ? AND (invocation_id = ? OR claim_id = ?) LIMIT 1",
        (
            str(request.effect.binding.owner_id),
            str(invocation_id),
            str(claim_id),
        ),
    )
    if row is not None:
        raise EffectJournalConflict("invocation or claim identifier is already recorded")


def _prepare_effect(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
    claim_id: UUID,
) -> int:
    """Insert a new effect or advance an existing one; return the attempt sequence."""
    expected = request.effect
    binding = expected.binding
    row = _fetch_one(
        connection,
        "SELECT tenant_id, effect_digest, state, current_attempt_sequence, version"
        " FROM effect_journal_effect WHERE owner_id = ? AND effect_id = ?",
        (str(binding.owner_id), str(expected.effect_id)),
    )
    now_text = _utc_text(request.authorized_at)

    if row is None:
        if request.expected_version != 0 or expected.state is not EffectState.PROPOSED:
            raise EffectJournalConflict("effect version conflict")
        if expected.current_attempt_sequence != 0:
            raise EffectJournalConflict("effect version conflict")
        _assert_identifiers_unused(connection, request, invocation_id, claim_id)
        connection.execute(
            "INSERT INTO effect_journal_effect ("
            " owner_id, tenant_id, effect_id, run_id, task_id, account,"
            " policy_version, authority_epoch, effect_class, target_kind,"
            " target_identifier, operation, proposal_digest, idempotency_reference,"
            " state, current_attempt_sequence, version, binding_digest, effect_digest,"
            " created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(binding.owner_id),
                str(binding.tenant_id),
                str(expected.effect_id),
                str(binding.run_id),
                str(binding.task_id),
                binding.account,
                binding.policy_version,
                binding.authority_epoch,
                expected.effect_class.value,
                expected.target.kind.value,
                expected.target.identifier,
                expected.operation,
                expected.proposal_digest,
                expected.idempotency_reference,
                EffectState.AUTHORIZED.value,
                1,
                1,
                binding.digest(),
                expected.digest(),
                now_text,
                now_text,
            ),
        )
        return 1

    tenant_id, stored_digest, stored_state, stored_sequence, stored_version = row
    if str(tenant_id) != str(binding.tenant_id):
        raise EffectJournalDenied("stored effect belongs to a different tenant scope")
    if str(stored_digest) != expected.digest():
        raise EffectJournalDenied("stored effect binding does not match the requested scope")
    if int(str(stored_version)) != request.expected_version:
        raise EffectJournalConflict("effect version conflict")
    if expected.state is not EffectState.AUTHORIZED:
        raise EffectJournalConflict("effect attempt state conflict")
    if int(str(stored_sequence)) != expected.current_attempt_sequence:
        raise EffectJournalConflict("effect attempt state conflict")
    if str(stored_state) != EffectState.AUTHORIZED.value:
        raise EffectJournalConflict("effect attempt state conflict")
    if int(str(stored_sequence)) >= MAX_EFFECT_ATTEMPTS:
        raise EffectJournalConflict("effect attempt budget is exhausted")

    _assert_identifiers_unused(connection, request, invocation_id, claim_id)
    next_sequence = int(str(stored_sequence)) + 1
    cursor = connection.execute(
        "UPDATE effect_journal_effect"
        " SET state = ?, current_attempt_sequence = ?, version = version + 1, updated_at = ?"
        " WHERE owner_id = ? AND effect_id = ? AND tenant_id = ? AND version = ?",
        (
            EffectState.AUTHORIZED.value,
            next_sequence,
            now_text,
            str(binding.owner_id),
            str(expected.effect_id),
            str(binding.tenant_id),
            request.expected_version,
        ),
    )
    if cursor.rowcount != 1:
        raise EffectJournalConflict("effect version conflict")
    return next_sequence


def _require_retry_basis(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    trusted: TrustedAuthority,
    next_sequence: int,
) -> None:
    """Prove a retry is backed by failure evidence and original retry authority.

    A retry is only permitted when the immediately preceding attempt reached a
    durable ``PRE_DISPATCH_FAILED`` settlement with trusted executor evidence, and
    the request's retry authority matches the original authority persisted under
    this effect. A still-issued claim, an unsettled attempt, or a caller-invented
    retry budget can never authorize a new dispatch.
    """
    binding = request.effect.binding
    predecessor_row = _fetch_one(
        connection,
        "SELECT state, evidence_kind, evidence_digest"
        " FROM effect_journal_attempt"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ? AND sequence = ?",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(request.effect.effect_id),
            request.effect.current_attempt_sequence,
        ),
    )
    if predecessor_row is None:
        raise EffectJournalDenied("retry requires a recorded predecessor attempt")
    predecessor_state, evidence_kind, evidence_digest = predecessor_row
    if str(predecessor_state) != AttemptState.PRE_DISPATCH_FAILED.value:
        raise EffectJournalDenied("retry requires durable pre-dispatch failure evidence")
    if str(evidence_kind) != EvidenceKind.PRE_DISPATCH_FAILED.value or not evidence_digest:
        raise EffectJournalDenied("retry requires durable pre-dispatch failure evidence")

    authority = request.retry_authority
    if authority is None:
        raise EffectJournalDenied("retry requires explicit retry authority")
    bound_digest = proposal_digest(request.proposal, binding.policy_version)
    stored_row = _fetch_one(
        connection,
        "SELECT tenant_id, proposal_digest, policy_version, max_attempts, expires_at"
        " FROM effect_journal_retry_authority WHERE owner_id = ? AND effect_id = ?",
        (str(binding.owner_id), str(request.effect.effect_id)),
    )
    if stored_row is None:
        raise EffectJournalDenied("retry requires persisted original retry authority")
    stored_tenant, stored_digest, stored_policy, stored_max, stored_expiry = stored_row
    if str(stored_tenant) != str(binding.tenant_id):
        raise EffectJournalDenied("retry authority belongs to a different tenant scope")
    if (
        str(stored_digest) != authority.proposal_digest
        or str(stored_policy) != authority.policy_version
        or int(str(stored_max)) != authority.max_attempts
        or _parse_utc(str(stored_expiry)) != authority.expires_at
    ):
        raise EffectJournalDenied("retry authority does not match the original authorization")
    if str(stored_policy) != trusted.policy_version:
        raise EffectJournalDenied("retry authority policy version is stale")
    if str(stored_digest) != bound_digest:
        raise EffectJournalDenied("retry authority does not bind the exact proposal")
    if int(str(stored_max)) > MAX_EFFECT_ATTEMPTS:
        raise EffectJournalDenied("retry authority exceeds the attempt ceiling")
    if _parse_utc(str(stored_expiry)) <= trusted.now:
        raise EffectJournalDenied("retry authority has expired")
    if next_sequence > int(str(stored_max)):
        raise EffectJournalDenied("retry authority is exhausted")


def _consume_or_confirm_approval(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    attempt_sequence: int,
    invocation_id: UUID,
    trusted: TrustedAuthority,
) -> datetime:
    """Consume a fresh approval once, or confirm the original debit for a retry.

    Returns the persisted approval expiry so the claim is bounded by the stored
    grant rather than a caller-supplied timestamp.
    """
    binding = request.effect.binding
    approval = request.approval
    bound_digest = proposal_digest(request.proposal, binding.policy_version)
    row = _fetch_one(
        connection,
        "SELECT tenant_id, version, state, expires_at, effect_id, run_id, task_id,"
        " proposal_digest, policy_version, authority_epoch"
        " FROM effect_journal_approval WHERE owner_id = ? AND approval_id = ?",
        (str(binding.owner_id), str(approval.approval_id)),
    )
    if row is None:
        raise EffectJournalDenied("approval is not available")
    (
        tenant_id,
        version,
        state,
        expires_text,
        consumed_effect,
        run_id,
        task_id,
        stored_proposal_digest,
        stored_policy,
        stored_epoch,
    ) = row
    if str(tenant_id) != str(binding.tenant_id):
        raise EffectJournalDenied("approval is not available")
    if str(run_id) != str(binding.run_id) or str(task_id) != str(binding.task_id):
        raise EffectJournalDenied("approval is not bound to this run and task")
    if str(stored_proposal_digest) != bound_digest:
        raise EffectJournalDenied("approval does not bind the exact proposal and account")
    if str(stored_policy) != trusted.policy_version:
        raise EffectJournalDenied("approval policy version is stale")
    if int(str(stored_epoch)) != trusted.authority_epoch:
        raise EffectJournalDenied("approval authority epoch is stale")
    expires = _parse_utc(str(expires_text))
    if expires <= trusted.now:
        raise EffectJournalDenied("approval has expired")

    if attempt_sequence == 1:
        if str(state) == ApprovalState.CONSUMED.value:
            raise EffectJournalConflict("approval has already been consumed")
        if str(state) != ApprovalState.GRANTED.value:
            raise EffectJournalDenied("approval is not available")
        if int(str(version)) != approval.version:
            raise EffectJournalConflict("approval version conflict")
        now_text = _utc_text(trusted.now)
        cursor = connection.execute(
            "UPDATE effect_journal_approval"
            " SET state = ?, version = version + 1, effect_id = ?, invocation_id = ?,"
            " consumed_at = ?"
            " WHERE owner_id = ? AND approval_id = ? AND tenant_id = ?"
            " AND state = ? AND version = ? AND expires_at > ?",
            (
                ApprovalState.CONSUMED.value,
                str(request.effect.effect_id),
                str(invocation_id),
                now_text,
                str(binding.owner_id),
                str(approval.approval_id),
                str(binding.tenant_id),
                ApprovalState.GRANTED.value,
                approval.version,
                now_text,
            ),
        )
        if cursor.rowcount != 1:
            raise EffectJournalConflict("approval version conflict")
        return expires

    if str(state) != ApprovalState.CONSUMED.value:
        raise EffectJournalDenied("retry requires the original consumed approval")
    if str(consumed_effect) != str(request.effect.effect_id):
        raise EffectJournalConflict("approval was consumed by another effect")
    if int(str(version)) != approval.version + 1:
        raise EffectJournalConflict("approval version conflict")
    return expires


def _build_claim(
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
    claim_id: UUID,
    attempt_sequence: int,
    issued_at: datetime,
    approval_expires_at: datetime,
) -> DispatchClaim:
    """Derive the exact claim from trusted input and persisted grant bounds."""
    claim_expiry = min(
        issued_at + CLAIM_LIFETIME,
        request.lease_fence.expires_at,
        approval_expires_at,
    )
    return DispatchClaim(
        claim_id=claim_id,
        effect_id=request.effect.effect_id,
        invocation_id=invocation_id,
        attempt_sequence=attempt_sequence,
        binding=request.effect.binding,
        proposal_digest=request.effect.proposal_digest,
        lease_fence=request.lease_fence,
        issued_at=issued_at,
        expires_at=claim_expiry,
    )


def _insert_attempt(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    claim: DispatchClaim,
) -> None:
    binding = request.effect.binding
    connection.execute(
        "INSERT INTO effect_journal_attempt ("
        " owner_id, tenant_id, effect_id, sequence, invocation_id, state, claim_id,"
        " claim_digest, proposal_digest, claim_issued_at, claim_expires_at,"
        " fence_holder_id, fence_token, fence_expires_at, approval_id,"
        " approval_version, authorization_digest, recorded_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(request.effect.effect_id),
            claim.attempt_sequence,
            str(claim.invocation_id),
            AttemptState.CLAIMED.value,
            str(claim.claim_id),
            claim.digest(),
            claim.proposal_digest,
            _utc_text(claim.issued_at),
            _utc_text(claim.expires_at),
            str(claim.lease_fence.holder_id),
            claim.lease_fence.fence,
            _utc_text(claim.lease_fence.expires_at),
            str(request.approval.approval_id),
            request.approval.version,
            request.digest(),
            _utc_text(request.authorized_at),
            _utc_text(request.authorized_at),
        ),
    )


def _verify_persisted_claim(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    claim: DispatchClaim,
) -> None:
    """Prove the stored metadata re-derives the exact claim digest."""
    row = _fetch_one(
        connection,
        "SELECT claim_id, invocation_id, sequence, proposal_digest, claim_issued_at,"
        " claim_expires_at, fence_holder_id, fence_token, fence_expires_at, claim_digest"
        " FROM effect_journal_attempt WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
        (
            str(request.effect.binding.owner_id),
            str(request.effect.effect_id),
            claim.attempt_sequence,
        ),
    )
    if row is None:
        raise EffectJournalError("dispatch claim was not persisted")
    (
        stored_claim_id,
        stored_invocation_id,
        stored_sequence,
        stored_proposal_digest,
        stored_issued_at,
        stored_expires_at,
        stored_holder,
        stored_fence,
        stored_fence_expiry,
        stored_claim_digest,
    ) = row
    if (
        str(stored_claim_id) != str(claim.claim_id)
        or str(stored_invocation_id) != str(claim.invocation_id)
        or int(str(stored_sequence)) != claim.attempt_sequence
        or str(stored_proposal_digest) != claim.proposal_digest
        or _parse_utc(str(stored_issued_at)) != claim.issued_at
        or _parse_utc(str(stored_expires_at)) != claim.expires_at
        or str(stored_holder) != str(claim.lease_fence.holder_id)
        or int(str(stored_fence)) != claim.lease_fence.fence
        or _parse_utc(str(stored_fence_expiry)) != claim.lease_fence.expires_at
        or str(stored_claim_digest) != claim.digest()
    ):
        raise EffectJournalError("persisted dispatch claim does not match the authorized input")


def _append_event(
    connection: sqlite3.Connection,
    *,
    binding: EffectBinding,
    effect_id: UUID,
    invocation_id: UUID,
    kind: str,
    evidence_digest: str,
    created_at: datetime,
) -> int:
    """Append one ordered ``(owner, run)`` event and return its sequence."""
    row = _fetch_one(
        connection,
        "SELECT COALESCE(MAX(sequence), 0) FROM effect_journal_event"
        " WHERE owner_id = ? AND run_id = ?",
        (str(binding.owner_id), str(binding.run_id)),
    )
    next_sequence = 1 if row is None else int(str(row[0])) + 1
    connection.execute(
        "INSERT INTO effect_journal_event ("
        " owner_id, tenant_id, run_id, sequence, effect_id, invocation_id, kind,"
        " evidence_digest, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(binding.run_id),
            next_sequence,
            str(effect_id),
            str(invocation_id),
            kind,
            evidence_digest,
            _utc_text(created_at),
        ),
    )
    return next_sequence


def _append_authorization_event(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
) -> int:
    return _append_event(
        connection,
        binding=request.effect.binding,
        effect_id=request.effect.effect_id,
        invocation_id=invocation_id,
        kind=_AUTHORIZED_EVENT_KIND,
        evidence_digest=request.digest(),
        created_at=request.authorized_at,
    )


def authorize_effect_attempt(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
    claim_id: UUID,
    trusted: TrustedAuthority,
) -> AuthorizeAttemptReceipt:
    """Commit transaction A and return the authorized attempt and claim shape.

    ``trusted`` supplies the host clock and live policy/epoch so caller-authored
    timestamps or authority values cannot weaken expiry or staleness checks.
    ``invocation_id`` and ``claim_id`` are trusted host-generated identifiers;
    the persisted claim digest is re-derived from them and must match before
    commit. On any failure nothing is consumed and no journal row is written.
    """
    binding = request.effect.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the effect journal scope")
    _require_trusted_authority(request, trusted)

    try:
        with _immediate_transaction(connection):
            _require_live_lease(connection, request, trusted)
            if request.effect.current_attempt_sequence >= 1:
                _require_retry_basis(
                    connection,
                    request,
                    trusted,
                    request.effect.current_attempt_sequence + 1,
                )
            attempt_sequence = _prepare_effect(connection, request, invocation_id, claim_id)
            approval_expires_at = _consume_or_confirm_approval(
                connection, request, attempt_sequence, invocation_id, trusted
            )
            claim = _build_claim(
                request,
                invocation_id,
                claim_id,
                attempt_sequence,
                trusted.now,
                approval_expires_at,
            )
            _insert_attempt(connection, request, claim)
            _verify_persisted_claim(connection, request, claim)
            event_sequence = _append_authorization_event(connection, request, invocation_id)
            receipt = AuthorizeAttemptReceipt(
                committed_version=request.expected_version + 1,
                effect_state=EffectState.AUTHORIZED,
                attempt=EffectAttempt(
                    invocation_id=claim.invocation_id,
                    effect_id=claim.effect_id,
                    sequence=claim.attempt_sequence,
                    state=AttemptState.CLAIMED,
                    claim_digest=claim.digest(),
                    recorded_at=request.authorized_at,
                    updated_at=request.authorized_at,
                ),
                claim=claim,
                event_sequence=event_sequence,
            )
        return receipt
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


def _rebuild_persisted_claim(
    *,
    binding: EffectBinding,
    effect_id: UUID,
    attempt_sequence: int,
    claim_id: object,
    invocation_id: object,
    claim_digest: object,
    proposal_digest_value: object,
    issued_at: object,
    expires_at: object,
    fence_holder: object,
    fence_token: object,
    fence_expiry: object,
) -> DispatchClaim:
    """Rebuild the exact issued claim from persisted metadata; verify its digest."""
    try:
        claim = DispatchClaim(
            claim_id=UUID(str(claim_id)),
            effect_id=effect_id,
            invocation_id=UUID(str(invocation_id)),
            attempt_sequence=attempt_sequence,
            binding=binding,
            proposal_digest=str(proposal_digest_value),
            lease_fence=LeaseFence(
                holder_id=UUID(str(fence_holder)),
                fence=int(str(fence_token)),
                expires_at=_parse_utc(str(fence_expiry)),
            ),
            issued_at=_parse_utc(str(issued_at)),
            expires_at=_parse_utc(str(expires_at)),
        )
    except (ValueError, TypeError) as exc:
        raise EffectJournalError("persisted claim metadata is invalid") from exc
    if claim.digest() != str(claim_digest):
        raise EffectJournalError("persisted claim digest does not match its metadata")
    return claim


def _insert_outbound_intent(
    connection: sqlite3.Connection,
    binding: EffectBinding,
    intent: OutboundIntent,
) -> None:
    connection.execute(
        "INSERT INTO effect_journal_outbound_intent ("
        " owner_id, tenant_id, effect_id, invocation_id, attempt_sequence,"
        " claim_digest, target_kind, target_identifier, operation,"
        " idempotency_reference, intent_digest, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(intent.effect_id),
            str(intent.invocation_id),
            intent.attempt_sequence,
            intent.claim_digest,
            intent.target.kind.value,
            intent.target.identifier,
            intent.operation,
            intent.idempotency_reference,
            intent.digest(),
            _utc_text(intent.created_at),
        ),
    )


def redeem_effect_claim(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: RedeemClaimRequest,
    sample_authority: Callable[[], TrustedAuthority],
) -> RedeemClaimReceipt:
    """Commit transaction B: redeem one claim and persist outbound intent.

    The claim is reconstructed from persisted metadata, its digest re-derived and
    every field compared with the request, so a changed or forged claim cannot
    redeem. Redemption is a single ``CLAIMED -> REDEEMED`` CAS; a repeated or
    concurrent call never returns a second dispatch permit. The external network
    call happens after this function returns, never inside the transaction.
    The host authority sampler must be local and bounded. It runs after the
    write lock is acquired, so lock contention cannot age a pre-lock sample.
    """
    claim = request.claim
    binding = claim.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the effect journal scope")
    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()
            if request.redeemed_at > trusted.now:
                raise EffectJournalDenied("redemption time is ahead of the trusted clock")
            effect_row = _fetch_one(
                connection,
                "SELECT tenant_id, run_id, task_id, account, policy_version,"
                " authority_epoch, target_kind, target_identifier, operation,"
                " idempotency_reference, proposal_digest, state,"
                " current_attempt_sequence, version"
                " FROM effect_journal_effect WHERE owner_id = ? AND effect_id = ?",
                (str(binding.owner_id), str(request.effect_id)),
            )
            if effect_row is None:
                raise EffectJournalDenied("effect is not recorded")
            (
                effect_tenant,
                stored_run,
                stored_task,
                stored_account,
                stored_policy,
                stored_epoch,
                stored_target_kind,
                stored_target_identifier,
                stored_operation,
                stored_idempotency,
                stored_proposal,
                stored_effect_state,
                stored_current_sequence,
                stored_effect_version,
            ) = effect_row
            if str(effect_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("effect belongs to a different tenant scope")

            attempt_row = _fetch_one(
                connection,
                "SELECT tenant_id, invocation_id, state, claim_id, claim_digest,"
                " proposal_digest, claim_issued_at, claim_expires_at,"
                " fence_holder_id, fence_token, fence_expires_at"
                " FROM effect_journal_attempt"
                " WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
                (str(binding.owner_id), str(request.effect_id), request.attempt_sequence),
            )
            if attempt_row is None:
                raise EffectJournalDenied("attempt is not recorded")
            (
                attempt_tenant,
                stored_invocation,
                stored_attempt_state,
                stored_claim_id,
                stored_claim_digest,
                stored_attempt_proposal,
                stored_issued,
                stored_expires,
                stored_fence_holder,
                stored_fence_token,
                stored_fence_expiry,
            ) = attempt_row
            if str(attempt_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("attempt belongs to a different tenant scope")
            if str(stored_proposal) != str(stored_attempt_proposal):
                raise EffectJournalError("stored attempt proposal does not match the effect")

            try:
                persisted_binding = EffectBinding(
                    owner_id=binding.owner_id,
                    tenant_id=UUID(str(effect_tenant)),
                    run_id=UUID(str(stored_run)),
                    task_id=UUID(str(stored_task)),
                    account=str(stored_account) if stored_account is not None else None,
                    policy_version=str(stored_policy),
                    authority_epoch=int(str(stored_epoch)),
                )
            except (ValueError, TypeError) as exc:
                raise EffectJournalError("persisted effect binding is invalid") from exc

            persisted = _rebuild_persisted_claim(
                binding=persisted_binding,
                effect_id=request.effect_id,
                attempt_sequence=request.attempt_sequence,
                claim_id=stored_claim_id,
                invocation_id=stored_invocation,
                claim_digest=stored_claim_digest,
                proposal_digest_value=stored_attempt_proposal,
                issued_at=stored_issued,
                expires_at=stored_expires,
                fence_holder=stored_fence_holder,
                fence_token=stored_fence_token,
                fence_expiry=stored_fence_expiry,
            )
            if claim != persisted:
                raise EffectJournalConflict("claim does not match the persisted claim")

            if request.expected_policy_version != trusted.policy_version:
                raise EffectJournalDenied("claim policy version is stale")
            if persisted_binding.policy_version != trusted.policy_version:
                raise EffectJournalDenied("claim policy version is stale")
            if persisted_binding.authority_epoch != trusted.authority_epoch:
                raise EffectJournalDenied("claim authority epoch is stale")

            if str(stored_attempt_state) == AttemptState.REDEEMED.value:
                raise EffectJournalConflict("claim has already been redeemed")
            if str(stored_attempt_state) != AttemptState.CLAIMED.value:
                raise EffectJournalConflict("claim is not redeemable in its current state")
            if int(str(stored_current_sequence)) != request.attempt_sequence:
                raise EffectJournalConflict("claim is not the current effect attempt")
            if str(stored_effect_state) != EffectState.AUTHORIZED.value:
                raise EffectJournalConflict("effect state conflict")

            _require_live_lease_for(connection, persisted_binding, request.lease_fence, trusted)

            if persisted.expires_at <= trusted.now:
                raise EffectJournalDenied("claim has expired")

            now_text = _utc_text(trusted.now)
            redeem_cursor = connection.execute(
                "UPDATE effect_journal_attempt SET state = ?, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                " AND sequence = ? AND state = ?",
                (
                    AttemptState.REDEEMED.value,
                    now_text,
                    str(binding.owner_id),
                    str(persisted_binding.tenant_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    AttemptState.CLAIMED.value,
                ),
            )
            if redeem_cursor.rowcount != 1:
                raise EffectJournalConflict("claim has already been redeemed")

            expected_version = int(str(stored_effect_version))
            effect_cursor = connection.execute(
                "UPDATE effect_journal_effect"
                " SET state = ?, version = version + 1, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                " AND state = ? AND current_attempt_sequence = ? AND version = ?",
                (
                    EffectState.IN_PROGRESS.value,
                    now_text,
                    str(binding.owner_id),
                    str(persisted_binding.tenant_id),
                    str(request.effect_id),
                    EffectState.AUTHORIZED.value,
                    request.attempt_sequence,
                    expected_version,
                ),
            )
            if effect_cursor.rowcount != 1:
                raise EffectJournalConflict("effect state conflict")

            intent = OutboundIntent(
                effect_id=request.effect_id,
                invocation_id=persisted.invocation_id,
                attempt_sequence=request.attempt_sequence,
                claim_digest=persisted.digest(),
                target=CanonicalResource(
                    kind=ResourceKind(str(stored_target_kind)),
                    identifier=str(stored_target_identifier),
                ),
                operation=str(stored_operation),
                idempotency_reference=(
                    str(stored_idempotency) if stored_idempotency is not None else None
                ),
                created_at=trusted.now,
            )
            _insert_outbound_intent(connection, persisted_binding, intent)
            _append_event(
                connection,
                binding=persisted_binding,
                effect_id=request.effect_id,
                invocation_id=persisted.invocation_id,
                kind=_REDEEMED_EVENT_KIND,
                evidence_digest=request.digest(),
                created_at=trusted.now,
            )
            receipt = RedeemClaimReceipt(
                committed_version=expected_version + 1,
                effect_state=EffectState.IN_PROGRESS,
                claim_digest=persisted.digest(),
                claim_state=DispatchClaimState.REDEEMED,
                attempt_state=AttemptState.REDEEMED,
                outbound_intent=intent,
            )
        return receipt
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


__all__ = [
    "CLAIM_LIFETIME",
    "EFFECT_JOURNAL_SCHEMA_VERSION",
    "EffectJournalConflict",
    "EffectJournalDenied",
    "EffectJournalError",
    "EffectJournalInitializationError",
    "TrustedAuthority",
    "authorize_effect_attempt",
    "ensure_effect_journal_schema",
    "redeem_effect_claim",
]
