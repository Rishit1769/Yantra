"""Bounded process-local provider token/cost reservation ledger.

This module is the accounting half of §5.6: before a provider attempt is
dispatched the gateway reserves a *known* finite token estimate and a
``Decimal`` USD estimate against global and per-account ceilings, in one
critical section. A reservation is evidence of possible spend, never a claim
that spend happened; only a settlement records consumption.

Design rules enforced here:

* Known estimates are reserved atomically against every applicable ceiling.
  Nothing is mutated before all checks pass, so a rejected reservation carries
  no partial state.
* Global and per-account ceilings are token and cost ceilings over
  ``reserved + spent``. Actual usage above an estimate is still recorded, which
  can leave a negative remaining balance and deny future admission.
* A settlement happens exactly once per reservation. Duplicate, stale and
  foreign handles are rejected rather than double-counted.
* Unknown usage or cost stays unknown. When the attempt was dispatched and the
  actual value is unknown, the reserved estimate is retained as an explicitly
  labelled conservative estimate and the unknown is counted separately; the
  ledger never reports it as observed.
* Proven pre-dispatch rejection releases the estimate without spending.
* An estimate that cannot be derived is rejected while a strict applicable
  limit exists. ``strict_estimates=False`` admits such reservations explicitly
  without counting them toward a ceiling; the snapshot exposes both counts.

Reservations, the account table and every counter are bounded. State is
process-local and is not persisted across restarts; there is no reset, no
external billing call and no model or pricing policy change here.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yantra.core.errors import ExecutionBudgetError
from yantra.providers.attempt_gate import ProviderEndpointKey

DEFAULT_MAX_IN_FLIGHT_TOTAL: Final = 256
DEFAULT_MAX_IN_FLIGHT_PER_ACCOUNT: Final = 16
DEFAULT_MAX_KNOWN_ACCOUNTS: Final = 1024
_MAX_COST_DECIMAL_PLACES: Final = 256
_COST_CONTEXT: Final = Context(prec=1024)

BudgetDimension = Literal["tokens", "cost"]
BudgetScope = Literal["global", "account"]
SaturationScope = Literal["global", "account", "accounts"]


class AttemptBudgetError(ExecutionBudgetError):
    """Base class for provider attempt token/cost budget errors."""

    code = "attempt_budget_error"


class AttemptBudgetExceededError(AttemptBudgetError):
    """A known estimate would push ``reserved + spent`` past an applicable ceiling."""

    code = "attempt_budget_exceeded"

    def __init__(
        self,
        message: str,
        *,
        key: ProviderEndpointKey,
        dimension: BudgetDimension,
        scope: BudgetScope,
        limit: int | Decimal,
        consumed: int | Decimal,
    ) -> None:
        self.key = key
        self.dimension = dimension
        self.scope = scope
        self.limit = limit
        self.consumed = consumed
        super().__init__(message)


class AttemptBudgetUnestimableError(AttemptBudgetError):
    """A strict limit applies but the caller supplied no estimate for its dimension."""

    code = "attempt_budget_unestimable"

    def __init__(
        self,
        message: str,
        *,
        key: ProviderEndpointKey,
        dimension: BudgetDimension,
    ) -> None:
        self.key = key
        self.dimension = dimension
        super().__init__(message)


class AttemptBudgetSaturationError(AttemptBudgetError):
    """A bounded in-flight or account-table limit would be exceeded."""

    code = "attempt_budget_saturated"

    def __init__(
        self,
        message: str,
        *,
        key: ProviderEndpointKey,
        scope: SaturationScope,
        limit: int,
    ) -> None:
        self.key = key
        self.scope = scope
        self.limit = limit
        super().__init__(message)


class AttemptBudgetUnconfiguredAccountError(AttemptBudgetError):
    """The ledger was restricted to an explicit account set and the key is not in it."""

    code = "attempt_budget_unconfigured_account"

    def __init__(self, message: str, *, key: ProviderEndpointKey) -> None:
        self.key = key
        super().__init__(message)


class InvalidAttemptReservationError(AttemptBudgetError):
    """A reservation handle was settled twice, after release, or against another ledger."""

    code = "invalid_attempt_reservation"

    def __init__(
        self,
        message: str,
        *,
        reservation_id: UUID,
        key: ProviderEndpointKey,
    ) -> None:
        self.reservation_id = reservation_id
        self.key = key
        super().__init__(message)


class UnknownSettlementReason(StrEnum):
    """Why an attempt's actual usage or cost is not known to the ledger."""

    AMBIGUOUS_ACCEPTANCE = "ambiguous_acceptance"
    TIMEOUT_AFTER_SUBMISSION = "timeout_after_submission"
    CANCELLED_IN_FLIGHT = "cancelled_in_flight"
    USAGE_NOT_REPORTED = "usage_not_reported"


class AttemptBudgetConfig(BaseModel):
    """Explicit, finite reservation and settlement limits.

    Every ceiling is optional. A token/cost limit that is configured makes an
    estimate for that dimension mandatory while ``strict_estimates`` is true.
    ``configured_accounts`` restricts admission to a known account set.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    max_in_flight_total: int = Field(default=DEFAULT_MAX_IN_FLIGHT_TOTAL, ge=1, le=65536)
    max_in_flight_per_account: int = Field(
        default=DEFAULT_MAX_IN_FLIGHT_PER_ACCOUNT, ge=1, le=65536
    )
    max_known_accounts: int = Field(default=DEFAULT_MAX_KNOWN_ACCOUNTS, ge=1, le=65536)
    global_token_limit: int | None = Field(default=None, ge=0)
    global_cost_limit_usd: Decimal | None = Field(default=None, ge=0)
    account_token_limit: int | None = Field(default=None, ge=0)
    account_cost_limit_usd: Decimal | None = Field(default=None, ge=0)
    strict_estimates: bool = True
    configured_accounts: frozenset[ProviderEndpointKey] | None = None

    @field_validator("global_cost_limit_usd", "account_cost_limit_usd")
    @classmethod
    def cost_limit_precision_is_bounded(cls, value: Decimal | None) -> Decimal | None:
        if value is not None:
            _require_nonnegative_decimal(value, name="USD cost limit")
        return value

    @model_validator(mode="after")
    def configured_accounts_fit(self) -> Self:
        configured = self.configured_accounts
        if configured is not None and len(configured) > self.max_known_accounts:
            raise ValueError("configured_accounts cannot exceed max_known_accounts")
        return self


@dataclass(frozen=True, slots=True)
class AttemptSettlement:
    """Evidence recorded when a reservation is settled exactly once.

    ``*_observed`` is only true when the caller supplied that actual value.
    ``retained_estimate`` marks spend recorded from the reservation because the
    actual value was unknown; it is a conservative estimate, not an observation.
    """

    reservation_id: UUID
    key: ProviderEndpointKey
    tokens_spent: int
    cost_usd_spent: Decimal
    tokens_observed: bool
    cost_observed: bool
    retained_estimate: bool
    reason: UnknownSettlementReason | None

    @property
    def usage_observed(self) -> bool:
        """True only when both token and cost actuals were supplied."""
        return self.tokens_observed and self.cost_observed


class AttemptAccountBudgetSnapshot(BaseModel):
    """Read-only, credential-free view of one account's reservation balance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key_id: str
    provider_id: str
    endpoint_policy: str
    account_id: str
    in_flight: int = Field(ge=0)
    unknown_estimates_in_flight: int = Field(ge=0)
    reserved_tokens: int = Field(ge=0)
    reserved_cost_usd: Decimal = Field(ge=0)
    spent_tokens: int = Field(ge=0)
    spent_cost_usd: Decimal = Field(ge=0)
    observed_tokens: int = Field(ge=0)
    observed_cost_usd: Decimal = Field(ge=0)
    retained_tokens: int = Field(ge=0)
    retained_cost_usd: Decimal = Field(ge=0)
    token_limit: int | None = Field(default=None, ge=0)
    cost_limit_usd: Decimal | None = Field(default=None, ge=0)
    remaining_tokens: int | None = None
    remaining_cost_usd: Decimal | None = None
    settlements: int = Field(ge=0)
    unknown_settlements: int = Field(ge=0)
    released_pre_dispatch: int = Field(ge=0)


class AttemptBudgetSnapshot(BaseModel):
    """Consistent global view of reservations, spend evidence and rejections."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_in_flight_total: int = Field(ge=1)
    max_in_flight_per_account: int = Field(ge=1)
    global_token_limit: int | None = Field(default=None, ge=0)
    global_cost_limit_usd: Decimal | None = Field(default=None, ge=0)
    account_token_limit: int | None = Field(default=None, ge=0)
    account_cost_limit_usd: Decimal | None = Field(default=None, ge=0)
    strict_estimates: bool
    in_flight: int = Field(ge=0)
    unknown_estimates_in_flight: int = Field(ge=0)
    reserved_tokens: int = Field(ge=0)
    reserved_cost_usd: Decimal = Field(ge=0)
    spent_tokens: int = Field(ge=0)
    spent_cost_usd: Decimal = Field(ge=0)
    observed_tokens: int = Field(ge=0)
    observed_cost_usd: Decimal = Field(ge=0)
    retained_tokens: int = Field(ge=0)
    retained_cost_usd: Decimal = Field(ge=0)
    remaining_tokens: int | None = None
    remaining_cost_usd: Decimal | None = None
    settlements_total: int = Field(ge=0)
    unknown_settlements_total: int = Field(ge=0)
    estimate_retained_total: int = Field(ge=0)
    released_pre_dispatch_total: int = Field(ge=0)
    admission_rejections_total: int = Field(ge=0)
    exceeded_rejections_total: int = Field(ge=0)
    unestimable_rejections_total: int = Field(ge=0)
    saturation_rejections_total: int = Field(ge=0)
    unconfigured_account_rejections_total: int = Field(ge=0)
    tracked_accounts: int = Field(ge=0)
    accounts: tuple[AttemptAccountBudgetSnapshot, ...]


@dataclass(slots=True)
class _AccountState:
    """Mutable per-account balance; only touched while holding the ledger lock."""

    key: ProviderEndpointKey
    in_flight: int = 0
    unknown_in_flight: int = 0
    reserved_tokens: int = 0
    reserved_cost_usd: Decimal = Decimal("0")
    spent_tokens: int = 0
    spent_cost_usd: Decimal = Decimal("0")
    observed_tokens: int = 0
    observed_cost_usd: Decimal = Decimal("0")
    retained_tokens: int = 0
    retained_cost_usd: Decimal = Decimal("0")
    settlements: int = 0
    unknown_settlements: int = 0
    released_pre_dispatch: int = 0


@dataclass(frozen=True, slots=True)
class AttemptBudgetReservation:
    """Immutable handle for one reserved estimate against global and account ceilings."""

    reservation_id: UUID
    key: ProviderEndpointKey
    reserved_tokens: int | None
    reserved_cost_usd: Decimal | None
    _ledger: ProviderAttemptBudget = field(repr=False)

    @property
    def settled(self) -> bool:
        """Advisory read: true once the handle was settled or released."""
        return self._ledger.is_settled(self)

    @property
    def estimate_is_unknown(self) -> bool:
        """True when at least one dimension was admitted without an estimate."""
        return self.reserved_tokens is None or self.reserved_cost_usd is None

    async def settle_observed(
        self,
        *,
        tokens: int | None,
        cost_usd: Decimal | None,
    ) -> AttemptSettlement:
        """Settle with actual values; ``None`` keeps that dimension unknown."""
        return await self._ledger.settle_observed(self, tokens=tokens, cost_usd=cost_usd)

    async def settle_unknown(self, reason: UnknownSettlementReason) -> AttemptSettlement:
        """Settle an attempt whose actual usage/cost cannot be known."""
        return await self._ledger.settle_unknown(self, reason)

    async def release_unspent(self) -> bool:
        """Release a proven pre-dispatch rejection without spending; idempotent."""
        return await self._ledger.release_unspent(self)


class ProviderAttemptBudget:
    """Atomic token/cost reservation ledger with global and per-account ceilings.

    All checks and mutations happen under one :class:`asyncio.Lock`; no code
    inside the critical section awaits I/O. Reservation stays process-local and
    is deliberately non-blocking: an unaffordable estimate is rejected, never
    queued, so a first-come attempt can only mutate state when it already fits.
    """

    def __init__(self, config: AttemptBudgetConfig) -> None:
        self._config = config
        self._lock = asyncio.Lock()
        self._accounts: OrderedDict[ProviderEndpointKey, _AccountState] = OrderedDict()
        self._active: dict[UUID, AttemptBudgetReservation] = {}
        self._in_flight = 0
        self._unknown_in_flight = 0
        self._reserved_tokens = 0
        self._reserved_cost = Decimal("0")
        self._spent_tokens = 0
        self._spent_cost = Decimal("0")
        self._observed_tokens = 0
        self._observed_cost = Decimal("0")
        self._retained_tokens = 0
        self._retained_cost = Decimal("0")
        self._settlements = 0
        self._unknown_settlements = 0
        self._estimate_retained = 0
        self._released_pre_dispatch = 0
        self._admission_rejections = 0
        self._exceeded_rejections = 0
        self._unestimable_rejections = 0
        self._saturation_rejections = 0
        self._unconfigured_account_rejections = 0

    @property
    def config(self) -> AttemptBudgetConfig:
        """The immutable ledger configuration."""
        return self._config

    async def reserve(
        self,
        key: ProviderEndpointKey,
        *,
        tokens: int | None = None,
        cost_usd: Decimal | None = None,
    ) -> AttemptBudgetReservation:
        """Reserve a known estimate against every applicable ceiling.

        Raises :class:`AttemptBudgetUnconfiguredAccountError`,
        :class:`AttemptBudgetUnestimableError`, :class:`AttemptBudgetExceededError`
        or :class:`AttemptBudgetSaturationError`. No state is mutated on either
        path.
        """
        if tokens is not None:
            _require_nonnegative_int(tokens, name="tokens")
        if cost_usd is not None:
            _require_nonnegative_decimal(cost_usd, name="cost_usd")

        async with self._accounting():
            allowed = self._config.configured_accounts
            if allowed is not None and key not in allowed:
                self._admission_rejections += 1
                self._unconfigured_account_rejections += 1
                raise AttemptBudgetUnconfiguredAccountError(
                    f"account {key.key_id} is not configured for this budget",
                    key=key,
                )

            state = self._accounts.get(key)
            in_flight = state.in_flight if state is not None else 0

            if state is not None and in_flight >= self._config.max_in_flight_per_account:
                self._admission_rejections += 1
                self._saturation_rejections += 1
                raise AttemptBudgetSaturationError(
                    f"account {key.key_id} is at its in-flight reservation limit",
                    key=key,
                    scope="account",
                    limit=self._config.max_in_flight_per_account,
                )
            if self._in_flight >= self._config.max_in_flight_total:
                self._admission_rejections += 1
                self._saturation_rejections += 1
                raise AttemptBudgetSaturationError(
                    "attempt budget is at its global in-flight reservation limit",
                    key=key,
                    scope="global",
                    limit=self._config.max_in_flight_total,
                )

            token_estimate = tokens if tokens is not None else 0
            cost_estimate = cost_usd if cost_usd is not None else Decimal("0")

            self._require_estimate_locked(key, tokens, cost_usd)
            self._require_within_limits_locked(
                key,
                state,
                tokens=token_estimate,
                cost_usd=cost_estimate,
            )

            target = self._state_for_key_locked(key)
            return self._mint_locked(target, key, tokens, cost_usd)

    async def settle_observed(
        self,
        reservation: AttemptBudgetReservation,
        *,
        tokens: int | None,
        cost_usd: Decimal | None,
    ) -> AttemptSettlement:
        """Record supplied actuals once; unknown dimensions retain their estimate."""
        if tokens is not None:
            _require_nonnegative_int(tokens, name="tokens")
        if cost_usd is not None:
            _require_nonnegative_decimal(cost_usd, name="cost_usd")

        async with self._accounting():
            state = self._require_active_locked(reservation)
            tokens_observed = tokens is not None
            cost_observed = cost_usd is not None
            tokens_spent = (
                tokens if tokens is not None else _int_or_zero(reservation.reserved_tokens)
            )
            cost_spent = (
                cost_usd
                if cost_usd is not None
                else _decimal_or_zero(reservation.reserved_cost_usd)
            )
            retained = (not tokens_observed and reservation.reserved_tokens is not None) or (
                not cost_observed and reservation.reserved_cost_usd is not None
            )
            self._retire_locked(state, reservation)
            return self._commit_locked(
                state,
                reservation,
                tokens_spent=tokens_spent,
                cost_spent=cost_spent,
                tokens_observed=tokens_observed,
                cost_observed=cost_observed,
                retained_estimate=retained,
                reason=None,
            )

    async def settle_unknown(
        self,
        reservation: AttemptBudgetReservation,
        reason: UnknownSettlementReason,
    ) -> AttemptSettlement:
        """Settle an attempt whose actual usage/cost is unknown.

        The reserved estimate is retained as conservative possible spend and the
        settlement is counted as unknown. Nothing is reported as observed.
        """
        reason = UnknownSettlementReason(reason)

        async with self._accounting():
            state = self._require_active_locked(reservation)
            tokens_spent = _int_or_zero(reservation.reserved_tokens)
            cost_spent = _decimal_or_zero(reservation.reserved_cost_usd)
            retained = (
                reservation.reserved_tokens is not None or reservation.reserved_cost_usd is not None
            )
            self._retire_locked(state, reservation)
            return self._commit_locked(
                state,
                reservation,
                tokens_spent=tokens_spent,
                cost_spent=cost_spent,
                tokens_observed=False,
                cost_observed=False,
                retained_estimate=retained,
                reason=reason,
            )

    async def release_unspent(self, reservation: AttemptBudgetReservation) -> bool:
        """Release a reservation without spending; ``True`` only for the first call."""
        async with self._accounting():
            state = self._accounts.get(reservation.key)
            if state is None or self._active.get(reservation.reservation_id) is not reservation:
                return False
            self._retire_locked(state, reservation)
            state.released_pre_dispatch += 1
            self._released_pre_dispatch += 1
            return True

    def is_settled(self, reservation: AttemptBudgetReservation) -> bool:
        """Advisory read of one handle's lifecycle; a foreign handle reads as settled."""
        return self._active.get(reservation.reservation_id) is not reservation

    async def snapshot(self) -> AttemptBudgetSnapshot:
        """Return a consistent, credential-free view of every balance."""
        async with self._accounting():
            accounts = tuple(self._account_snapshot(state) for state in self._accounts.values())
            return AttemptBudgetSnapshot(
                max_in_flight_total=self._config.max_in_flight_total,
                max_in_flight_per_account=self._config.max_in_flight_per_account,
                global_token_limit=self._config.global_token_limit,
                global_cost_limit_usd=self._config.global_cost_limit_usd,
                account_token_limit=self._config.account_token_limit,
                account_cost_limit_usd=self._config.account_cost_limit_usd,
                strict_estimates=self._config.strict_estimates,
                in_flight=self._in_flight,
                unknown_estimates_in_flight=self._unknown_in_flight,
                reserved_tokens=self._reserved_tokens,
                reserved_cost_usd=self._reserved_cost,
                spent_tokens=self._spent_tokens,
                spent_cost_usd=self._spent_cost,
                observed_tokens=self._observed_tokens,
                observed_cost_usd=self._observed_cost,
                retained_tokens=self._retained_tokens,
                retained_cost_usd=self._retained_cost,
                remaining_tokens=_remaining_int(
                    self._config.global_token_limit,
                    self._spent_tokens + self._reserved_tokens,
                ),
                remaining_cost_usd=_remaining_decimal(
                    self._config.global_cost_limit_usd,
                    self._spent_cost + self._reserved_cost,
                ),
                settlements_total=self._settlements,
                unknown_settlements_total=self._unknown_settlements,
                estimate_retained_total=self._estimate_retained,
                released_pre_dispatch_total=self._released_pre_dispatch,
                admission_rejections_total=self._admission_rejections,
                exceeded_rejections_total=self._exceeded_rejections,
                unestimable_rejections_total=self._unestimable_rejections,
                saturation_rejections_total=self._saturation_rejections,
                unconfigured_account_rejections_total=(self._unconfigured_account_rejections),
                tracked_accounts=len(self._accounts),
                accounts=accounts,
            )

    @asynccontextmanager
    async def _accounting(self) -> AsyncGenerator[None]:
        # Hold a private arithmetic context so caller precision and rounding
        # cannot make a strict ceiling optimistic or corrupt an existing balance.
        async with self._lock:
            with localcontext(_COST_CONTEXT):
                yield

    # -- internals (ledger lock held by the caller) -------------------------

    def _require_estimate_locked(
        self,
        key: ProviderEndpointKey,
        tokens: int | None,
        cost_usd: Decimal | None,
    ) -> None:
        if not self._config.strict_estimates:
            return
        if tokens is None and (
            self._config.global_token_limit is not None
            or self._config.account_token_limit is not None
        ):
            self._admission_rejections += 1
            self._unestimable_rejections += 1
            raise AttemptBudgetUnestimableError(
                f"a token estimate is required before dispatch for {key.key_id}",
                key=key,
                dimension="tokens",
            )
        if cost_usd is None and (
            self._config.global_cost_limit_usd is not None
            or self._config.account_cost_limit_usd is not None
        ):
            self._admission_rejections += 1
            self._unestimable_rejections += 1
            raise AttemptBudgetUnestimableError(
                f"a cost estimate is required before dispatch for {key.key_id}",
                key=key,
                dimension="cost",
            )

    def _require_within_limits_locked(
        self,
        key: ProviderEndpointKey,
        state: _AccountState | None,
        *,
        tokens: int,
        cost_usd: Decimal,
    ) -> None:
        account_tokens = state.spent_tokens + state.reserved_tokens if state is not None else 0
        account_cost = (
            state.spent_cost_usd + state.reserved_cost_usd if state is not None else Decimal("0")
        )
        global_tokens = self._spent_tokens + self._reserved_tokens
        global_cost = self._spent_cost + self._reserved_cost

        limit = self._config.global_token_limit
        if limit is not None and global_tokens + tokens > limit:
            self._reject_exceeded(key, "tokens", "global", limit, global_tokens + tokens)
        limit = self._config.account_token_limit
        if limit is not None and account_tokens + tokens > limit:
            self._reject_exceeded(key, "tokens", "account", limit, account_tokens + tokens)
        cost_limit = self._config.global_cost_limit_usd
        if cost_limit is not None and global_cost + cost_usd > cost_limit:
            self._reject_exceeded(key, "cost", "global", cost_limit, global_cost + cost_usd)
        cost_limit = self._config.account_cost_limit_usd
        if cost_limit is not None and account_cost + cost_usd > cost_limit:
            self._reject_exceeded(key, "cost", "account", cost_limit, account_cost + cost_usd)

    def _reject_exceeded(
        self,
        key: ProviderEndpointKey,
        dimension: BudgetDimension,
        scope: BudgetScope,
        limit: int | Decimal,
        consumed: int | Decimal,
    ) -> None:
        self._admission_rejections += 1
        self._exceeded_rejections += 1
        raise AttemptBudgetExceededError(
            f"{scope} {dimension} ceiling would be exceeded for {key.key_id}",
            key=key,
            dimension=dimension,
            scope=scope,
            limit=limit,
            consumed=consumed,
        )

    def _state_for_key_locked(self, key: ProviderEndpointKey) -> _AccountState:
        state = self._accounts.get(key)
        if state is not None:
            self._accounts.move_to_end(key)
            return state
        while len(self._accounts) >= self._config.max_known_accounts:
            victim = next(
                (
                    candidate
                    for candidate, candidate_state in self._accounts.items()
                    if self._is_evictable_locked(candidate_state)
                ),
                None,
            )
            if victim is None:
                self._admission_rejections += 1
                self._saturation_rejections += 1
                raise AttemptBudgetSaturationError(
                    "attempt budget account table is full and every account is retained",
                    key=key,
                    scope="accounts",
                    limit=self._config.max_known_accounts,
                )
            del self._accounts[victim]
        fresh = _AccountState(key=key)
        self._accounts[key] = fresh
        return fresh

    def _is_evictable_locked(self, state: _AccountState) -> bool:
        """Only an idle account may leave the table; spend history is retained.

        Per-account ceilings are only sound while their spend evidence exists,
        so an account that has spent anything is never silently reset.
        """
        return (
            state.in_flight == 0
            and state.spent_tokens == 0
            and state.spent_cost_usd == Decimal("0")
        )

    def _mint_locked(
        self,
        state: _AccountState,
        key: ProviderEndpointKey,
        tokens: int | None,
        cost_usd: Decimal | None,
    ) -> AttemptBudgetReservation:
        reservation = AttemptBudgetReservation(
            reservation_id=uuid4(),
            key=key,
            reserved_tokens=tokens,
            reserved_cost_usd=cost_usd,
            _ledger=self,
        )
        self._active[reservation.reservation_id] = reservation
        state.in_flight += 1
        self._in_flight += 1
        if tokens is not None:
            state.reserved_tokens += tokens
            self._reserved_tokens += tokens
        if cost_usd is not None:
            state.reserved_cost_usd += cost_usd
            self._reserved_cost += cost_usd
        if tokens is None or cost_usd is None:
            state.unknown_in_flight += 1
            self._unknown_in_flight += 1
        return reservation

    def _retire_locked(
        self,
        state: _AccountState,
        reservation: AttemptBudgetReservation,
    ) -> None:
        del self._active[reservation.reservation_id]
        state.in_flight -= 1
        self._in_flight -= 1
        if reservation.reserved_tokens is not None:
            state.reserved_tokens -= reservation.reserved_tokens
            self._reserved_tokens -= reservation.reserved_tokens
        if reservation.reserved_cost_usd is not None:
            state.reserved_cost_usd -= reservation.reserved_cost_usd
            self._reserved_cost -= reservation.reserved_cost_usd
        if reservation.estimate_is_unknown:
            state.unknown_in_flight -= 1
            self._unknown_in_flight -= 1

    def _require_active_locked(
        self,
        reservation: AttemptBudgetReservation,
    ) -> _AccountState:
        state = self._accounts.get(reservation.key)
        if state is None or self._active.get(reservation.reservation_id) is not reservation:
            raise InvalidAttemptReservationError(
                f"reservation {reservation.reservation_id} is not active on this ledger",
                reservation_id=reservation.reservation_id,
                key=reservation.key,
            )
        return state

    def _commit_locked(
        self,
        state: _AccountState,
        reservation: AttemptBudgetReservation,
        *,
        tokens_spent: int,
        cost_spent: Decimal,
        tokens_observed: bool,
        cost_observed: bool,
        retained_estimate: bool,
        reason: UnknownSettlementReason | None,
    ) -> AttemptSettlement:
        state.spent_tokens += tokens_spent
        state.spent_cost_usd += cost_spent
        self._spent_tokens += tokens_spent
        self._spent_cost += cost_spent
        if tokens_observed:
            state.observed_tokens += tokens_spent
            self._observed_tokens += tokens_spent
        else:
            state.retained_tokens += tokens_spent
            self._retained_tokens += tokens_spent
        if cost_observed:
            state.observed_cost_usd += cost_spent
            self._observed_cost += cost_spent
        else:
            state.retained_cost_usd += cost_spent
            self._retained_cost += cost_spent
        state.settlements += 1
        self._settlements += 1
        if not (tokens_observed and cost_observed):
            state.unknown_settlements += 1
            self._unknown_settlements += 1
        if retained_estimate:
            self._estimate_retained += 1
        return AttemptSettlement(
            reservation_id=reservation.reservation_id,
            key=reservation.key,
            tokens_spent=tokens_spent,
            cost_usd_spent=cost_spent,
            tokens_observed=tokens_observed,
            cost_observed=cost_observed,
            retained_estimate=retained_estimate,
            reason=reason,
        )

    def _account_snapshot(self, state: _AccountState) -> AttemptAccountBudgetSnapshot:
        return AttemptAccountBudgetSnapshot(
            key_id=state.key.key_id,
            provider_id=state.key.provider_id,
            endpoint_policy=state.key.endpoint_policy,
            account_id=state.key.account_id,
            in_flight=state.in_flight,
            unknown_estimates_in_flight=state.unknown_in_flight,
            reserved_tokens=state.reserved_tokens,
            reserved_cost_usd=state.reserved_cost_usd,
            spent_tokens=state.spent_tokens,
            spent_cost_usd=state.spent_cost_usd,
            observed_tokens=state.observed_tokens,
            observed_cost_usd=state.observed_cost_usd,
            retained_tokens=state.retained_tokens,
            retained_cost_usd=state.retained_cost_usd,
            token_limit=self._config.account_token_limit,
            cost_limit_usd=self._config.account_cost_limit_usd,
            remaining_tokens=_remaining_int(
                self._config.account_token_limit,
                state.spent_tokens + state.reserved_tokens,
            ),
            remaining_cost_usd=_remaining_decimal(
                self._config.account_cost_limit_usd,
                state.spent_cost_usd + state.reserved_cost_usd,
            ),
            settlements=state.settlements,
            unknown_settlements=state.unknown_settlements,
            released_pre_dispatch=state.released_pre_dispatch,
        )


def _remaining_int(limit: int | None, consumed: int) -> int | None:
    return None if limit is None else limit - consumed


def _remaining_decimal(limit: Decimal | None, consumed: Decimal) -> Decimal | None:
    return None if limit is None else limit - consumed


def _int_or_zero(value: int | None) -> int:
    return 0 if value is None else value


def _decimal_or_zero(value: Decimal | None) -> Decimal:
    return Decimal("0") if value is None else value


def _require_nonnegative_int(value: object, *, name: str) -> None:
    """Reject booleans, fractional token counts and negative values."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")


def _require_nonnegative_decimal(value: object, *, name: str) -> None:
    """Reject binary floats, NaN and negative money before any accounting."""
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be a Decimal, not {type(value).__name__}")
    if not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite nonnegative Decimal")
    exponent = value.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or abs(exponent) > _MAX_COST_DECIMAL_PLACES
        or value.adjusted() >= _MAX_COST_DECIMAL_PLACES
    ):
        raise ValueError(f"{name} exceeds the supported USD amount or precision")
