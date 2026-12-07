"""Durable SQLite transactions A, B and C for the effect journal (spec 12.5 / 13.4).

Transaction A records the authorized attempt before transaction B redeems
its dispatch claim. In one ``BEGIN IMMEDIATE`` transaction it:

* verifies the authenticated principal against the owner/tenant effect binding;
* samples the host clock and live policy/version inside the write transaction and
  rejects a caller clock ahead of it, so a pre-lock snapshot cannot be aged and a
  caller cannot back-date an expiry;
* rejects a logical effect whose target or operation is not the exact approved
  proposal resource and tool name before any approval is consumed;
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
* persists a host-verified original retry grant only with the first attempt,
  atomically with the approval debit, and refuses a late, stale, inflated or
  mismatched grant;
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
* refuses a claim that a restore reconciliation already invalidated, re-reading
  the durable invalidation row inside the same write transaction so a stale
  worker cannot reuse it after the restored snapshot is reconciled;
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
inside the one write transaction; transaction A also samples its clock,
policy and epoch under the same ``BEGIN IMMEDIATE`` lock, so a snapshot taken
before the lock cannot be aged by lock contention and a state change committed
between an out-of-band read and the transaction cannot be smuggled in. Both
samplers must be host-local and bounded: they read process state only and never
perform I/O, so sampling cannot stall the write lock. The trusted clock is
injected for tests and is the authority for every expiry decision; the
caller-supplied ``authorized_at`` / ``redeemed_at`` may not be in the future
relative to it and never extends an expiry.

Only typed metadata and canonical digests are persisted. The raw claim, raw
arguments and credential payloads never reach the database. A failure at any
point rolls the whole transaction back, so an approval debit and the journal
rows commit together or not at all.

Transaction C (``settle_effect_attempt``) is the receipt commit after the
external call. In one ``BEGIN IMMEDIATE`` transaction it:

* re-checks the authenticated principal against the persisted owner/tenant
  scope and rebuilds the exact ``EffectBinding`` from persisted metadata;
* requires the attempt to have a committed outbound intent whose claim digest
  matches, and refuses evidence observed before that intent committed, so only
  a real dispatch record can be settled;
* rebuilds the persisted attempt identity and requires the request to carry the
  exact invocation, claim digest, attempt state and effect version, then
  validates the attempt and effect transitions;
* CAS-settles the attempt to ``RECEIPT_RECORDED`` and advances the effect to the
  state implied by the receipt outcome with ``version + 1``;
* commits the minimal receipt, the normalized observation, one ordered
  ``effect.settled`` event and, only for a fully accepted or confirmed outcome,
  the versioned next batch cursor;
* consumes exactly one batch slot: the cursor may move only from its committed
  position to the next one, and the proposal digest recorded at the prior
  position must equal the settled effect's proposal digest;
* replays a byte-identical request as the committed result before judging live
  authority, and refuses a changed receipt, claim or continuation.

Settlement is a trusted internal seam: it is not exposed through a public or CLI
surface, and a caller cannot settle an attempt that never recorded durable
outbound intent. When the live policy version or authority epoch has moved past
the effect's original binding, evidence that already occurred is still
persisted under that original scoped binding, but the batch cursor is frozen and
no advancement or dispatch is enabled. A partial, failed or unknown receipt
never advances the batch cursor: the uncertainty is preserved for reconciliation
instead of letting a batch skip past an effect whose outcome is unproven.

A verified pre-dispatch failure at the after-A/before-B crash boundary is the
fourth commit (``record_pre_dispatch_failure``). In one ``BEGIN IMMEDIATE``
transaction it:

* re-checks the authenticated principal against the persisted owner/tenant and
  rebuilds the exact ``EffectBinding`` from persisted metadata;
* samples the host-trusted clock, live policy version and authority epoch under
  the write lock and revalidates the persisted live lease fence;
* loads the exact attempt, rebuilds its ``DispatchClaim`` from persisted
  metadata and refuses unless the supplied claim digest, invocation and attempt
  sequence are the persisted ones;
* refuses unless the attempt is still ``CLAIMED``, the effect is the current
  ``AUTHORIZED`` effect at the expected version, and no outbound intent row
  exists for that attempt — so only the provable after-A/before-B case can be
  revoked and a redeemed claim can never be relabelled as a non-dispatch;
* bounds the executor's evidence to the claim's issuance and the trusted clock,
  flips ``CLAIMED -> PRE_DISPATCH_FAILED`` once by CAS, persists the bounded
  evidence, advances the effect version without leaving ``AUTHORIZED`` and
  appends one ordered ``effect.pre_dispatch_failed`` event.

The logical effect stays ``AUTHORIZED`` so a bounded retry can be admitted, but
this commit mints nothing: the retry still needs the retry authority that was
persisted with the original authorization, which transaction A revalidates.
Anything at or after redemption is unknown until a trusted executor proves no
request left the host, and that classification belongs to the host lifecycle.

Two narrow internal writers provision the authority those transactions consume:

* ``persist_trusted_approval`` records one host-bound ``ApprovalRequest`` and
  its ``ApprovalDecision`` as a ``GRANTED`` row after proving the authenticated
  principal, the exact invocation, proposal, policy version and authority
  epoch, the approver's complete identity, the bound preview digest and a live
  deadline. It stores typed facts and digests only — never the preview, the
  arguments or any credential payload — and inserts the immutable approval id
  once, so a consumed grant is never reset or replayed.
* ``provision_lease_fence`` and its rotation request insert or advance one
  ``(owner, run)`` lease fence by exactly one token under an
  ``expected_fence`` CAS, with a bounded future expiry and the live policy
  version and authority epoch. A lease held live by another host cannot be
  taken over, and an expired fence is only advanced, never reactivated.

Both writers sample the host authority after ``BEGIN IMMEDIATE`` and never
mint retry authority: a retry still requires the retry authority persisted with
the original authorization. That grant enters the journal only through the
optional ``original_retry_grant`` argument of transaction A: the host
authenticates it independently and transaction A persists it once, atomically
with the first approval debit, so a later verified non-dispatch can retry. A
grant presented for any later attempt, or one that is stale, inflated,
mismatched or already recorded, is refused.

Recovery evidence (``read_effect_recovery_evidence``) is the read-only
companion of those commits. Under one consistent read transaction it loads a
complete, bounded owner/tenant/run snapshot of the persisted effect, attempt,
approval, outbound-intent, settlement, observation, pre-dispatch-evidence and
lease rows, re-derives every stored digest from the persisted metadata, and
classifies each attempt conservatively:

* a granted, never-consumed approval is the before-A boundary;
* a ``CLAIMED`` attempt is unresolved until a dedicated non-dispatch proof
  exists, so a claim is never treated as permission;
* a committed ``pre_dispatch_failed`` proof is the only resolved "no external
  request" evidence;
* a redeemed attempt without a committed receipt stays unknown, and an
  ``accepted`` receipt stays unreconciled rather than completed;
* only ``confirmed``, ``partial``, ``failed`` and proven non-dispatch count as
  resolved outcomes.

The read never writes, never contacts a provider, never replays a claim and
samples no clock: an expired lease or approval is reported as persisted
evidence and judged by the recovery caller. A refused, interrupted, over-limit
or internally inconsistent read raises instead of returning a short or empty
snapshot, so an inaccessible scope can never be mistaken for "no evidence".

Transactions A, B, C, the pre-dispatch proof and the two trusted authority
writers only, plus the read-only recovery snapshot. Provider reconciliation,
recovery runs, protected reconciliation evidence, restore fencing, journal
migrations and the database writer pool are not implemented here. The caller
supplies SQLite connections and the trusted approval/lease inputs; the runtime
trust source that authenticates an original retry grant, retry-authority
provisioning outside transaction A, runtime writer integration and mapping the
snapshot into a recovery proposal remain separate obligations.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, cast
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
    EffectEvidence,
    EffectState,
    EvidenceKind,
    LeaseFence,
    LogicalEffect,
    OutboundIntent,
    ReceiptOutcome,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    RetryAuthority,
    SettleAttemptReceipt,
    SettleAttemptRequest,
    SettlementConflict,
    SettlementReceipt,
    UncertaintyReason,
    canonical_operation,
    effect_contract_digest,
    require_attempt_transition,
    require_claim_transition,
    require_effect_transition,
    settlement_is_exact_replay,
)
from yantra.tools.approvals import (
    ApprovalDecision,
    ApprovalPreview,
    ApprovalRequest,
    ApprovalStatus,
    approval_preview_digest,
)
from yantra.tools.policy import (
    CanonicalResource,
    EffectClass,
    GrantProposal,
    PolicyEffect,
    ResourceKind,
    proposal_digest,
)

EFFECT_JOURNAL_SCHEMA_VERSION: Final = 6
# Short-lived claim bound; a later redemption must still revalidate fence and
# policy, so this only limits how long an unredeemed claim stays attemptable.
CLAIM_LIFETIME: Final = timedelta(seconds=30)
# Upper bound on a provisioned lease expiry relative to the trusted clock, so a
# caller cannot mint an effectively permanent fence.
MAX_LEASE_LIFETIME: Final = timedelta(minutes=15)
# Bounded recovery snapshot sizes. A run read retrieves at most one row more
# than the bound so an over-limit scope is refused instead of truncated.
RECOVERY_EVIDENCE_MAX_EFFECTS: Final = 256
RECOVERY_EVIDENCE_MAX_APPROVALS: Final = 64

_AUTHORIZED_EVENT_KIND: Final = "effect.authorized"
_REDEEMED_EVENT_KIND: Final = "effect.redeemed"
_SETTLED_EVENT_KIND: Final = "effect.settled"
_PRE_DISPATCH_EVENT_KIND: Final = "effect.pre_dispatch_failed"

# Domain separator for the pre-dispatch proof digest. The immutable contract
# enum only discriminates transactions A, B and C, so this record carries its
# own stable tag instead of widening the shared contract.
_PRE_DISPATCH_TRANSACTION: Final = "pre_dispatch_failure"
_SHA256_DIGEST_PATTERN: Final = re.compile(r"[0-9a-f]{64}")

# Only a fully accepted or confirmed outcome may advance a batch cursor; a
# partial, failed or unknown result is preserved for reconciliation instead.
_CURSOR_ADVANCING_OUTCOMES: Final = frozenset({ReceiptOutcome.ACCEPTED, ReceiptOutcome.CONFIRMED})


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
    ``authority_epoch`` from the host's live policy state. Transactions A and B
    call a host-local, bounded sampler for this value *after* acquiring the
    write lock, so a sample taken before lock contention cannot be aged past an
    approval, lease or claim expiry. The caller-authored ``authorized_at`` /
    ``redeemed_at`` values are never trusted for expiry: a back-dated request
    time cannot extend an expiry, and a time ahead of the sampled clock is
    refused outright.
    """

    now: datetime
    policy_version: str
    authority_epoch: int

    def __post_init__(self) -> None:
        if self.now.tzinfo is None or self.now.utcoffset() != timedelta(0):
            raise ValueError("trusted authority time must be timezone-aware UTC")
        if self.authority_epoch < 0:
            raise ValueError("trusted authority epoch must be non-negative")


@dataclass(frozen=True, slots=True)
class PreDispatchFailureRequest:
    """Proof that one claimed effect attempt never crossed the dispatch boundary.

    The request carries the exact persisted authorization identity — binding,
    effect, invocation, attempt sequence and issued claim digest — plus the
    effect version the caller observed, the live lease fence and the trusted
    executor's bounded evidence that no external request left the host. It
    deliberately carries no retry authority: a bounded retry needs the authority
    persisted with the original authorization, never a value supplied here.
    """

    binding: EffectBinding
    effect_id: UUID
    invocation_id: UUID
    attempt_sequence: int
    claim_digest: str
    expected_version: int
    lease_fence: LeaseFence
    evidence: EffectEvidence

    def __post_init__(self) -> None:
        if not 1 <= self.attempt_sequence <= MAX_EFFECT_ATTEMPTS:
            raise ValueError("pre-dispatch attempt sequence is outside the bounded range")
        if self.expected_version < 1:
            raise ValueError("pre-dispatch failure requires a committed authorization version")
        if _SHA256_DIGEST_PATTERN.fullmatch(self.claim_digest) is None:
            raise ValueError("pre-dispatch claim digest must be a canonical sha256 digest")
        if self.evidence.kind is not EvidenceKind.PRE_DISPATCH_FAILED:
            raise ValueError("pre-dispatch failure requires pre-dispatch evidence")
        if not self.evidence.trusted_executor:
            raise ValueError("pre-dispatch failure requires a trusted executor proof")
        if self.evidence.provider_reference is not None:
            raise ValueError("pre-dispatch failure cannot reference a provider message")

    def digest(self) -> str:
        """Return the canonical digest of this non-dispatch proof."""
        return effect_contract_digest(
            {
                "attempt_sequence": self.attempt_sequence,
                "binding_digest": self.binding.digest(),
                "claim_digest": self.claim_digest,
                "effect_id": str(self.effect_id),
                "evidence": {
                    "evidence_digest": self.evidence.evidence_digest,
                    "kind": self.evidence.kind.value,
                    "observed_at": _utc_text(self.evidence.observed_at),
                    "provider_reference": self.evidence.provider_reference,
                    "trusted_executor": self.evidence.trusted_executor,
                },
                "expected_version": self.expected_version,
                "invocation_id": str(self.invocation_id),
                "lease_fence": {
                    "expires_at": _utc_text(self.lease_fence.expires_at),
                    "fence": self.lease_fence.fence,
                    "holder_id": str(self.lease_fence.holder_id),
                },
                "transaction": _PRE_DISPATCH_TRANSACTION,
            }
        )


@dataclass(frozen=True, slots=True)
class PreDispatchFailureReceipt:
    """Committed proof that one claim was revoked before any dispatch."""

    committed_version: int
    claim_digest: str
    event_sequence: int
    evidence: EffectEvidence
    effect_state: EffectState
    attempt_state: AttemptState
    claim_state: DispatchClaimState


@dataclass(frozen=True, slots=True)
class TrustedApprovalGrant:
    """Committed, payload-free approval row written from a trusted decision."""

    approval_id: UUID
    version: int
    state: ApprovalState
    proposal_digest: str
    preview_digest: str
    expires_at: datetime
    provisioned_at: datetime


@dataclass(frozen=True, slots=True)
class OriginalRetryGrant:
    """Host-verified retry authority to persist with the first authorization.

    This is a host/boundary seam, like the trusted approval and lease writers:
    the runtime authenticates the original approved retry budget outside the
    journal (for example from the exact policy decision that authorized the
    effect) and passes it here. Transaction A never derives a grant from a retry
    request, never mints one, and never widens one; it only persists the
    supplied value once, under the exact owner/tenant/effect scope, and every
    later retry must equal the persisted row.

    ``authority.max_attempts`` is the finite attempt ceiling,
    ``authority.expires_at`` is the last usable instant, and
    ``authority.proposal_digest`` / ``authority.policy_version`` bind the
    immutable original authorization.
    """

    owner_id: UUID
    tenant_id: UUID
    effect_id: UUID
    authority: RetryAuthority


@dataclass(frozen=True, slots=True)
class LeaseProvisioningRequest:
    """One host-scoped lease fence insert or rotation with a CAS expectation."""

    binding: EffectBinding
    holder_id: UUID
    expected_fence: int
    expires_at: datetime

    def __post_init__(self) -> None:
        if self.expected_fence < 0:
            raise ValueError("lease fence expectation must be non-negative")
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() != timedelta(0):
            raise ValueError("lease expiry must be timezone-aware UTC")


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
    argument_sha256 TEXT,
    authorization_sha256 TEXT,
    preview_sha256 TEXT,
    approver_principal_id TEXT,
    approver_tenant_id TEXT,
    approver_instance_id TEXT,
    provisioned_at TEXT,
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

_SETTLEMENT_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_settlement (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    outcome TEXT NOT NULL,
    receipt_digest TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    committed_version INTEGER NOT NULL CHECK (committed_version >= 0),
    event_sequence INTEGER NOT NULL CHECK (event_sequence >= 1),
    cursor INTEGER NOT NULL CHECK (cursor >= 0),
    settled_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    UNIQUE (owner_id, invocation_id),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_OBSERVATION_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_observation (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    evidence_kind TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    provider_reference TEXT,
    trusted_executor INTEGER NOT NULL CHECK (trusted_executor IN (0, 1)),
    uncertainty_reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_PREDISPATCH_EVIDENCE_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_predispatch_evidence (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    effect_id TEXT NOT NULL,
    attempt_sequence INTEGER NOT NULL CHECK (attempt_sequence >= 1),
    claim_digest TEXT NOT NULL,
    evidence_kind TEXT NOT NULL CHECK (evidence_kind = 'pre_dispatch_failed'),
    evidence_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    trusted_executor INTEGER NOT NULL CHECK (trusted_executor = 1),
    request_digest TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, effect_id, attempt_sequence),
    FOREIGN KEY (owner_id, tenant_id, effect_id)
        REFERENCES effect_journal_effect (owner_id, tenant_id, effect_id)
)
"""

_BATCH_CONTINUATION_DDL: Final = """
CREATE TABLE IF NOT EXISTS effect_journal_batch_continuation (
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    response_digest TEXT NOT NULL,
    proposal_digests TEXT NOT NULL,
    next_position INTEGER NOT NULL CHECK (next_position >= 0),
    pending_approval_id TEXT,
    version INTEGER NOT NULL CHECK (version >= 1),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, run_id)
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
    _SETTLEMENT_DDL,
    _OBSERVATION_DDL,
    _PREDISPATCH_EVIDENCE_DDL,
    _BATCH_CONTINUATION_DDL,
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


def _require_exact_effect_binding(request: AuthorizeAttemptRequest) -> None:
    """Refuse an effect whose target or operation is not the approved proposal.

    The trusted ``GrantProposal`` is the authority for what may be dispatched:
    its ``resource`` is the exact target and its ``tool_name`` (through
    ``canonical_operation``) is the exact operation. Any other target, or an
    operation reached by translating caller input, is denied before the
    transaction starts, so no approval is consumed and no intent is ever built.
    """
    effect = request.effect
    if effect.target != request.proposal.resource:
        raise EffectJournalDenied("effect target does not match the approved proposal resource")
    if effect.operation != canonical_operation(request.proposal):
        raise EffectJournalDenied("effect operation does not match the approved proposal tool")


def _require_trusted_authority(request: AuthorizeAttemptRequest, trusted: TrustedAuthority) -> None:
    """Reject a caller clock ahead of the host clock and a stale policy or epoch.

    ``authorized_at`` is preserved in the request digest for audit, but it is
    never trusted for expiry: a back-dated caller time cannot satisfy the
    approval, fence or live-policy checks below, which all use ``trusted.now``.
    """
    if request.authorized_at > trusted.now:
        raise EffectJournalDenied("authorization time is ahead of the trusted clock")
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
    now: datetime,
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
    now_text = _utc_text(now)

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


def _require_initial_retry_grant(
    request: AuthorizeAttemptRequest,
    grant: OriginalRetryGrant,
    trusted: TrustedAuthority,
) -> None:
    """Refuse a grant that is not the exact bounded authority for this effect.

    The grant must name the same owner/tenant/effect scope, bind the immutable
    proposal digest and the live policy version, fit inside the contract's
    attempt ceiling and expire after the sampled clock. It is judged under the
    write lock, so a stale policy version or an already-expired grant cannot be
    persisted by back-dating ``authorized_at``.
    """
    binding = request.effect.binding
    if grant.owner_id != binding.owner_id or grant.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("retry authority belongs to a different owner scope")
    if grant.effect_id != request.effect.effect_id:
        raise EffectJournalDenied("retry authority belongs to a different effect")
    authority = grant.authority
    bound_digest = proposal_digest(request.proposal, binding.policy_version)
    if authority.proposal_digest != bound_digest:
        raise EffectJournalDenied("retry authority does not bind the exact proposal")
    if authority.policy_version != binding.policy_version:
        raise EffectJournalDenied("retry authority policy version does not match the authorization")
    if authority.policy_version != trusted.policy_version:
        raise EffectJournalDenied("retry authority policy version is stale")
    if authority.max_attempts > MAX_EFFECT_ATTEMPTS:
        raise EffectJournalDenied("retry authority exceeds the attempt ceiling")
    if authority.expires_at <= trusted.now:
        raise EffectJournalDenied("retry authority has expired")


def _persist_original_retry_grant(
    connection: sqlite3.Connection,
    request: AuthorizeAttemptRequest,
    grant: OriginalRetryGrant,
    approval_expires_at: datetime,
) -> None:
    """Insert the one original grant row for this effect, or refuse.

    The grant may not outlive the approval it was bound into: a retry is only
    admissible while the original approval is still live, so a later expiry is
    an inflated grant rather than a usable one. Exactly one row is stored per
    effect, so a second insertion conflicts instead of widening the budget.
    """
    binding = request.effect.binding
    authority = grant.authority
    if authority.expires_at > approval_expires_at:
        raise EffectJournalDenied("retry authority outlives the original approval")
    existing = _fetch_one(
        connection,
        "SELECT 1 FROM effect_journal_retry_authority WHERE owner_id = ? AND effect_id = ?",
        (str(binding.owner_id), str(request.effect.effect_id)),
    )
    if existing is not None:
        raise EffectJournalConflict("retry authority is already recorded for this effect")
    connection.execute(
        "INSERT INTO effect_journal_retry_authority ("
        " owner_id, tenant_id, effect_id, proposal_digest, policy_version,"
        " max_attempts, expires_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(request.effect.effect_id),
            authority.proposal_digest,
            authority.policy_version,
            authority.max_attempts,
            _utc_text(authority.expires_at),
        ),
    )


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
        "SELECT a.state, EXISTS (SELECT 1 FROM effect_journal_predispatch_evidence p"
        " WHERE p.owner_id = a.owner_id AND p.tenant_id = a.tenant_id"
        " AND p.effect_id = a.effect_id AND p.attempt_sequence = a.sequence"
        " AND p.claim_digest = a.claim_digest AND p.evidence_kind = a.evidence_kind"
        " AND p.evidence_digest = a.evidence_digest AND p.trusted_executor = 1)"
        " AND NOT EXISTS (SELECT 1 FROM effect_journal_outbound_intent i"
        " WHERE i.owner_id = a.owner_id AND i.tenant_id = a.tenant_id"
        " AND i.effect_id = a.effect_id AND i.attempt_sequence = a.sequence)"
        " FROM effect_journal_attempt a"
        " WHERE a.owner_id = ? AND a.tenant_id = ? AND a.effect_id = ? AND a.sequence = ?",
        (
            str(binding.owner_id),
            str(binding.tenant_id),
            str(request.effect.effect_id),
            request.effect.current_attempt_sequence,
        ),
    )
    if predecessor_row is None:
        raise EffectJournalDenied("retry requires a recorded predecessor attempt")
    predecessor_state, has_proof = predecessor_row
    if str(predecessor_state) != AttemptState.PRE_DISPATCH_FAILED.value or has_proof != 1:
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
        " proposal_digest, policy_version, authority_epoch, invocation_id"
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
        pinned_invocation,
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
        if pinned_invocation is not None and str(pinned_invocation) != str(invocation_id):
            raise EffectJournalDenied("approval is bound to a different invocation")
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


def _require_exact_trusted_approval(
    *,
    principal: Principal,
    request: ApprovalRequest,
    decision: ApprovalDecision,
    binding: EffectBinding,
) -> tuple[GrantProposal, ApprovalPreview, str]:
    """Prove the trusted request/decision pair may become one GRANTED row.

    The check is deliberately strict: an approval is a human/boundary grant, so
    an incomplete principal or approver identity, a legacy request without an
    exact dispatch binding, a decision that does not name the actual
    invocation, or a decision whose preview digest does not cover the exact
    proposal and account is refused rather than persisted. Only digests leave
    this function; the preview itself is never stored.
    """
    if (binding.owner_id, binding.tenant_id) != (principal.owner_id, principal.tenant_id):
        raise EffectJournalDenied("effect binding is outside the authenticated approval scope")
    if request.owner_id is None or request.tenant_id is None or request.instance_id is None:
        raise EffectJournalDenied("approval request must bind a complete principal identity")
    if (
        request.owner_id != principal.owner_id
        or request.tenant_id != principal.tenant_id
        or request.instance_id != principal.instance_id
    ):
        raise EffectJournalDenied("approval request does not belong to the authenticated principal")
    if request.run_id != binding.run_id:
        raise EffectJournalDenied("approval request belongs to a different run")

    exact = request.exact_binding
    if exact is None:
        raise EffectJournalDenied("approval requires an exact dispatch binding")
    if exact.principal_id != principal.owner_id:
        raise EffectJournalDenied("exact dispatch binding names a different principal")
    if exact.policy_version != binding.policy_version:
        raise EffectJournalDenied("exact dispatch binding policy version is stale")
    if exact.authority_epoch != binding.authority_epoch:
        raise EffectJournalDenied("exact dispatch binding authority epoch is stale")
    proposal = exact.proposal
    bound_digest = proposal_digest(proposal, binding.policy_version)
    if (
        exact.decision.effect is PolicyEffect.DENY
        or exact.decision.policy_version != exact.policy_version
        or exact.decision.proposal_digest != bound_digest
    ):
        raise EffectJournalDenied("approval decision does not authorize the exact proposal")
    if request.tool_name != proposal.tool_name:
        raise EffectJournalDenied("approval request does not name the exact approved tool")
    if request.required_scopes != proposal.required_scopes:
        raise EffectJournalDenied("approval request does not bind the exact required scopes")
    if request.arguments_sha256 != proposal.arguments_sha256:
        raise EffectJournalDenied("approval request does not bind the exact arguments")
    if proposal.account != binding.account:
        raise EffectJournalDenied("approval proposal account does not match the effect binding")

    preview = request.preview
    if preview is None:
        raise EffectJournalDenied("approval requires the bound transient preview")
    if (
        preview.execution_id != request.invocation_id
        or preview.tool_name != proposal.tool_name
        or preview.tool_version != proposal.tool_version
        or preview.required_scopes != proposal.required_scopes
        or preview.arguments_sha256 != request.arguments_sha256
        or preview.expires_at != request.expires_at
    ):
        raise EffectJournalDenied("approval preview does not bind this invocation")
    if preview.proposal_digest != bound_digest:
        raise EffectJournalDenied("approval preview does not bind the exact proposal")
    if preview.policy_version != binding.policy_version:
        raise EffectJournalDenied("approval preview policy version is stale")
    if preview.authority_epoch != binding.authority_epoch:
        raise EffectJournalDenied("approval preview authority epoch is stale")
    if preview.effect_class is not proposal.effect_class:
        raise EffectJournalDenied("approval preview does not bind the exact effect class")
    if preview.resource_kind is not proposal.resource.kind:
        raise EffectJournalDenied("approval preview does not bind the exact resource")
    if preview.resource != proposal.resource.identifier:
        raise EffectJournalDenied("approval preview does not bind the exact resource")
    if preview.account != proposal.account:
        raise EffectJournalDenied("approval preview does not bind the exact account")

    if decision.request_id != request.request_id:
        raise EffectJournalDenied("approval decision does not reference this request")
    if decision.status is not ApprovalStatus.APPROVED:
        raise EffectJournalDenied("approval decision is not an approval")
    if decision.authorization_sha256 != request.authorization_sha256:
        raise EffectJournalDenied("approval decision does not bind the authorization")
    if decision.execution_id is None or decision.execution_id != request.invocation_id:
        raise EffectJournalDenied("approval decision does not bind the actual invocation")
    if (
        decision.approver_principal_id is None
        or decision.approver_tenant_id is None
        or decision.approver_instance_id is None
    ):
        raise EffectJournalDenied("approval decision must carry a complete approver identity")
    if (
        decision.approver_principal_id != request.owner_id
        or decision.approver_tenant_id != request.tenant_id
        or decision.approver_instance_id != request.instance_id
    ):
        raise EffectJournalDenied("approval decision approver does not match the principal")
    if decision.preview_sha256 is None:
        raise EffectJournalDenied("approval decision must bind the preview digest")
    if decision.preview_sha256 != approval_preview_digest(preview):
        raise EffectJournalDenied("approval decision does not bind the exact preview")
    return proposal, preview, bound_digest


def persist_trusted_approval(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: ApprovalRequest,
    decision: ApprovalDecision,
    binding: EffectBinding,
    sample_authority: Callable[[], TrustedAuthority],
) -> TrustedApprovalGrant:
    """Persist one authenticated, exact, single-use approval grant.

    This is an internal host/boundary writer, never a model or transport entry
    point: it requires a complete ``ApprovalRequest`` identity and a
    ``ApprovalDecision`` that names the actual invocation, the exact preview
    digest and a complete approver identity. The live policy version, authority
    epoch and clock are sampled after ``BEGIN IMMEDIATE``. The row stores typed
    facts and digests only, is inserted exactly once under the immutable
    ``request_id``, and is never reset, re-granted or returned to ``GRANTED`` by
    a later call. Transaction A alone consumes it, binding the same invocation.
    """
    _, preview, bound_digest = _require_exact_trusted_approval(
        principal=principal, request=request, decision=decision, binding=binding
    )
    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()
            if binding.policy_version != trusted.policy_version:
                raise EffectJournalDenied("approval policy version is stale")
            if binding.authority_epoch != trusted.authority_epoch:
                raise EffectJournalDenied("approval authority epoch is stale")
            if request.expires_at <= trusted.now:
                raise EffectJournalDenied("approval deadline has expired")
            existing = _fetch_one(
                connection,
                "SELECT 1 FROM effect_journal_approval WHERE owner_id = ? AND approval_id = ?",
                (str(binding.owner_id), str(request.request_id)),
            )
            if existing is not None:
                raise EffectJournalConflict("approval identifier is already provisioned")
            provenance = _utc_text(trusted.now)
            preview_digest = approval_preview_digest(preview)
            connection.execute(
                "INSERT INTO effect_journal_approval ("
                " owner_id, tenant_id, approval_id, version, state, expires_at,"
                " run_id, task_id, proposal_digest, policy_version, authority_epoch,"
                " effect_id, invocation_id, consumed_at, argument_sha256,"
                " authorization_sha256, preview_sha256, approver_principal_id,"
                " approver_tenant_id, approver_instance_id, provisioned_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(binding.owner_id),
                    str(binding.tenant_id),
                    str(request.request_id),
                    1,
                    ApprovalState.GRANTED.value,
                    _utc_text(request.expires_at),
                    str(binding.run_id),
                    str(binding.task_id),
                    bound_digest,
                    binding.policy_version,
                    binding.authority_epoch,
                    str(request.invocation_id),
                    request.arguments_sha256,
                    request.authorization_sha256,
                    preview_digest,
                    str(request.owner_id),
                    str(request.tenant_id),
                    str(request.instance_id),
                    provenance,
                ),
            )
            grant = TrustedApprovalGrant(
                approval_id=request.request_id,
                version=1,
                state=ApprovalState.GRANTED,
                proposal_digest=bound_digest,
                preview_digest=preview_digest,
                expires_at=request.expires_at,
                provisioned_at=trusted.now,
            )
        return grant
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


def provision_lease_fence(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: LeaseProvisioningRequest,
    sample_authority: Callable[[], TrustedAuthority],
) -> LeaseFence:
    """Insert or monotonically rotate one host lease fence for a run.

    The ``(owner, run)`` row is created with fence ``1`` only when
    ``expected_fence`` is ``0``; every rotation must present the persisted
    token and advances it by exactly one, so an old fence can never be reused or
    revived. A different holder may take over only after the stored lease has
    expired, and a live lease is never stolen. The expiry must be in the future
    and within ``MAX_LEASE_LIFETIME`` of the trusted clock, and the binding's
    policy version and authority epoch must equal the live sampled authority.
    """
    binding = request.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the lease scope")
    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()
            if binding.policy_version != trusted.policy_version:
                raise EffectJournalDenied("lease policy version is stale")
            if binding.authority_epoch != trusted.authority_epoch:
                raise EffectJournalDenied("lease authority epoch is stale")
            if request.expires_at <= trusted.now:
                raise EffectJournalDenied("lease expiry must be in the future")
            if request.expires_at > trusted.now + MAX_LEASE_LIFETIME:
                raise EffectJournalDenied("lease expiry exceeds the bounded lifetime")

            row = _fetch_one(
                connection,
                "SELECT tenant_id, holder_id, fence, expires_at"
                " FROM effect_journal_lease WHERE owner_id = ? AND run_id = ?",
                (str(binding.owner_id), str(binding.run_id)),
            )
            if row is None:
                if request.expected_fence != 0:
                    raise EffectJournalConflict("lease fence conflict")
                connection.execute(
                    "INSERT INTO effect_journal_lease ("
                    " owner_id, tenant_id, run_id, holder_id, fence, expires_at,"
                    " policy_version, authority_epoch"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(binding.owner_id),
                        str(binding.tenant_id),
                        str(binding.run_id),
                        str(request.holder_id),
                        1,
                        _utc_text(request.expires_at),
                        binding.policy_version,
                        binding.authority_epoch,
                    ),
                )
                fence_token = 1
            else:
                tenant_id, holder_id, stored_fence, expires_at = row
                if str(tenant_id) != str(binding.tenant_id):
                    raise EffectJournalDenied("lease belongs to a different tenant scope")
                if int(str(stored_fence)) != request.expected_fence:
                    raise EffectJournalConflict("lease fence conflict")
                if (
                    str(holder_id) != str(request.holder_id)
                    and _parse_utc(str(expires_at)) > trusted.now
                ):
                    raise EffectJournalDenied("lease is live for a different host")
                fence_token = request.expected_fence + 1
                cursor = connection.execute(
                    "UPDATE effect_journal_lease"
                    " SET holder_id = ?, fence = ?, expires_at = ?,"
                    " policy_version = ?, authority_epoch = ?"
                    " WHERE owner_id = ? AND run_id = ? AND tenant_id = ? AND fence = ?",
                    (
                        str(request.holder_id),
                        fence_token,
                        _utc_text(request.expires_at),
                        binding.policy_version,
                        binding.authority_epoch,
                        str(binding.owner_id),
                        str(binding.run_id),
                        str(binding.tenant_id),
                        request.expected_fence,
                    ),
                )
                if cursor.rowcount != 1:
                    raise EffectJournalConflict("lease fence conflict")
            fence = LeaseFence(
                holder_id=request.holder_id,
                fence=fence_token,
                expires_at=request.expires_at,
            )
        return fence
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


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
    now: datetime,
    authorization_digest: str,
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
            authorization_digest,
            _utc_text(now),
            _utc_text(now),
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
    now: datetime,
    authorization_digest: str,
) -> int:
    return _append_event(
        connection,
        binding=request.effect.binding,
        effect_id=request.effect.effect_id,
        invocation_id=invocation_id,
        kind=_AUTHORIZED_EVENT_KIND,
        evidence_digest=authorization_digest,
        created_at=now,
    )


def _authorization_evidence_digest(
    request: AuthorizeAttemptRequest, grant: OriginalRetryGrant | None
) -> str:
    request_digest = request.digest()
    if grant is None:
        return request_digest
    authority = grant.authority
    return effect_contract_digest(
        {
            "authorization_request_digest": request_digest,
            "original_retry_grant": {
                "owner_id": str(grant.owner_id),
                "tenant_id": str(grant.tenant_id),
                "effect_id": str(grant.effect_id),
                "proposal_digest": authority.proposal_digest,
                "policy_version": authority.policy_version,
                "max_attempts": authority.max_attempts,
                "expires_at": _utc_text(authority.expires_at),
            },
        }
    )


def authorize_effect_attempt(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: AuthorizeAttemptRequest,
    invocation_id: UUID,
    claim_id: UUID,
    sample_authority: Callable[[], TrustedAuthority],
    original_retry_grant: OriginalRetryGrant | None = None,
) -> AuthorizeAttemptReceipt:
    """Commit transaction A and return the authorized attempt and claim shape.

    ``sample_authority`` is a host-local, bounded sampler returning the current
    ``TrustedAuthority`` (clock, live policy version and authority epoch). It is
    called after ``BEGIN IMMEDIATE`` acquires the write lock, so a sample taken
    before lock contention cannot be aged past an approval or lease expiry. The
    caller's ``authorized_at`` is kept in the request digest for audit but is
    only checked against the sampled clock (never in its future); every persisted
    timestamp and the claim expiry derive from the sampled clock and the
    persisted approval/lease bounds. ``invocation_id`` and ``claim_id`` are
    trusted host-generated identifiers; the persisted claim digest is re-derived
    from them and must match before commit. On any failure nothing is consumed
    and no journal row is written.

    ``original_retry_grant`` is the host-verified original retry authority. It
    is accepted only on the first attempt, validated under the same write lock,
    and persisted once in the same commit as the first approval debit and
    attempt, so an approval failure rolls the grant back with everything else.
    A retry still has to present its own matching ``RetryAuthority`` and carry
    durable pre-dispatch failure evidence; this argument never authorizes a
    dispatch by itself.
    """
    binding = request.effect.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the effect journal scope")
    _require_exact_effect_binding(request)
    if original_retry_grant is not None and request.effect.current_attempt_sequence != 0:
        raise EffectJournalDenied(
            "retry authority can only be recorded with the first authorization"
        )

    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()
            _require_trusted_authority(request, trusted)
            now = trusted.now
            _require_live_lease(connection, request, trusted)
            if original_retry_grant is not None:
                _require_initial_retry_grant(request, original_retry_grant, trusted)
            if request.effect.current_attempt_sequence >= 1:
                _require_retry_basis(
                    connection,
                    request,
                    trusted,
                    request.effect.current_attempt_sequence + 1,
                )
            attempt_sequence = _prepare_effect(connection, request, invocation_id, claim_id, now)
            approval_expires_at = _consume_or_confirm_approval(
                connection, request, attempt_sequence, invocation_id, trusted
            )
            if original_retry_grant is not None:
                _persist_original_retry_grant(
                    connection, request, original_retry_grant, approval_expires_at
                )
            claim = _build_claim(
                request,
                invocation_id,
                claim_id,
                attempt_sequence,
                now,
                approval_expires_at,
            )
            authorization_digest = _authorization_evidence_digest(request, original_retry_grant)
            _insert_attempt(connection, request, claim, now, authorization_digest)
            _verify_persisted_claim(connection, request, claim)
            event_sequence = _append_authorization_event(
                connection, request, invocation_id, now, authorization_digest
            )
            receipt = AuthorizeAttemptReceipt(
                committed_version=request.expected_version + 1,
                effect_state=EffectState.AUTHORIZED,
                attempt=EffectAttempt(
                    invocation_id=claim.invocation_id,
                    effect_id=claim.effect_id,
                    sequence=claim.attempt_sequence,
                    state=AttemptState.CLAIMED,
                    claim_digest=claim.digest(),
                    recorded_at=now,
                    updated_at=now,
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


_RESTORE_CLAIM_INVALIDATION_TABLE: Final = "yantra_restore_claim_invalidation"


def invalidated_restore_claim_digest(
    connection: sqlite3.Connection,
    *,
    owner_id: UUID,
    tenant_id: UUID,
    run_id: UUID,
    effect_id: UUID,
    attempt_sequence: int,
) -> str | None:
    """Return the exact claim digest a restore reconciliation invalidated.

    A quarantined snapshot reconciles post-backup evidence by recording one
    durable invalidation per attempt it left unresolved. Those rows live in
    ``yantra_restore_claim_invalidation``, which exists only in a restored
    store; an ordinary store without that table returns ``None``. The lookup is
    read-only, owner/tenant/run scoped, and is repeated inside the redemption
    transaction so a worker that survived the restore cannot reuse a claim the
    reconciliation already invalidated.
    """
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_RESTORE_CLAIM_INVALIDATION_TABLE,),
    ).fetchone()
    if present is None:
        return None
    row = connection.execute(
        "SELECT claim_digest FROM yantra_restore_claim_invalidation"
        " WHERE owner_id = ? AND tenant_id = ? AND run_id = ? AND effect_id = ?"
        "   AND attempt_sequence = ?",
        (
            str(owner_id),
            str(tenant_id),
            str(run_id),
            str(effect_id),
            attempt_sequence,
        ),
    ).fetchone()
    return None if row is None else str(row[0])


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

            # A restore reconciliation invalidates every claim the snapshot left
            # unresolved. The durable row is re-read inside this write
            # transaction, so a worker that survived the restore and still holds
            # the old claim cannot redeem it even after a restart.
            if (
                invalidated_restore_claim_digest(
                    connection,
                    owner_id=binding.owner_id,
                    tenant_id=persisted_binding.tenant_id,
                    run_id=persisted_binding.run_id,
                    effect_id=request.effect_id,
                    attempt_sequence=request.attempt_sequence,
                )
                is not None
            ):
                raise EffectJournalDenied(
                    "claim was invalidated by restore reconciliation and cannot be redeemed"
                )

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


def _rebuild_settlement_receipt(
    *,
    effect_id: UUID,
    settlement_row: tuple[object, ...],
    observation_row: tuple[object, ...],
) -> SettlementReceipt:
    """Rebuild and verify the committed receipt from settlement and observation rows."""
    (
        stored_invocation,
        stored_sequence,
        stored_claim_digest,
        stored_outcome,
        stored_receipt_digest,
        stored_settled_at,
    ) = settlement_row
    (
        stored_kind,
        stored_evidence_digest,
        stored_observed_at,
        stored_reference,
        stored_trusted,
        stored_reason,
    ) = observation_row
    try:
        receipt = SettlementReceipt(
            effect_id=effect_id,
            invocation_id=UUID(str(stored_invocation)),
            attempt_sequence=int(str(stored_sequence)),
            claim_digest=str(stored_claim_digest),
            outcome=ReceiptOutcome(str(stored_outcome)),
            evidence=EffectEvidence(
                kind=EvidenceKind(str(stored_kind)),
                evidence_digest=str(stored_evidence_digest),
                observed_at=_parse_utc(str(stored_observed_at)),
                provider_reference=(
                    str(stored_reference) if stored_reference is not None else None
                ),
                trusted_executor=bool(int(str(stored_trusted))),
            ),
            uncertainty_reason=(
                UncertaintyReason(str(stored_reason)) if stored_reason is not None else None
            ),
            settled_at=_parse_utc(str(stored_settled_at)),
        )
    except (ValueError, TypeError) as exc:
        raise EffectJournalError("persisted settlement receipt is invalid") from exc
    if receipt.digest() != str(stored_receipt_digest):
        raise EffectJournalError("persisted settlement receipt digest does not match its metadata")
    return receipt


def _committed_batch_cursor(connection: sqlite3.Connection, binding: EffectBinding) -> int:
    """Return the committed batch position for the run without changing it."""
    row = _fetch_one(
        connection,
        "SELECT tenant_id, next_position FROM effect_journal_batch_continuation"
        " WHERE owner_id = ? AND run_id = ?",
        (str(binding.owner_id), str(binding.run_id)),
    )
    if row is None:
        return 0
    stored_tenant, stored_position = row
    if str(stored_tenant) != str(binding.tenant_id):
        raise EffectJournalDenied("batch continuation belongs to a different tenant scope")
    return int(str(stored_position))


def _advance_batch_continuation(
    connection: sqlite3.Connection,
    *,
    binding: EffectBinding,
    request: SettleAttemptRequest,
    trusted: TrustedAuthority,
    settled_proposal_digest: str,
) -> int:
    """Consume exactly one batch slot bound to the settled effect's proposal.

    The cursor may move only from its committed position to the next one, and
    the proposal digest recorded at the prior position must equal the proposal
    digest of the effect actually settled. A jump, a repeated position or a
    digest for a different proposal is a typed conflict.
    """
    continuation = request.continuation
    if continuation is None:
        return _committed_batch_cursor(connection, binding)
    if continuation.run_id != binding.run_id:
        raise EffectJournalDenied("batch continuation belongs to a different run")

    now_text = _utc_text(trusted.now)
    encoded = json.dumps(list(continuation.proposal_digests), separators=(",", ":"))
    pending_approval = (
        str(continuation.pending_approval_id)
        if continuation.pending_approval_id is not None
        else None
    )
    row = _fetch_one(
        connection,
        "SELECT tenant_id, response_digest, proposal_digests, next_position, version"
        " FROM effect_journal_batch_continuation WHERE owner_id = ? AND run_id = ?",
        (str(binding.owner_id), str(continuation.run_id)),
    )
    if row is None:
        prior_position = 0
        stored_version = 1
    else:
        stored_tenant, stored_response, stored_proposals, stored_position, stored_version = row
        if str(stored_tenant) != str(binding.tenant_id):
            raise EffectJournalDenied("batch continuation belongs to a different tenant scope")
        prior_position = int(str(stored_position))
        if str(stored_response) != continuation.response_digest:
            raise EffectJournalConflict("batch continuation does not match the recorded batch")
        decoded: object = json.loads(str(stored_proposals))
        if not isinstance(decoded, list):
            raise EffectJournalError("persisted batch continuation proposals are invalid")
        stored_digests = tuple(str(item) for item in cast("list[object]", decoded))
        if stored_digests != continuation.proposal_digests:
            raise EffectJournalConflict("batch continuation does not match the recorded batch")
        stored_version = int(str(stored_version))

    if continuation.next_position != prior_position + 1:
        raise EffectJournalConflict("batch cursor must advance exactly one slot")
    if prior_position >= len(continuation.proposal_digests):
        raise EffectJournalConflict("batch cursor position is not recorded in the batch")
    if continuation.proposal_digests[prior_position] != settled_proposal_digest:
        raise EffectJournalConflict("batch slot does not match the settled effect")

    if row is None:
        connection.execute(
            "INSERT INTO effect_journal_batch_continuation ("
            " owner_id, tenant_id, run_id, response_digest, proposal_digests,"
            " next_position, pending_approval_id, version, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(binding.owner_id),
                str(binding.tenant_id),
                str(continuation.run_id),
                continuation.response_digest,
                encoded,
                continuation.next_position,
                pending_approval,
                1,
                now_text,
            ),
        )
        return continuation.next_position

    cursor = connection.execute(
        "UPDATE effect_journal_batch_continuation"
        " SET response_digest = ?, proposal_digests = ?, next_position = ?,"
        " pending_approval_id = ?, version = version + 1, updated_at = ?"
        " WHERE owner_id = ? AND run_id = ? AND version = ? AND next_position = ?",
        (
            continuation.response_digest,
            encoded,
            continuation.next_position,
            pending_approval,
            now_text,
            str(binding.owner_id),
            str(continuation.run_id),
            stored_version,
            prior_position,
        ),
    )
    if cursor.rowcount != 1:
        raise EffectJournalConflict("batch cursor is stale")
    return continuation.next_position


def settle_effect_attempt(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: SettleAttemptRequest,
    sample_authority: Callable[[], TrustedAuthority],
) -> SettleAttemptReceipt:
    """Commit transaction C: receipt, observation, event and batch cursor.

    The binding, attempt identity and claim digest are taken from persisted
    metadata, never from the request. ``sample_authority`` must be a local,
    bounded sampler and runs after ``BEGIN IMMEDIATE`` so a pre-lock sample
    cannot age into a stale policy or back-dated evidence. A byte-identical
    retry returns the committed result before live authority is judged; a
    changed receipt, claim or continuation is a typed conflict. Evidence is
    persisted even after a policy revision or epoch revocation, but the batch
    cursor only advances while the effect's original binding still matches live
    authority.
    """
    binding = request.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the effect journal scope")
    if request.receipt.settled_at < request.receipt.evidence.observed_at:
        raise EffectJournalDenied("settlement time cannot precede the observed evidence")
    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()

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
                stored_tenant,
                stored_run,
                stored_task,
                stored_account,
                stored_policy,
                stored_epoch,
                _stored_target_kind,
                _stored_target_identifier,
                _stored_operation,
                _stored_idempotency,
                stored_effect_proposal,
                stored_effect_state,
                stored_current_sequence,
                stored_effect_version,
            ) = effect_row
            if str(stored_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("effect belongs to a different tenant scope")
            try:
                persisted_binding = EffectBinding(
                    owner_id=binding.owner_id,
                    tenant_id=UUID(str(stored_tenant)),
                    run_id=UUID(str(stored_run)),
                    task_id=UUID(str(stored_task)),
                    account=str(stored_account) if stored_account is not None else None,
                    policy_version=str(stored_policy),
                    authority_epoch=int(str(stored_epoch)),
                )
            except (ValueError, TypeError) as exc:
                raise EffectJournalError("persisted effect binding is invalid") from exc
            if persisted_binding != binding:
                raise EffectJournalDenied("settlement binding does not match the recorded effect")

            attempt_row = _fetch_one(
                connection,
                "SELECT tenant_id, invocation_id, state, claim_digest, proposal_digest"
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
                stored_attempt_claim,
                stored_attempt_proposal,
            ) = attempt_row
            if str(attempt_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("attempt belongs to a different tenant scope")
            if str(stored_invocation) != str(request.invocation_id):
                raise EffectJournalConflict("attempt invocation does not match the settlement")
            if str(stored_attempt_proposal) != str(stored_effect_proposal):
                raise EffectJournalError("stored attempt proposal does not match the effect")
            if str(stored_attempt_claim) != request.claim_digest:
                raise EffectJournalConflict("settlement claim does not match the recorded attempt")

            settlement_row = _fetch_one(
                connection,
                "SELECT invocation_id, attempt_sequence, claim_digest, outcome,"
                " receipt_digest, settled_at, committed_version, event_sequence, cursor,"
                " request_digest"
                " FROM effect_journal_settlement"
                " WHERE owner_id = ? AND effect_id = ? AND attempt_sequence = ?",
                (str(binding.owner_id), str(request.effect_id), request.attempt_sequence),
            )
            if settlement_row is not None:
                observation_row = _fetch_one(
                    connection,
                    "SELECT evidence_kind, evidence_digest, observed_at, provider_reference,"
                    " trusted_executor, uncertainty_reason"
                    " FROM effect_journal_observation"
                    " WHERE owner_id = ? AND effect_id = ? AND attempt_sequence = ?",
                    (str(binding.owner_id), str(request.effect_id), request.attempt_sequence),
                )
                if observation_row is None:
                    raise EffectJournalError("committed settlement is missing its observation")
                replay_identity = settlement_row[:6]
                stored_receipt = _rebuild_settlement_receipt(
                    effect_id=request.effect_id,
                    settlement_row=replay_identity,
                    observation_row=observation_row,
                )
                try:
                    settlement_is_exact_replay(stored_receipt, request.receipt)
                except SettlementConflict as exc:
                    raise EffectJournalConflict(
                        "a different settlement is already recorded for this attempt"
                    ) from exc
                if str(settlement_row[9]) != request.digest():
                    raise EffectJournalConflict(
                        "a different settlement is already recorded for this attempt"
                    )
                return SettleAttemptReceipt(
                    committed_version=int(str(settlement_row[6])),
                    receipt=stored_receipt,
                    event_sequence=int(str(settlement_row[7])),
                    cursor=int(str(settlement_row[8])),
                )

            if str(stored_attempt_state) != request.expected_attempt_state.value:
                raise EffectJournalConflict("attempt state conflict")
            try:
                require_attempt_transition(
                    request.expected_attempt_state, AttemptState.RECEIPT_RECORDED
                )
            except ValueError as exc:
                raise EffectJournalConflict("attempt state conflict") from exc
            if str(stored_effect_state) != EffectState.IN_PROGRESS.value:
                raise EffectJournalConflict("effect state conflict")
            if int(str(stored_current_sequence)) != request.attempt_sequence:
                raise EffectJournalConflict("effect attempt state conflict")
            if int(str(stored_effect_version)) != request.expected_version:
                raise EffectJournalConflict("effect version conflict")

            if request.receipt.settled_at > trusted.now:
                raise EffectJournalDenied("settlement time is ahead of the trusted clock")
            if request.receipt.evidence.observed_at > trusted.now:
                raise EffectJournalDenied("evidence was observed ahead of the trusted clock")

            intent_row = _fetch_one(
                connection,
                "SELECT claim_digest, created_at FROM effect_journal_outbound_intent"
                " WHERE owner_id = ? AND effect_id = ? AND attempt_sequence = ?"
                " AND invocation_id = ?",
                (
                    str(binding.owner_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    str(request.invocation_id),
                ),
            )
            if intent_row is None:
                raise EffectJournalConflict("settlement requires a committed outbound intent")
            intent_claim, intent_created = intent_row
            if str(intent_claim) != request.claim_digest:
                raise EffectJournalConflict("settlement requires a committed outbound intent")
            if request.receipt.evidence.observed_at < _parse_utc(str(intent_created)):
                raise EffectJournalDenied("evidence predates the committed outbound intent")

            # A stale policy version or revoked authority epoch freezes the batch
            # cursor but never discards evidence that already occurred: the
            # receipt and observation commit under the original scoped binding.
            live_authority = (
                persisted_binding.policy_version == trusted.policy_version
                and persisted_binding.authority_epoch == trusted.authority_epoch
            )

            settled_effect_state = SettleAttemptReceipt(
                committed_version=request.expected_version + 1,
                receipt=request.receipt,
                event_sequence=1,
                cursor=0,
            ).effect_state
            try:
                require_effect_transition(EffectState.IN_PROGRESS, settled_effect_state)
            except ValueError as exc:
                raise EffectJournalConflict("effect state conflict") from exc

            if live_authority and request.receipt.outcome in _CURSOR_ADVANCING_OUTCOMES:
                cursor = _advance_batch_continuation(
                    connection,
                    binding=persisted_binding,
                    request=request,
                    trusted=trusted,
                    settled_proposal_digest=str(stored_effect_proposal),
                )
            else:
                cursor = _committed_batch_cursor(connection, persisted_binding)
            now_text = _utc_text(trusted.now)
            attempt_update = connection.execute(
                "UPDATE effect_journal_attempt SET state = ?, evidence_kind = ?,"
                " evidence_digest = ?, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ? AND sequence = ?"
                " AND state = ? AND claim_digest = ?",
                (
                    AttemptState.RECEIPT_RECORDED.value,
                    request.receipt.evidence.kind.value,
                    request.receipt.evidence.evidence_digest,
                    now_text,
                    str(binding.owner_id),
                    str(binding.tenant_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    request.expected_attempt_state.value,
                    request.claim_digest,
                ),
            )
            if attempt_update.rowcount != 1:
                raise EffectJournalConflict("attempt state conflict")
            effect_update = connection.execute(
                "UPDATE effect_journal_effect"
                " SET state = ?, version = version + 1, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                " AND state = ? AND current_attempt_sequence = ? AND version = ?",
                (
                    settled_effect_state.value,
                    now_text,
                    str(binding.owner_id),
                    str(binding.tenant_id),
                    str(request.effect_id),
                    EffectState.IN_PROGRESS.value,
                    request.attempt_sequence,
                    request.expected_version,
                ),
            )
            if effect_update.rowcount != 1:
                raise EffectJournalConflict("effect version conflict")

            event_sequence = _append_event(
                connection,
                binding=persisted_binding,
                effect_id=request.effect_id,
                invocation_id=request.invocation_id,
                kind=_SETTLED_EVENT_KIND,
                evidence_digest=request.digest(),
                created_at=trusted.now,
            )
            connection.execute(
                "INSERT INTO effect_journal_settlement ("
                " owner_id, tenant_id, effect_id, invocation_id, attempt_sequence,"
                " claim_digest, outcome, receipt_digest, request_digest,"
                " committed_version, event_sequence, cursor, settled_at, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(binding.owner_id),
                    str(binding.tenant_id),
                    str(request.effect_id),
                    str(request.invocation_id),
                    request.attempt_sequence,
                    request.claim_digest,
                    request.receipt.outcome.value,
                    request.receipt.digest(),
                    request.digest(),
                    request.expected_version + 1,
                    event_sequence,
                    cursor,
                    _utc_text(request.receipt.settled_at),
                    now_text,
                ),
            )
            connection.execute(
                "INSERT INTO effect_journal_observation ("
                " owner_id, tenant_id, effect_id, attempt_sequence, evidence_kind,"
                " evidence_digest, observed_at, provider_reference, trusted_executor,"
                " uncertainty_reason, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(binding.owner_id),
                    str(binding.tenant_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    request.receipt.evidence.kind.value,
                    request.receipt.evidence.evidence_digest,
                    _utc_text(request.receipt.evidence.observed_at),
                    request.receipt.evidence.provider_reference,
                    1 if request.receipt.evidence.trusted_executor else 0,
                    (
                        request.receipt.uncertainty_reason.value
                        if request.receipt.uncertainty_reason is not None
                        else None
                    ),
                    now_text,
                ),
            )
            receipt = SettleAttemptReceipt(
                committed_version=request.expected_version + 1,
                receipt=request.receipt,
                event_sequence=event_sequence,
                cursor=cursor,
            )
        return receipt
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


def record_pre_dispatch_failure(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    request: PreDispatchFailureRequest,
    sample_authority: Callable[[], TrustedAuthority],
) -> PreDispatchFailureReceipt:
    """Commit proven non-dispatch for one claimed attempt (after A, before B).

    This is the only path that may revoke a dispatch claim. It proves the exact
    persisted effect/attempt/claim at the expected effect version, under the
    live lease fence, live policy and authority epoch sampled after
    ``BEGIN IMMEDIATE``, and refuses unless the attempt is still ``CLAIMED`` with
    no committed outbound intent. It then flips ``CLAIMED ->
    PRE_DISPATCH_FAILED`` by CAS, persists the trusted executor's bounded
    evidence, advances the effect version while leaving the effect
    ``AUTHORIZED`` and appends one ordered event.

    The effect stays authorized because ``FAILED`` and ``CANCELLED`` are
    terminal: a bounded retry must remain admissible, and transaction A grants
    it only against the retry authority persisted with the original
    authorization. Nothing here mints retry authority, and a redeemed attempt is
    never relabelled — a claim that reached transaction B is unknown until a
    trusted executor classifies it. Any failure rolls the whole commit back.
    """
    binding = request.binding
    if principal.owner_id != binding.owner_id or principal.tenant_id != binding.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the effect journal scope")
    try:
        with _immediate_transaction(connection):
            trusted = sample_authority()

            effect_row = _fetch_one(
                connection,
                "SELECT tenant_id, run_id, task_id, account, policy_version,"
                " authority_epoch, proposal_digest, state, current_attempt_sequence, version"
                " FROM effect_journal_effect WHERE owner_id = ? AND effect_id = ?",
                (str(binding.owner_id), str(request.effect_id)),
            )
            if effect_row is None:
                raise EffectJournalDenied("effect is not recorded")
            (
                stored_tenant,
                stored_run,
                stored_task,
                stored_account,
                stored_policy,
                stored_epoch,
                stored_effect_proposal,
                stored_effect_state,
                stored_current_sequence,
                stored_effect_version,
            ) = effect_row
            if str(stored_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("effect belongs to a different tenant scope")
            try:
                persisted_binding = EffectBinding(
                    owner_id=binding.owner_id,
                    tenant_id=UUID(str(stored_tenant)),
                    run_id=UUID(str(stored_run)),
                    task_id=UUID(str(stored_task)),
                    account=str(stored_account) if stored_account is not None else None,
                    policy_version=str(stored_policy),
                    authority_epoch=int(str(stored_epoch)),
                )
            except (ValueError, TypeError) as exc:
                raise EffectJournalError("persisted effect binding is invalid") from exc
            if persisted_binding != binding:
                raise EffectJournalDenied("pre-dispatch binding does not match the recorded effect")

            if persisted_binding.policy_version != trusted.policy_version:
                raise EffectJournalDenied("policy version is stale")
            if persisted_binding.authority_epoch != trusted.authority_epoch:
                raise EffectJournalDenied("authority epoch is stale")
            _require_live_lease_for(connection, persisted_binding, request.lease_fence, trusted)

            attempt_row = _fetch_one(
                connection,
                "SELECT tenant_id, sequence, invocation_id, state, claim_digest,"
                " proposal_digest, claim_issued_at, claim_expires_at,"
                " fence_holder_id, fence_token, fence_expires_at, claim_id"
                " FROM effect_journal_attempt"
                " WHERE owner_id = ? AND effect_id = ? AND sequence = ?",
                (str(binding.owner_id), str(request.effect_id), request.attempt_sequence),
            )
            if attempt_row is None:
                raise EffectJournalDenied("attempt is not recorded")
            (
                attempt_tenant,
                stored_sequence,
                stored_invocation,
                stored_attempt_state,
                stored_claim_digest,
                stored_attempt_proposal,
                stored_issued,
                stored_expires,
                stored_fence_holder,
                stored_fence_token,
                stored_fence_expiry,
                stored_claim_id,
            ) = attempt_row
            if str(attempt_tenant) != str(binding.tenant_id):
                raise EffectJournalDenied("attempt belongs to a different tenant scope")
            if str(stored_attempt_proposal) != str(stored_effect_proposal):
                raise EffectJournalError("stored attempt proposal does not match the effect")
            if int(str(stored_sequence)) != request.attempt_sequence:
                raise EffectJournalConflict("attempt does not match the persisted attempt")
            if str(stored_invocation) != str(request.invocation_id):
                raise EffectJournalConflict("attempt invocation does not match the request")

            persisted_claim = _rebuild_persisted_claim(
                binding=persisted_binding,
                effect_id=request.effect_id,
                attempt_sequence=int(str(stored_sequence)),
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
            if persisted_claim.digest() != request.claim_digest:
                raise EffectJournalConflict("claim does not match the persisted claim")

            if str(stored_attempt_state) == AttemptState.REDEEMED.value:
                raise EffectJournalConflict(
                    "claim has already been redeemed; non-dispatch cannot be proven"
                )
            if str(stored_attempt_state) != AttemptState.CLAIMED.value:
                raise EffectJournalConflict("claim is not revocable in its current state")

            intent_row = _fetch_one(
                connection,
                "SELECT 1 FROM effect_journal_outbound_intent"
                " WHERE owner_id = ? AND effect_id = ? AND attempt_sequence = ?",
                (str(binding.owner_id), str(request.effect_id), request.attempt_sequence),
            )
            if intent_row is not None:
                raise EffectJournalConflict("outbound intent is already recorded for this attempt")

            if str(stored_effect_state) != EffectState.AUTHORIZED.value:
                raise EffectJournalConflict("effect state conflict")
            if int(str(stored_current_sequence)) != request.attempt_sequence:
                raise EffectJournalConflict("attempt is not the current effect attempt")
            if int(str(stored_effect_version)) != request.expected_version:
                raise EffectJournalConflict("effect version conflict")

            if request.evidence.observed_at > trusted.now:
                raise EffectJournalDenied("evidence was observed ahead of the trusted clock")
            if request.evidence.observed_at < persisted_claim.issued_at:
                raise EffectJournalDenied("evidence predates the dispatch claim")

            try:
                require_attempt_transition(AttemptState.CLAIMED, AttemptState.PRE_DISPATCH_FAILED)
                require_claim_transition(DispatchClaimState.ISSUED, DispatchClaimState.REVOKED)
            except ValueError as exc:
                raise EffectJournalConflict("pre-dispatch revocation is not permitted") from exc

            now_text = _utc_text(trusted.now)
            attempt_cursor = connection.execute(
                "UPDATE effect_journal_attempt SET state = ?, evidence_kind = ?,"
                " evidence_digest = ?, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ? AND sequence = ?"
                " AND state = ? AND claim_digest = ?",
                (
                    AttemptState.PRE_DISPATCH_FAILED.value,
                    request.evidence.kind.value,
                    request.evidence.evidence_digest,
                    now_text,
                    str(binding.owner_id),
                    str(persisted_binding.tenant_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    AttemptState.CLAIMED.value,
                    request.claim_digest,
                ),
            )
            if attempt_cursor.rowcount != 1:
                raise EffectJournalConflict("claim is not revocable in its current state")

            # The logical effect must stay AUTHORIZED: FAILED and CANCELLED are
            # terminal, and only an authorized effect can admit a bounded retry.
            effect_cursor = connection.execute(
                "UPDATE effect_journal_effect SET version = version + 1, updated_at = ?"
                " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
                " AND state = ? AND current_attempt_sequence = ? AND version = ?",
                (
                    now_text,
                    str(binding.owner_id),
                    str(persisted_binding.tenant_id),
                    str(request.effect_id),
                    EffectState.AUTHORIZED.value,
                    request.attempt_sequence,
                    request.expected_version,
                ),
            )
            if effect_cursor.rowcount != 1:
                raise EffectJournalConflict("effect version conflict")

            connection.execute(
                "INSERT INTO effect_journal_predispatch_evidence ("
                " owner_id, tenant_id, effect_id, attempt_sequence, claim_digest,"
                " evidence_kind, evidence_digest, observed_at, trusted_executor,"
                " request_digest, recorded_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(binding.owner_id),
                    str(persisted_binding.tenant_id),
                    str(request.effect_id),
                    request.attempt_sequence,
                    request.claim_digest,
                    request.evidence.kind.value,
                    request.evidence.evidence_digest,
                    _utc_text(request.evidence.observed_at),
                    1,
                    request.digest(),
                    now_text,
                ),
            )
            event_sequence = _append_event(
                connection,
                binding=persisted_binding,
                effect_id=request.effect_id,
                invocation_id=request.invocation_id,
                kind=_PRE_DISPATCH_EVENT_KIND,
                evidence_digest=request.digest(),
                created_at=trusted.now,
            )
            receipt = PreDispatchFailureReceipt(
                committed_version=request.expected_version + 1,
                claim_digest=persisted_claim.digest(),
                event_sequence=event_sequence,
                evidence=request.evidence,
                effect_state=EffectState.AUTHORIZED,
                attempt_state=AttemptState.PRE_DISPATCH_FAILED,
                claim_state=DispatchClaimState.REVOKED,
            )
        return receipt
    except sqlite3.IntegrityError as exc:
        raise EffectJournalConflict("effect journal integrity conflict") from exc
    except sqlite3.OperationalError as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc
    except sqlite3.Error as exc:
        raise EffectJournalError("effect journal storage operation failed") from exc


# ---------------------------------------------------------------------------
# Recovery evidence snapshot (read-only)
# ---------------------------------------------------------------------------


class EffectJournalRecoveryError(EffectJournalError):
    """Recovery evidence is unavailable: unreadable, incomplete or inconsistent."""

    code = "effect_journal_recovery_error"


class RecoveryAttemptEvidenceClass(StrEnum):
    """Conservative recovery classification of one persisted attempt.

    ``CLAIM_UNRESOLVED`` is neither resolved nor reconcilable: the attempt was
    authorized but never proven not to have dispatched, so the host must obtain
    dedicated non-dispatch proof (or treat the outcome as unknown). ``ACCEPTED``
    is a provider acknowledgment only and needs reconciliation before it counts
    as completed; ``DISPATCH_UNSETTLED`` and ``UNKNOWN`` stay unknown.
    """

    CLAIM_UNRESOLVED = "claim_unresolved"
    NO_EXTERNAL_REQUEST = "no_external_request"
    DISPATCH_UNSETTLED = "dispatch_unsettled"
    ACCEPTED = "accepted"
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    FAILED = "failed"
    UNKNOWN = "unknown"

    @property
    def is_resolved(self) -> bool:
        """True only for a proven, final outcome recovery may build on."""
        return self in _RESOLVED_RECOVERY_CLASSES

    @property
    def requires_reconciliation(self) -> bool:
        """True when only provider evidence or human review can settle the attempt."""
        return self in _RECONCILING_RECOVERY_CLASSES


_RESOLVED_RECOVERY_CLASSES: Final[frozenset[RecoveryAttemptEvidenceClass]] = frozenset(
    {
        RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST,
        RecoveryAttemptEvidenceClass.CONFIRMED,
        RecoveryAttemptEvidenceClass.PARTIAL,
        RecoveryAttemptEvidenceClass.FAILED,
    }
)
_RECONCILING_RECOVERY_CLASSES: Final[frozenset[RecoveryAttemptEvidenceClass]] = frozenset(
    {
        RecoveryAttemptEvidenceClass.ACCEPTED,
        RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
        RecoveryAttemptEvidenceClass.UNKNOWN,
    }
)
_RECOVERY_CLASS_BY_OUTCOME: Final[Mapping[ReceiptOutcome, RecoveryAttemptEvidenceClass]] = {
    ReceiptOutcome.ACCEPTED: RecoveryAttemptEvidenceClass.ACCEPTED,
    ReceiptOutcome.CONFIRMED: RecoveryAttemptEvidenceClass.CONFIRMED,
    ReceiptOutcome.PARTIAL: RecoveryAttemptEvidenceClass.PARTIAL,
    ReceiptOutcome.FAILED: RecoveryAttemptEvidenceClass.FAILED,
    ReceiptOutcome.UNKNOWN: RecoveryAttemptEvidenceClass.UNKNOWN,
}
# A settled receipt always implies the current attempt reached
# ``RECEIPT_RECORDED``; the effect row may still be mid-reconciliation.
_RECOVERY_CLASSES_BY_EFFECT_STATE: Final[
    Mapping[EffectState, frozenset[RecoveryAttemptEvidenceClass]]
] = {
    EffectState.AUTHORIZED: frozenset(
        {
            RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED,
            RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST,
        }
    ),
    EffectState.IN_PROGRESS: frozenset(
        {
            RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
            RecoveryAttemptEvidenceClass.UNKNOWN,
        }
    ),
    EffectState.ACCEPTED: frozenset({RecoveryAttemptEvidenceClass.ACCEPTED}),
    EffectState.CONFIRMED: frozenset(
        {
            RecoveryAttemptEvidenceClass.CONFIRMED,
            RecoveryAttemptEvidenceClass.ACCEPTED,
        }
    ),
    EffectState.PARTIAL: frozenset(
        {
            RecoveryAttemptEvidenceClass.PARTIAL,
            RecoveryAttemptEvidenceClass.ACCEPTED,
        }
    ),
    EffectState.FAILED: frozenset(
        {
            RecoveryAttemptEvidenceClass.FAILED,
            RecoveryAttemptEvidenceClass.ACCEPTED,
        }
    ),
    EffectState.UNKNOWN: frozenset(
        {
            RecoveryAttemptEvidenceClass.UNKNOWN,
            RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
        }
    ),
    EffectState.RECONCILING: frozenset(
        {
            RecoveryAttemptEvidenceClass.ACCEPTED,
            RecoveryAttemptEvidenceClass.CONFIRMED,
            RecoveryAttemptEvidenceClass.PARTIAL,
            RecoveryAttemptEvidenceClass.FAILED,
            RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED,
            RecoveryAttemptEvidenceClass.UNKNOWN,
        }
    ),
}
_UNDISPATCHED_EFFECT_STATES: Final[frozenset[EffectState]] = frozenset(
    {EffectState.PROPOSED, EffectState.DENIED, EffectState.CANCELLED}
)


@dataclass(frozen=True, slots=True)
class RecoveryEffectScope:
    """Explicit authenticated owner/tenant/run scope for one recovery read."""

    owner_id: UUID
    tenant_id: UUID
    run_id: UUID


@dataclass(frozen=True, slots=True)
class RecoveryGrantEvidence:
    """One approval row for the run, with the exact scope it was granted against.

    Only typed facts and digests are carried; the preview, arguments and
    credential payloads are never stored in the journal, and the approver
    identity remains the approval journal's provenance.
    """

    approval_id: UUID
    state: ApprovalState
    version: int
    run_id: UUID
    task_id: UUID
    proposal_digest: str
    policy_version: str
    authority_epoch: int
    effect_id: UUID | None
    invocation_id: UUID | None
    expires_at: datetime
    consumed_at: datetime | None
    argument_sha256: str | None
    authorization_sha256: str | None
    preview_digest: str | None
    provisioned_at: datetime | None

    @property
    def awaits_dispatch(self) -> bool:
        """True for a granted approval that no attempt has consumed yet (before A)."""
        return self.state is ApprovalState.GRANTED and self.consumed_at is None


@dataclass(frozen=True, slots=True)
class RecoveryAttemptEvidence:
    """One attempt joined with its claim, intent, proof and receipt evidence."""

    effect_id: UUID
    attempt_sequence: int
    invocation_id: UUID
    attempt_state: AttemptState
    claim_state: DispatchClaimState
    claim_digest: str
    proposal_digest: str
    approval_id: UUID
    approval_version: int
    issued_at: datetime
    expires_at: datetime
    lease_fence: LeaseFence
    classification: RecoveryAttemptEvidenceClass
    outbound_intent: OutboundIntent | None = None
    predispatch_evidence: EffectEvidence | None = None
    settlement: SettlementReceipt | None = None

    @property
    def completion_confirmed(self) -> bool:
        """True only for a provider-confirmed receipt, never for bare acceptance."""
        return self.settlement is not None and self.settlement.completion_confirmed

    @property
    def requires_reconciliation(self) -> bool:
        return self.classification.requires_reconciliation


@dataclass(frozen=True, slots=True)
class RecoveryEffectEvidence:
    """One logical effect with every persisted attempt in sequence order."""

    effect_id: UUID
    binding: EffectBinding
    effect_state: EffectState
    version: int
    proposal_digest: str
    effect_digest: str
    current_attempt_sequence: int
    attempts: tuple[RecoveryAttemptEvidence, ...]

    @property
    def unresolved_attempts(self) -> tuple[RecoveryAttemptEvidence, ...]:
        return tuple(attempt for attempt in self.attempts if not attempt.classification.is_resolved)


@dataclass(frozen=True, slots=True)
class RecoveryLeaseEvidence:
    """The persisted lease fence row for the run; expiry is not judged here."""

    tenant_id: UUID
    holder_id: UUID
    fence: int
    expires_at: datetime
    policy_version: str
    authority_epoch: int


@dataclass(frozen=True, slots=True)
class RecoveryJournalSnapshot:
    """Everything durable one run-scoped recovery decision may rely on.

    A snapshot is returned only after a complete, bounded, internally
    consistent read; every failure raises ``EffectJournalRecoveryError``
    instead, so an empty snapshot always means "the journal confirms no
    evidence for this exact scope".
    """

    scope: RecoveryEffectScope
    effects: tuple[RecoveryEffectEvidence, ...]
    grants: tuple[RecoveryGrantEvidence, ...]
    lease: RecoveryLeaseEvidence | None

    @property
    def attempts(self) -> tuple[RecoveryAttemptEvidence, ...]:
        """Every attempt of the run, ordered by effect and attempt sequence."""
        return tuple(attempt for effect in self.effects for attempt in effect.attempts)

    @property
    def awaiting_dispatch(self) -> tuple[RecoveryGrantEvidence, ...]:
        """Grants recorded but never consumed: the before-A crash boundary."""
        return tuple(grant for grant in self.grants if grant.awaits_dispatch)

    @property
    def unresolved_attempts(self) -> tuple[RecoveryAttemptEvidence, ...]:
        return tuple(attempt for attempt in self.attempts if not attempt.classification.is_resolved)

    @property
    def requires_reconciliation(self) -> bool:
        """True when any attempt can only be settled from provider evidence or review."""
        return any(attempt.classification.requires_reconciliation for attempt in self.attempts)


@contextmanager
def _read_transaction(connection: sqlite3.Connection) -> Generator[None, None, None]:
    """Hold one consistent SQLite read snapshot; never writes or upgrades."""
    if connection.in_transaction:
        raise EffectJournalError("recovery evidence requires an idle connection")
    try:
        connection.execute("BEGIN")
    except sqlite3.OperationalError as exc:
        raise EffectJournalConflict("effect journal read lock is unavailable") from exc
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


def _fetch_all(
    connection: sqlite3.Connection, statement: str, parameters: tuple[object, ...]
) -> list[tuple[object, ...]]:
    return [tuple(row) for row in connection.execute(statement, parameters).fetchall()]


def _recovery_uuid(value: object, label: str) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise EffectJournalRecoveryError(f"persisted {label} is invalid") from exc


def _recovery_optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _require_recovery_scope(principal: Principal, scope: RecoveryEffectScope) -> None:
    if principal.owner_id != scope.owner_id or principal.tenant_id != scope.tenant_id:
        raise EffectJournalDenied("authenticated principal does not own the recovery scope")


def _index_recovery_rows(
    rows: list[tuple[object, ...]], label: str, *, key_index: int = 0
) -> dict[int, tuple[object, ...]]:
    """Index per-attempt rows by sequence and refuse an over-limit join."""
    if len(rows) > MAX_EFFECT_ATTEMPTS:
        raise EffectJournalRecoveryError(f"effect exceeds the bounded {label} evidence limit")
    indexed: dict[int, tuple[object, ...]] = {}
    for row in rows:
        sequence = int(str(row[key_index]))
        if sequence in indexed:
            raise EffectJournalRecoveryError(f"duplicate {label} evidence for one attempt")
        indexed[sequence] = row
    return indexed


def _read_recovery_effects(
    connection: sqlite3.Connection, scope: RecoveryEffectScope
) -> tuple[RecoveryEffectEvidence, ...]:
    rows = _fetch_all(
        connection,
        "SELECT effect_id, tenant_id, run_id, task_id, account, policy_version,"
        " authority_epoch, effect_class, target_kind, target_identifier, operation,"
        " proposal_digest, idempotency_reference, state, current_attempt_sequence,"
        " version, binding_digest, effect_digest"
        " FROM effect_journal_effect"
        " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?"
        " ORDER BY created_at, effect_id"
        " LIMIT ?",
        (
            str(scope.owner_id),
            str(scope.tenant_id),
            str(scope.run_id),
            RECOVERY_EVIDENCE_MAX_EFFECTS + 1,
        ),
    )
    if len(rows) > RECOVERY_EVIDENCE_MAX_EFFECTS:
        raise EffectJournalRecoveryError("recovery scope exceeds the bounded effect limit")
    return tuple(_read_recovery_effect(connection, scope, row) for row in rows)


def _read_recovery_effect(
    connection: sqlite3.Connection,
    scope: RecoveryEffectScope,
    row: tuple[object, ...],
) -> RecoveryEffectEvidence:
    """Rebuild one effect from persisted metadata and verify its digests."""
    (
        effect_text,
        tenant_text,
        run_text,
        task_text,
        account,
        policy_version,
        authority_epoch,
        effect_class,
        target_kind,
        target_identifier,
        operation,
        proposal,
        idempotency,
        state,
        current_sequence,
        version,
        binding_digest,
        effect_digest,
    ) = row
    if str(tenant_text) != str(scope.tenant_id) or str(run_text) != str(scope.run_id):
        raise EffectJournalRecoveryError("persisted effect is outside the requested scope")
    effect_id = _recovery_uuid(effect_text, "effect identifier")
    try:
        binding = EffectBinding(
            owner_id=scope.owner_id,
            tenant_id=UUID(str(tenant_text)),
            run_id=UUID(str(run_text)),
            task_id=UUID(str(task_text)),
            account=_recovery_optional_text(account),
            policy_version=str(policy_version),
            authority_epoch=int(str(authority_epoch)),
        )
        effect = LogicalEffect(
            effect_id=effect_id,
            binding=binding,
            effect_class=EffectClass(str(effect_class)),
            target=CanonicalResource(
                kind=ResourceKind(str(target_kind)), identifier=str(target_identifier)
            ),
            operation=str(operation),
            proposal_digest=str(proposal),
            idempotency_reference=_recovery_optional_text(idempotency),
            state=EffectState(str(state)),
            current_attempt_sequence=int(str(current_sequence)),
        )
    except (ValueError, TypeError) as exc:
        raise EffectJournalRecoveryError("persisted effect metadata is invalid") from exc
    if binding.digest() != str(binding_digest):
        raise EffectJournalRecoveryError(
            "persisted effect binding digest does not match its metadata"
        )
    if effect.digest() != str(effect_digest):
        raise EffectJournalRecoveryError("persisted effect digest does not match its metadata")

    attempt_sequence = int(str(current_sequence))
    attempts = _read_recovery_attempts(
        connection,
        scope,
        effect_id,
        binding,
        effect.proposal_digest,
    )
    _require_recovery_effect_state(effect.state, attempt_sequence, attempts)
    return RecoveryEffectEvidence(
        effect_id=effect_id,
        binding=binding,
        effect_state=effect.state,
        version=int(str(version)),
        proposal_digest=effect.proposal_digest,
        effect_digest=effect.digest(),
        current_attempt_sequence=attempt_sequence,
        attempts=attempts,
    )


def _read_recovery_attempts(
    connection: sqlite3.Connection,
    scope: RecoveryEffectScope,
    effect_id: UUID,
    binding: EffectBinding,
    proposal: str,
) -> tuple[RecoveryAttemptEvidence, ...]:
    """Load and join every attempt of one effect, in ascending sequence order."""
    parameters = (str(scope.owner_id), str(scope.tenant_id), str(effect_id))
    rows = _fetch_all(
        connection,
        "SELECT sequence, tenant_id, invocation_id, state, claim_id, claim_digest,"
        " proposal_digest, claim_issued_at, claim_expires_at, fence_holder_id,"
        " fence_token, fence_expires_at, approval_id, approval_version,"
        " evidence_kind, evidence_digest"
        " FROM effect_journal_attempt"
        " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
        " ORDER BY sequence"
        " LIMIT ?",
        (*parameters, MAX_EFFECT_ATTEMPTS + 1),
    )
    if len(rows) > MAX_EFFECT_ATTEMPTS:
        raise EffectJournalRecoveryError("effect exceeds the bounded attempt evidence limit")
    intents = _index_recovery_rows(
        _fetch_all(
            connection,
            "SELECT attempt_sequence, invocation_id, claim_digest, target_kind,"
            " target_identifier, operation, idempotency_reference, intent_digest,"
            " created_at"
            " FROM effect_journal_outbound_intent"
            " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
            " ORDER BY attempt_sequence"
            " LIMIT ?",
            (*parameters, MAX_EFFECT_ATTEMPTS + 1),
        ),
        "outbound intent",
    )
    settlements = _index_recovery_rows(
        _fetch_all(
            connection,
            "SELECT invocation_id, attempt_sequence, claim_digest, outcome,"
            " receipt_digest, settled_at"
            " FROM effect_journal_settlement"
            " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
            " ORDER BY attempt_sequence"
            " LIMIT ?",
            (*parameters, MAX_EFFECT_ATTEMPTS + 1),
        ),
        "settlement",
        key_index=1,
    )
    observations = _index_recovery_rows(
        _fetch_all(
            connection,
            "SELECT attempt_sequence, evidence_kind, evidence_digest, observed_at,"
            " provider_reference, trusted_executor, uncertainty_reason"
            " FROM effect_journal_observation"
            " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
            " ORDER BY attempt_sequence"
            " LIMIT ?",
            (*parameters, MAX_EFFECT_ATTEMPTS + 1),
        ),
        "observation",
    )
    predispatch = _index_recovery_rows(
        _fetch_all(
            connection,
            "SELECT attempt_sequence, claim_digest, evidence_kind, evidence_digest,"
            " observed_at, trusted_executor"
            " FROM effect_journal_predispatch_evidence"
            " WHERE owner_id = ? AND tenant_id = ? AND effect_id = ?"
            " ORDER BY attempt_sequence"
            " LIMIT ?",
            (*parameters, MAX_EFFECT_ATTEMPTS + 1),
        ),
        "pre-dispatch",
    )

    sequences = tuple(int(str(row[0])) for row in rows)
    for label, indexed in (
        ("outbound intent", intents),
        ("settlement", settlements),
        ("observation", observations),
        ("pre-dispatch", predispatch),
    ):
        if any(sequence not in sequences for sequence in indexed):
            raise EffectJournalRecoveryError(f"{label} evidence references an unrecorded attempt")
    if set(settlements) != set(observations):
        raise EffectJournalRecoveryError("a committed settlement is missing its observation")

    attempts: list[RecoveryAttemptEvidence] = []
    for attempt_row in rows:
        sequence = int(str(attempt_row[0]))
        settlement_row = settlements.get(sequence)
        observation_row = observations.get(sequence)
        attempts.append(
            _build_recovery_attempt(
                binding=binding,
                effect_id=effect_id,
                effect_proposal=proposal,
                row=attempt_row,
                intent_row=intents.get(sequence),
                settlement_row=settlement_row,
                observation_row=observation_row,
                predispatch_row=predispatch.get(sequence),
            )
        )
    return tuple(attempts)


def _build_recovery_attempt(
    *,
    binding: EffectBinding,
    effect_id: UUID,
    effect_proposal: str,
    row: tuple[object, ...],
    intent_row: tuple[object, ...] | None,
    settlement_row: tuple[object, ...] | None,
    observation_row: tuple[object, ...] | None,
    predispatch_row: tuple[object, ...] | None,
) -> RecoveryAttemptEvidence:
    """Rebuild one attempt and its evidence; verify every stored digest."""
    (
        sequence_text,
        tenant_text,
        invocation_text,
        state_text,
        claim_id_text,
        claim_digest,
        attempt_proposal,
        issued_text,
        expires_text,
        holder_text,
        fence_token,
        fence_expiry_text,
        approval_text,
        approval_version,
        _evidence_kind,
        evidence_digest,
    ) = row
    if str(tenant_text) != str(binding.tenant_id):
        raise EffectJournalRecoveryError("persisted attempt is outside the requested scope")
    if str(attempt_proposal) != effect_proposal:
        raise EffectJournalRecoveryError("persisted attempt proposal does not match the effect")
    sequence = int(str(sequence_text))
    if not 1 <= sequence <= MAX_EFFECT_ATTEMPTS:
        raise EffectJournalRecoveryError("persisted attempt sequence is outside the bounded range")
    claim = _rebuild_persisted_claim(
        binding=binding,
        effect_id=effect_id,
        attempt_sequence=sequence,
        claim_id=claim_id_text,
        invocation_id=invocation_text,
        claim_digest=claim_digest,
        proposal_digest_value=attempt_proposal,
        issued_at=issued_text,
        expires_at=expires_text,
        fence_holder=holder_text,
        fence_token=fence_token,
        fence_expiry=fence_expiry_text,
    )
    try:
        attempt_state = AttemptState(str(state_text))
    except ValueError as exc:
        raise EffectJournalRecoveryError("persisted attempt state is invalid") from exc

    intent = _rebuild_recovery_intent(effect_id, claim, intent_row)
    settlement = _rebuild_recovery_settlement(effect_id, claim, settlement_row, observation_row)
    predispatch = _rebuild_recovery_predispatch(claim, predispatch_row)
    if predispatch is not None and predispatch.observed_at < claim.issued_at:
        raise EffectJournalRecoveryError("persisted pre-dispatch proof predates the claim")
    if (
        settlement is not None
        and intent is not None
        and (
            settlement.evidence.observed_at < intent.created_at
            or settlement.settled_at < settlement.evidence.observed_at
        )
    ):
        raise EffectJournalRecoveryError("persisted settlement timing contradicts its intent")
    _require_consistent_recovery_attempt(
        attempt_state=attempt_state,
        intent=intent,
        settlement=settlement,
        predispatch=predispatch,
        attempt_evidence_digest=_recovery_optional_text(evidence_digest),
    )
    if attempt_state is AttemptState.PRE_DISPATCH_FAILED and (
        predispatch is None
        or predispatch.evidence_digest != _recovery_optional_text(evidence_digest)
    ):
        raise EffectJournalRecoveryError(
            "persisted attempt pre-dispatch evidence does not match its proof"
        )
    classification, claim_state = _classify_recovery_attempt(attempt_state, settlement, predispatch)
    return RecoveryAttemptEvidence(
        effect_id=effect_id,
        attempt_sequence=sequence,
        invocation_id=claim.invocation_id,
        attempt_state=attempt_state,
        claim_state=claim_state,
        claim_digest=claim.digest(),
        proposal_digest=claim.proposal_digest,
        approval_id=_recovery_uuid(approval_text, "approval identifier"),
        approval_version=int(str(approval_version)),
        issued_at=claim.issued_at,
        expires_at=claim.expires_at,
        lease_fence=claim.lease_fence,
        classification=classification,
        outbound_intent=intent,
        predispatch_evidence=predispatch,
        settlement=settlement,
    )


def _rebuild_recovery_intent(
    effect_id: UUID, claim: DispatchClaim, row: tuple[object, ...] | None
) -> OutboundIntent | None:
    """Rebuild the committed outbound intent and verify its digest and claim."""
    if row is None:
        return None
    (
        _sequence,
        invocation_text,
        claim_digest,
        target_kind,
        target_identifier,
        operation,
        idempotency,
        intent_digest,
        created_text,
    ) = row
    try:
        intent = OutboundIntent(
            effect_id=effect_id,
            invocation_id=UUID(str(invocation_text)),
            attempt_sequence=claim.attempt_sequence,
            claim_digest=str(claim_digest),
            target=CanonicalResource(
                kind=ResourceKind(str(target_kind)), identifier=str(target_identifier)
            ),
            operation=str(operation),
            idempotency_reference=_recovery_optional_text(idempotency),
            created_at=_parse_utc(str(created_text)),
        )
    except (ValueError, TypeError) as exc:
        raise EffectJournalRecoveryError("persisted outbound intent is invalid") from exc
    if intent.digest() != str(intent_digest):
        raise EffectJournalRecoveryError("persisted outbound intent digest does not match")
    if intent.claim_digest != claim.digest() or intent.invocation_id != claim.invocation_id:
        raise EffectJournalRecoveryError("persisted outbound intent does not match the claim")
    return intent


def _rebuild_recovery_settlement(
    effect_id: UUID,
    claim: DispatchClaim,
    settlement_row: tuple[object, ...] | None,
    observation_row: tuple[object, ...] | None,
) -> SettlementReceipt | None:
    """Rebuild the committed receipt from its settlement and observation rows."""
    if settlement_row is None:
        return None
    if observation_row is None:
        raise EffectJournalRecoveryError("a committed settlement is missing its observation")
    receipt = _rebuild_settlement_receipt(
        effect_id=effect_id,
        settlement_row=settlement_row,
        observation_row=observation_row[1:],
    )
    if receipt.invocation_id != claim.invocation_id:
        raise EffectJournalRecoveryError("persisted settlement does not match the attempt")
    if receipt.attempt_sequence != claim.attempt_sequence:
        raise EffectJournalRecoveryError("persisted settlement does not match the attempt")
    if receipt.claim_digest != claim.digest():
        raise EffectJournalRecoveryError("persisted settlement does not match the claim")
    return receipt


def _rebuild_recovery_predispatch(
    claim: DispatchClaim, row: tuple[object, ...] | None
) -> EffectEvidence | None:
    """Rebuild the trusted pre-dispatch proof and verify it belongs to this claim."""
    if row is None:
        return None
    (
        _sequence,
        claim_digest,
        evidence_kind,
        evidence_digest,
        observed_text,
        trusted_executor,
    ) = row
    if str(evidence_kind) != EvidenceKind.PRE_DISPATCH_FAILED.value:
        raise EffectJournalRecoveryError("persisted pre-dispatch proof has an invalid kind")
    if str(claim_digest) != claim.digest() or int(str(trusted_executor)) != 1:
        raise EffectJournalRecoveryError("persisted pre-dispatch proof does not match the claim")
    try:
        return EffectEvidence(
            kind=EvidenceKind.PRE_DISPATCH_FAILED,
            evidence_digest=str(evidence_digest),
            observed_at=_parse_utc(str(observed_text)),
            provider_reference=None,
            trusted_executor=True,
        )
    except (ValueError, TypeError) as exc:
        raise EffectJournalRecoveryError("persisted pre-dispatch proof is invalid") from exc


def _require_consistent_recovery_attempt(
    *,
    attempt_state: AttemptState,
    intent: OutboundIntent | None,
    settlement: SettlementReceipt | None,
    predispatch: EffectEvidence | None,
    attempt_evidence_digest: str | None,
) -> None:
    """Refuse a join whose rows describe a state the commits cannot produce.

    Only the four commits write these rows, so a missing or contradictory row is
    an integrity failure rather than recoverable evidence: redemption and the
    outbound intent commit together, a receipt and its settlement commit
    together, and only a proven non-dispatch claim carries pre-dispatch proof.
    """
    if settlement is not None and attempt_state is not AttemptState.RECEIPT_RECORDED:
        raise EffectJournalRecoveryError(
            "a committed settlement is recorded for an attempt that did not record its receipt"
        )
    if attempt_state is AttemptState.PRE_DISPATCH_FAILED:
        if predispatch is None:
            raise EffectJournalRecoveryError("attempt records no trusted pre-dispatch proof")
        if intent is not None or settlement is not None:
            raise EffectJournalRecoveryError(
                "pre-dispatch proof conflicts with committed outbound evidence"
            )
        return
    if attempt_state is AttemptState.CLAIMED:
        if intent is not None or settlement is not None or predispatch is not None:
            raise EffectJournalRecoveryError("a claimed attempt carries later dispatch evidence")
        return
    if attempt_state in {
        AttemptState.REDEEMED,
        AttemptState.OUTBOUND_STARTED,
        AttemptState.UNKNOWN,
    }:
        if predispatch is not None:
            raise EffectJournalRecoveryError("pre-dispatch proof conflicts with a redeemed claim")
        if intent is None:
            raise EffectJournalRecoveryError(
                "attempt records outbound dispatch without committed intent"
            )
        return
    if attempt_state is AttemptState.RECEIPT_RECORDED:
        if intent is None or settlement is None:
            raise EffectJournalRecoveryError(
                "attempt records a receipt without its committed evidence"
            )
        if predispatch is not None:
            raise EffectJournalRecoveryError("pre-dispatch proof conflicts with a recorded receipt")
        if (
            attempt_evidence_digest is None
            or attempt_evidence_digest != settlement.evidence.evidence_digest
        ):
            raise EffectJournalRecoveryError(
                "persisted attempt evidence does not match its settlement"
            )
        return
    if intent is not None or settlement is not None or predispatch is not None:
        raise EffectJournalRecoveryError("a recorded attempt carries claim evidence")


def _classify_recovery_attempt(
    attempt_state: AttemptState,
    settlement: SettlementReceipt | None,
    predispatch: EffectEvidence | None,
) -> tuple[RecoveryAttemptEvidenceClass, DispatchClaimState]:
    """Map a verified attempt join to a conservative class and claim state.

    The journal stores no separate claim row, so the claim state is derived:
    a still-claimable attempt is ``ISSUED``, a proven non-dispatch is
    ``REVOKED`` and every attempt that reached redemption is ``REDEEMED``.
    """
    if attempt_state is AttemptState.PRE_DISPATCH_FAILED:
        if predispatch is None:  # pragma: no cover - guarded by the consistency check
            raise EffectJournalRecoveryError("attempt records no trusted pre-dispatch proof")
        return RecoveryAttemptEvidenceClass.NO_EXTERNAL_REQUEST, DispatchClaimState.REVOKED
    if attempt_state is AttemptState.CLAIMED:
        return RecoveryAttemptEvidenceClass.CLAIM_UNRESOLVED, DispatchClaimState.ISSUED
    if attempt_state is AttemptState.RECORDED:
        return RecoveryAttemptEvidenceClass.UNKNOWN, DispatchClaimState.ISSUED
    if attempt_state is AttemptState.RECEIPT_RECORDED:
        if settlement is None:  # pragma: no cover - guarded by the consistency check
            raise EffectJournalRecoveryError("attempt records no committed settlement")
        return _RECOVERY_CLASS_BY_OUTCOME[settlement.outcome], DispatchClaimState.REDEEMED
    if attempt_state is AttemptState.UNKNOWN:
        return RecoveryAttemptEvidenceClass.UNKNOWN, DispatchClaimState.REDEEMED
    return RecoveryAttemptEvidenceClass.DISPATCH_UNSETTLED, DispatchClaimState.REDEEMED


def _require_recovery_effect_state(
    effect_state: EffectState,
    current_attempt_sequence: int,
    attempts: tuple[RecoveryAttemptEvidence, ...],
) -> None:
    """Prove the effect row and its attempt evidence describe one coherent boundary."""
    sequences = tuple(attempt.attempt_sequence for attempt in attempts)
    if current_attempt_sequence == 0:
        if attempts:
            raise EffectJournalRecoveryError("effect records attempts without a current attempt")
        if effect_state not in _UNDISPATCHED_EFFECT_STATES:
            raise EffectJournalRecoveryError("effect state contradicts its missing attempt")
        return
    if current_attempt_sequence > MAX_EFFECT_ATTEMPTS:
        raise EffectJournalRecoveryError("effect current attempt is outside the bounded range")
    if sequences != tuple(range(1, current_attempt_sequence + 1)):
        raise EffectJournalRecoveryError("effect attempt evidence is incomplete")
    current = attempts[-1]
    allowed = _RECOVERY_CLASSES_BY_EFFECT_STATE.get(effect_state)
    if allowed is None or current.classification not in allowed:
        raise EffectJournalRecoveryError("effect state contradicts its recorded attempt")


def _read_recovery_grants(
    connection: sqlite3.Connection, scope: RecoveryEffectScope
) -> tuple[RecoveryGrantEvidence, ...]:
    """Load every approval row granted against this exact run and tenant."""
    rows = _fetch_all(
        connection,
        "SELECT approval_id, state, version, tenant_id, run_id, task_id,"
        " proposal_digest, policy_version, authority_epoch, effect_id,"
        " invocation_id, expires_at, consumed_at, argument_sha256,"
        " authorization_sha256, preview_sha256, provisioned_at"
        " FROM effect_journal_approval"
        " WHERE owner_id = ? AND tenant_id = ? AND run_id = ?"
        " ORDER BY approval_id"
        " LIMIT ?",
        (
            str(scope.owner_id),
            str(scope.tenant_id),
            str(scope.run_id),
            RECOVERY_EVIDENCE_MAX_APPROVALS + 1,
        ),
    )
    if len(rows) > RECOVERY_EVIDENCE_MAX_APPROVALS:
        raise EffectJournalRecoveryError("recovery scope exceeds the bounded approval limit")
    grants: list[RecoveryGrantEvidence] = []
    for row in rows:
        (
            approval_id,
            state,
            version,
            tenant_text,
            run_text,
            task_text,
            proposal,
            policy_version,
            authority_epoch,
            effect_id,
            invocation_id,
            expires_text,
            consumed_text,
            argument_sha256,
            authorization_sha256,
            preview_digest,
            provisioned_text,
        ) = row
        if str(tenant_text) != str(scope.tenant_id) or str(run_text) != str(scope.run_id):
            raise EffectJournalRecoveryError("persisted approval is outside the requested scope")
        try:
            approval_state = ApprovalState(str(state))
        except ValueError as exc:
            raise EffectJournalRecoveryError("persisted approval state is invalid") from exc
        grants.append(
            RecoveryGrantEvidence(
                approval_id=_recovery_uuid(approval_id, "approval identifier"),
                state=approval_state,
                version=int(str(version)),
                run_id=_recovery_uuid(run_text, "run identifier"),
                task_id=_recovery_uuid(task_text, "task identifier"),
                proposal_digest=str(proposal),
                policy_version=str(policy_version),
                authority_epoch=int(str(authority_epoch)),
                effect_id=None
                if effect_id is None
                else _recovery_uuid(effect_id, "effect identifier"),
                invocation_id=None
                if invocation_id is None
                else _recovery_uuid(invocation_id, "invocation identifier"),
                expires_at=_parse_utc(str(expires_text)),
                consumed_at=None if consumed_text is None else _parse_utc(str(consumed_text)),
                argument_sha256=_recovery_optional_text(argument_sha256),
                authorization_sha256=_recovery_optional_text(authorization_sha256),
                preview_digest=_recovery_optional_text(preview_digest),
                provisioned_at=(
                    None if provisioned_text is None else _parse_utc(str(provisioned_text))
                ),
            )
        )
    return tuple(grants)


def _read_recovery_lease(
    connection: sqlite3.Connection, scope: RecoveryEffectScope
) -> RecoveryLeaseEvidence | None:
    """Load the persisted lease fence row for the run, if one exists."""
    row = _fetch_one(
        connection,
        "SELECT tenant_id, holder_id, fence, expires_at, policy_version, authority_epoch"
        " FROM effect_journal_lease WHERE owner_id = ? AND tenant_id = ? AND run_id = ?",
        (str(scope.owner_id), str(scope.tenant_id), str(scope.run_id)),
    )
    if row is None:
        return None
    tenant_text, holder_text, fence_token, expires_text, policy_version, authority_epoch = row
    if str(tenant_text) != str(scope.tenant_id):
        raise EffectJournalRecoveryError("persisted lease is outside the requested scope")
    return RecoveryLeaseEvidence(
        tenant_id=_recovery_uuid(tenant_text, "tenant identifier"),
        holder_id=_recovery_uuid(holder_text, "lease holder identifier"),
        fence=int(str(fence_token)),
        expires_at=_parse_utc(str(expires_text)),
        policy_version=str(policy_version),
        authority_epoch=int(str(authority_epoch)),
    )


def read_effect_recovery_evidence(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    scope: RecoveryEffectScope,
) -> RecoveryJournalSnapshot:
    """Read one complete bounded run-scoped evidence snapshot for recovery.

    The read runs under a single ``BEGIN`` read transaction on an idle
    caller-supplied connection, so every row belongs to one consistent SQLite
    snapshot. It never writes, upgrades the lock, samples a clock or contacts a
    provider, and it returns only typed identifiers, states and digests.

    Only the authenticated principal's owner and the explicit scope's tenant and
    run are read. Each effect, attempt, outbound intent, settlement and claim
    digest is re-derived from persisted metadata, so a missing or contradictory
    row is an integrity failure. A scope that exceeds the bounded effect,
    approval or per-effect attempt limits is refused rather than truncated, and
    any unreadable or interrupted read raises ``EffectJournalRecoveryError``:
    recovery must treat every raise as "unavailable", never as "no evidence".
    """
    _require_recovery_scope(principal, scope)
    try:
        with _read_transaction(connection):
            snapshot = RecoveryJournalSnapshot(
                scope=scope,
                effects=_read_recovery_effects(connection, scope),
                grants=_read_recovery_grants(connection, scope),
                lease=_read_recovery_lease(connection, scope),
            )
        return snapshot
    except (EffectJournalDenied, EffectJournalRecoveryError):
        raise
    except EffectJournalError as exc:
        raise EffectJournalRecoveryError(str(exc)) from exc
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        raise EffectJournalRecoveryError("effect recovery evidence is unavailable") from None


__all__ = [
    "CLAIM_LIFETIME",
    "EFFECT_JOURNAL_SCHEMA_VERSION",
    "EffectJournalConflict",
    "EffectJournalDenied",
    "EffectJournalError",
    "EffectJournalInitializationError",
    "EffectJournalRecoveryError",
    "MAX_LEASE_LIFETIME",
    "RECOVERY_EVIDENCE_MAX_APPROVALS",
    "RECOVERY_EVIDENCE_MAX_EFFECTS",
    "LeaseProvisioningRequest",
    "PreDispatchFailureReceipt",
    "PreDispatchFailureRequest",
    "RecoveryAttemptEvidence",
    "RecoveryAttemptEvidenceClass",
    "RecoveryEffectEvidence",
    "RecoveryEffectScope",
    "RecoveryGrantEvidence",
    "RecoveryJournalSnapshot",
    "RecoveryLeaseEvidence",
    "TrustedApprovalGrant",
    "TrustedAuthority",
    "authorize_effect_attempt",
    "ensure_effect_journal_schema",
    "invalidated_restore_claim_digest",
    "persist_trusted_approval",
    "provision_lease_fence",
    "read_effect_recovery_evidence",
    "record_pre_dispatch_failure",
    "redeem_effect_claim",
    "settle_effect_attempt",
]
