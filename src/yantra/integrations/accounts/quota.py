"""Connector quota coordination for official provider integrations.

This module enforces locally known per-account and per-project daily weighted
units, bounded concurrency and a per-account/project circuit breaker for
provider quota pressure. It deliberately does not claim to know project-wide
consumption across independent installations (approved spec section 17.8).
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator

from yantra.core.errors import YantraError

SECONDS_PER_DAY = 86_400.0
MAX_TRACKED_ACCOUNTS = 4096
_MAX_IDENTIFIER_LENGTH = 256
DEFAULT_OPERATION_WEIGHTS: Mapping[str, int] = {"list_drafts": 10, "search_threads": 10}


class QuotaError(YantraError):
    """Base class for connector quota coordination failures."""

    code = "connector_quota_error"


class QuotaExhaustedError(QuotaError):
    """Quota or a provider-requested block prevents this acquisition now.

    ``reset_at`` is the UTC epoch second at which the block or daily window is
    expected to end, suitable for display. ``cost_uncertain`` is always true
    for local estimates because provider-side accounting is not observable and
    debited units are never refunded.
    """

    code = "connector_quota_exhausted"

    def __init__(
        self,
        reset_at: float,
        *,
        cost_uncertain: bool = True,
        reason: str = "quota_exhausted",
    ) -> None:
        deadline = float(reset_at)
        if not math.isfinite(deadline):
            raise ValueError("reset_at must be finite")
        self.reset_at = deadline
        self.cost_uncertain = bool(cost_uncertain)
        self.reason = reason
        super().__init__("Connector quota is unavailable until the displayed reset time.")


class QuotaTrackingLimitError(QuotaError):
    """The bounded account table is full of in-flight accounts."""

    code = "connector_quota_tracking_limit"


def _validate_identifier(value: str, label: str) -> str:
    if not value.strip() or len(value) > _MAX_IDENTIFIER_LENGTH:
        raise ValueError(f"{label} must be non-empty and bounded")
    if any(character.isspace() and character != " " for character in value):
        raise ValueError(f"{label} contains control whitespace")
    return value


class QuotaConfig(BaseModel):
    """Bounded local quota settings for official connector execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    project_daily_units: int = Field(default=5000, ge=1, le=10_000_000)
    per_account_daily_units: int = Field(default=2000, ge=1, le=10_000_000)
    max_concurrent_per_account: int = Field(default=2, ge=1, le=64)
    max_concurrent_project: int = Field(default=4, ge=1, le=256)
    operation_weights: Mapping[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_OPERATION_WEIGHTS)
    )
    max_tracked_accounts: int = Field(default=MAX_TRACKED_ACCOUNTS, ge=1, le=MAX_TRACKED_ACCOUNTS)

    @field_validator("operation_weights")
    @classmethod
    def _validate_operation_weights(cls, value: Mapping[str, int]) -> Mapping[str, int]:
        cleaned: dict[str, int] = {}
        for name, weight in value.items():
            if not name.strip() or len(name) > 128:
                raise ValueError("operation weight names must be bounded non-empty strings")
            if weight < 1:
                raise ValueError("operation weights must be positive integers")
            cleaned[name] = weight
        return cleaned

    def cost_for(self, operation: str) -> int:
        """Return documented weighted units for an operation, defaulting to one."""

        return self.operation_weights.get(operation, self.operation_weights.get("default", 1))


@dataclass(slots=True)
class _AccountState:
    used_units: int
    day: int
    blocked_until: float
    in_flight: int
    semaphore: asyncio.Semaphore


class QuotaPermit:
    """Held connector request slot; releases concurrency but never refunds units."""

    __slots__ = ("_account_key", "_cost", "_operation", "_quota", "_released", "_reset_at")

    def __init__(
        self,
        *,
        quota: ConnectorQuota,
        account_key: str,
        operation: str,
        cost: int,
        reset_at: float,
    ) -> None:
        self._quota = quota
        self._account_key = account_key
        self._operation = operation
        self._cost = cost
        self._reset_at = reset_at
        self._released = False

    @property
    def account_key(self) -> str:
        return self._account_key

    @property
    def operation(self) -> str:
        return self._operation

    @property
    def cost(self) -> int:
        return self._cost

    @property
    def reset_at(self) -> float:
        return self._reset_at

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        self.release()

    def release(self) -> bool:
        """Release concurrency slots once; debited units are not refunded."""

        if self._released:
            return False
        self._released = True
        self._quota.release_permit(self._account_key)
        return True

    def record_retry_after(self, seconds: float) -> None:
        """Honor a provider Retry-After value for this account."""

        delay = _validate_seconds(seconds)
        self._quota.record_account_retry_after(self._account_key, delay)

    def record_quota_exhausted(self, *, project_wide: bool = False) -> None:
        """Circuit-break this account, or the whole project, until day reset."""

        self._quota.record_quota_exhausted(self._account_key, project_wide=project_wide)


def _validate_seconds(value: float) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("seconds must be a finite non-negative number")
    return seconds


class ConnectorQuota:
    """Local quota coordinator with injectable wall clock (UTC epoch seconds)."""

    def __init__(
        self,
        config: QuotaConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config if config is not None else QuotaConfig()
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        now = self._now()
        self._accounts: OrderedDict[str, _AccountState] = OrderedDict()
        self._project_used_units = 0
        self._project_day = self._day_of(now)
        self._project_blocked_until = 0.0
        self._project_semaphore = asyncio.Semaphore(self._config.max_concurrent_project)

    @property
    def config(self) -> QuotaConfig:
        return self._config

    def reset_at(self) -> float:
        """Display the next UTC midnight epoch second for the current day."""

        return self._next_reset(self._now())

    async def acquire(self, account_key: str, operation: str) -> QuotaPermit:
        """Reserve weighted units and concurrency slots or fail immediately on block."""

        key = _validate_identifier(account_key, "account_key")
        op = _validate_identifier(operation, "operation")
        now = self._now()
        day = self._day_of(now)
        reset = self._next_reset(now)
        self._sync_project(day, now)
        if self._project_blocked_until > now:
            raise QuotaExhaustedError(self._project_blocked_until, cost_uncertain=True)
        self._project_blocked_until = 0.0

        state = self._state_for(key, day, now)
        if state.blocked_until > now:
            raise QuotaExhaustedError(state.blocked_until, cost_uncertain=True)
        state.blocked_until = 0.0

        cost = self._config.cost_for(op)
        if state.used_units + cost > self._config.per_account_daily_units:
            raise QuotaExhaustedError(reset, cost_uncertain=True)
        if self._project_used_units + cost > self._config.project_daily_units:
            raise QuotaExhaustedError(reset, cost_uncertain=True)

        # Debit at acquire and never refund: conservative against rejected or
        # uncertain provider calls and cancellation while waiting for slots.
        state.used_units += cost
        self._project_used_units += cost
        state.in_flight += 1
        try:
            await self._project_semaphore.acquire()
            try:
                await state.semaphore.acquire()
            except BaseException:
                self._project_semaphore.release()
                raise
        except BaseException:
            state.in_flight -= 1
            raise

        self._accounts.move_to_end(key)
        return QuotaPermit(
            quota=self,
            account_key=key,
            operation=op,
            cost=cost,
            reset_at=reset,
        )

    def _now(self) -> float:
        value = float(self._clock())
        if not math.isfinite(value):
            raise QuotaError("Connector quota clock returned a non-finite time.")
        return value

    @staticmethod
    def _day_of(now: float) -> int:
        return math.floor(now / SECONDS_PER_DAY)

    @staticmethod
    def _next_reset(now: float) -> float:
        return (math.floor(now / SECONDS_PER_DAY) + 1) * SECONDS_PER_DAY

    def _sync_project(self, day: int, now: float) -> None:
        if self._project_day != day:
            self._project_day = day
            self._project_used_units = 0
        if self._project_blocked_until <= now:
            self._project_blocked_until = 0.0

    def _state_for(self, key: str, day: int, now: float) -> _AccountState:
        state = self._accounts.get(key)
        if state is not None:
            if state.day != day:
                state.day = day
                state.used_units = 0
            if state.blocked_until <= now:
                state.blocked_until = 0.0
            self._accounts.move_to_end(key)
            return state

        if len(self._accounts) >= self._config.max_tracked_accounts:
            idle_key = next(
                (
                    candidate
                    for candidate, candidate_state in self._accounts.items()
                    if candidate_state.in_flight == 0
                ),
                None,
            )
            if idle_key is None:
                raise QuotaTrackingLimitError(
                    "Connector quota account tracking is full of active accounts."
                )
            self._accounts.pop(idle_key)

        created = _AccountState(
            used_units=0,
            day=day,
            blocked_until=0.0,
            in_flight=0,
            semaphore=asyncio.Semaphore(self._config.max_concurrent_per_account),
        )
        self._accounts[key] = created
        return created

    def release_permit(self, account_key: str) -> None:
        """Release concurrency slots held by a permit (units stay debited)."""

        self._project_semaphore.release()
        state = self._accounts.get(account_key)
        if state is None:
            return
        state.semaphore.release()
        if state.in_flight > 0:
            state.in_flight -= 1
        self._accounts.move_to_end(account_key)

    def record_account_retry_after(self, account_key: str, delay_seconds: float) -> None:
        """Block one account until now plus a provider Retry-After delay."""

        now = self._now()
        day = self._day_of(now)
        self._sync_project(day, now)
        state = self._accounts.get(account_key)
        if state is None:
            return
        if state.day != day:
            state.day = day
            state.used_units = 0
        state.blocked_until = max(state.blocked_until, now + delay_seconds)

    def record_quota_exhausted(self, account_key: str, *, project_wide: bool) -> None:
        """Block one account or the shared project until the next UTC reset."""

        now = self._now()
        deadline = self._next_reset(now)
        day = self._day_of(now)
        self._sync_project(day, now)
        if project_wide:
            self._project_blocked_until = max(self._project_blocked_until, deadline)
            return
        state = self._accounts.get(account_key)
        if state is None:
            return
        if state.day != day:
            state.day = day
            state.used_units = 0
        state.blocked_until = max(state.blocked_until, deadline)
