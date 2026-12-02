"""Principal-bound durable effect-journal operations for the SQLite adapter.

Scope
-----
This module wires the reviewed effect-journal transactions from
:mod:`yantra.storage.effect_sql` to the real single-writer SQLite engine:

* trusted approval grants and lease fences are ordinary writer commands;
* transaction A (authorize / declare a consequence) and transaction B (redeem
  the claim / admit dispatch) are ordinary writer commands that additionally
  require a host-configured, writer-measured emergency reserve;
* transaction C (receipt settlement) and the proven pre-dispatch failure commit
  use the reserved settlement lane, so a previously authorized effect can still
  be settled truthfully while ordinary work is paused under disk or WAL
  pressure.

Trust boundary
--------------
* Every operation takes typed, frozen contract models only. No public method
  accepts a callback, connection, SQL string or arbitrary callable.
* Every operation also proves, on the same writer connection and before its
  journal transaction starts, that the binding's ``run_id`` (and, for an
  approval, its ``session_id``) names a committed ``runs`` row joined to a
  ``sessions`` row of the authenticated owner and tenant. A fabricated, absent
  or cross-tenant run is denied before any journal row is written.
* The trusted clock/policy/epoch source is supplied by the host once, at
  ``SQLiteStorage.open(effect_authority=...)``, and is sampled by
  ``effect_sql`` *inside* the ``BEGIN IMMEDIATE`` transaction on the writer
  thread. A caller can therefore neither age a pre-lock sample nor back-date an
  expiry, and blocking sampling never happens on the asyncio loop.
* Every transaction runs to completion inside one synchronous writer command;
  no ``await`` or external call happens while the database transaction is open.

What this module deliberately does not claim
--------------------------------------------
* It does not perform external dispatch, provider queries, recovery runs,
  retry-authority provisioning or restore fencing.
* It does not decide whether an external call may cross the network boundary;
  it commits transaction A, the claim redemption in transaction B and the
  receipt in transaction C, and leaves provider execution to the runtime.
"""

from __future__ import annotations

import functools
import sqlite3
from collections.abc import Callable
from typing import Protocol, TypeVar
from uuid import UUID

from yantra.core.identity import Principal
from yantra.storage.effect_contract import (
    AuthorizeAttemptReceipt,
    AuthorizeAttemptRequest,
    EffectBinding,
    LeaseFence,
    RedeemClaimReceipt,
    RedeemClaimRequest,
    SettleAttemptReceipt,
    SettleAttemptRequest,
)
from yantra.storage.effect_sql import (
    EffectJournalDenied,
    EffectJournalError,
    LeaseProvisioningRequest,
    OriginalRetryGrant,
    PreDispatchFailureReceipt,
    PreDispatchFailureRequest,
    TrustedApprovalGrant,
    TrustedAuthority,
    authorize_effect_attempt,
    persist_trusted_approval,
    provision_lease_fence,
    record_pre_dispatch_failure,
    redeem_effect_claim,
    settle_effect_attempt,
)
from yantra.tools.approvals import ApprovalDecision, ApprovalRequest

_ResultT = TypeVar("_ResultT")


class EffectJournalUnavailableError(EffectJournalError):
    """The host did not supply the authority needed to run the journal.

    No transaction is committed. Ordinary session, message, event and
    transition storage is unaffected; only effect-journal operations fail
    closed until the host reopens with a trusted authority source.
    """

    code = "effect_journal_unavailable"


class EffectAuthoritySource(Protocol):
    """Host-owned source of the current trusted clock, policy and epoch.

    ``sample`` must be local and bounded: it reads process state only and never
    performs I/O, because ``effect_sql`` calls it while holding the write lock.
    Implementations are supplied once at :meth:`SQLiteStorage.open`; they are
    never passed through a public per-operation boundary.
    """

    def sample(self) -> TrustedAuthority:
        """Return the current trusted authority for one write transaction."""
        ...


class EffectWriter(Protocol):
    """The subset of the SQLite engine the journal adapter needs."""

    async def submit_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary writer command."""
        ...

    async def submit_effect_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one ordinary writer command that requires a measured reserve."""
        ...

    async def submit_critical_write(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        demand_bytes: int | None = None,
    ) -> _ResultT:
        """Run one reserved settlement command."""
        ...


def _require_bound_run(
    connection: sqlite3.Connection,
    *,
    principal: Principal,
    run_id: UUID,
    session_id: UUID | None = None,
) -> None:
    """Fail closed unless ``run_id`` is a run in the caller's scope.

    The check joins the committed ``runs`` row to its owning ``sessions`` row on
    the writer connection, so a persisted lease, approval or effect command can
    never name a run that does not exist or whose session belongs to another
    owner or tenant. When the trusted approval path supplies ``session_id``, the
    run must additionally belong to exactly that session.

    It intentionally runs before ``effect_sql`` opens its ``BEGIN IMMEDIATE``
    transaction. The writer command is synchronous and owns the single write
    connection, so no other writer can insert or delete the run between this
    check and the journal commit. A rejection writes nothing, consumes no
    approval and samples no host authority.
    """
    statement = (
        "SELECT 1 FROM runs AS r JOIN sessions AS s ON s.session_id = r.session_id"
        " WHERE r.run_id = ? AND s.owner_id = ? AND s.tenant_id = ?"
    )
    parameters = [str(run_id), str(principal.owner_id), str(principal.tenant_id)]
    if session_id is not None:
        statement += " AND s.session_id = ?"
        parameters.append(str(session_id))
    if connection.execute(statement, parameters).fetchone() is None:
        raise EffectJournalDenied(
            "effect journal run is not an existing run of the authenticated owner and tenant"
        )


def _scoped_operation[ResultT](
    operation: Callable[[sqlite3.Connection], ResultT],
    *,
    principal: Principal,
    run_id: UUID,
    session_id: UUID | None = None,
) -> Callable[[sqlite3.Connection], ResultT]:
    """Wrap one writer operation with the run/session scope proof."""

    def scoped(connection: sqlite3.Connection) -> ResultT:
        _require_bound_run(connection, principal=principal, run_id=run_id, session_id=session_id)
        return operation(connection)

    return scoped


class SQLiteEffectJournal:
    """Owner/tenant-bound effect journal over one SQLite writer engine."""

    def __init__(
        self,
        engine: EffectWriter,
        principal: Principal,
        authority: EffectAuthoritySource | None,
    ) -> None:
        self._engine = engine
        self._principal = principal
        self._authority = authority

    @property
    def principal(self) -> Principal:
        """Return the immutable principal this journal was bound to."""
        return self._principal

    def _scoped(
        self,
        operation: Callable[[sqlite3.Connection], _ResultT],
        *,
        run_id: UUID,
        session_id: UUID | None = None,
    ) -> Callable[[sqlite3.Connection], _ResultT]:
        """Bind one writer operation to a committed run in the principal's scope."""
        return _scoped_operation(
            operation,
            principal=self._principal,
            run_id=run_id,
            session_id=session_id,
        )

    def _sample_authority(self) -> TrustedAuthority:
        """Sample the host authority inside the writer transaction.

        Raises :class:`EffectJournalUnavailableError` when the host did not bind
        an authority source, so the transaction rolls back with nothing written.
        """
        if self._authority is None:
            raise EffectJournalUnavailableError(
                "no host effect-authority source is configured for this store"
            )
        return self._authority.sample()

    async def persist_trusted_approval(
        self,
        request: ApprovalRequest,
        decision: ApprovalDecision,
        *,
        binding: EffectBinding,
    ) -> TrustedApprovalGrant:
        """Persist one host-approved, single-use approval grant (ordinary lane)."""
        return await self._engine.submit_write(
            self._scoped(
                functools.partial(
                    persist_trusted_approval,
                    principal=self._principal,
                    request=request,
                    decision=decision,
                    binding=binding,
                    sample_authority=self._sample_authority,
                ),
                run_id=request.run_id,
                session_id=request.session_id,
            )
        )

    async def provision_lease_fence(self, request: LeaseProvisioningRequest) -> LeaseFence:
        """Insert or rotate one live lease fence (ordinary lane)."""
        return await self._engine.submit_write(
            self._scoped(
                functools.partial(
                    provision_lease_fence,
                    principal=self._principal,
                    request=request,
                    sample_authority=self._sample_authority,
                ),
                run_id=request.binding.run_id,
            )
        )

    async def authorize_effect_attempt(
        self,
        request: AuthorizeAttemptRequest,
        *,
        invocation_id: UUID,
        claim_id: UUID,
        original_retry_grant: OriginalRetryGrant | None = None,
    ) -> AuthorizeAttemptReceipt:
        """Commit transaction A under a measured reserve (ordinary lane)."""
        return await self._engine.submit_effect_write(
            self._scoped(
                functools.partial(
                    authorize_effect_attempt,
                    principal=self._principal,
                    request=request,
                    invocation_id=invocation_id,
                    claim_id=claim_id,
                    sample_authority=self._sample_authority,
                    original_retry_grant=original_retry_grant,
                ),
                run_id=request.effect.binding.run_id,
            )
        )

    async def redeem_effect_claim(self, request: RedeemClaimRequest) -> RedeemClaimReceipt:
        """Commit transaction B under a measured reserve (ordinary lane)."""
        return await self._engine.submit_effect_write(
            self._scoped(
                functools.partial(
                    redeem_effect_claim,
                    principal=self._principal,
                    request=request,
                    sample_authority=self._sample_authority,
                ),
                run_id=request.claim.binding.run_id,
            )
        )

    async def settle_effect_attempt(self, request: SettleAttemptRequest) -> SettleAttemptReceipt:
        """Commit transaction C on the reserved settlement lane."""
        return await self._engine.submit_critical_write(
            self._scoped(
                functools.partial(
                    settle_effect_attempt,
                    principal=self._principal,
                    request=request,
                    sample_authority=self._sample_authority,
                ),
                run_id=request.binding.run_id,
            )
        )

    async def record_pre_dispatch_failure(
        self, request: PreDispatchFailureRequest
    ) -> PreDispatchFailureReceipt:
        """Commit proven non-dispatch on the reserved settlement lane."""
        return await self._engine.submit_critical_write(
            self._scoped(
                functools.partial(
                    record_pre_dispatch_failure,
                    principal=self._principal,
                    request=request,
                    sample_authority=self._sample_authority,
                ),
                run_id=request.binding.run_id,
            )
        )


__all__ = [
    "EffectAuthoritySource",
    "EffectJournalUnavailableError",
    "SQLiteEffectJournal",
]
