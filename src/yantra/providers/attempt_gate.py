"""Bounded attempt admission and a per-endpoint/account circuit breaker.

This module is the provider-facing admission layer described in §5.6 of the
approved specification. It owns, behind one :class:`asyncio.Condition`:

* global and per-key concurrency counters;
* a bounded global and per-key pending (waiting) count;
* one circuit breaker per typed provider/endpoint-policy/account key.

All applicable counters are reserved in a single critical section, so a caller
can never observe a permit that is not backed by both a key slot and a global
slot. Nothing inside the critical section awaits I/O, and a wait is released
through the condition without creating any reservation.

Keys are typed and trusted: ``provider_id`` and ``endpoint_policy`` come from
the provider catalog and ``account_id`` is the *opaque* identifier handed out by
the credential store. Raw credentials, URLs and request payloads never enter a
key, a snapshot or an error message.

Attempts are counted separately from usage or billing. This unit does not
dispatch requests: gateway integration supplies one normalized
:class:`AttemptOutcome` per attempt (or releases the permit without an outcome
when the attempt was cancelled or abandoned) and performs its own usage and cost
accounting.

The circuit breaker is CLOSED -> OPEN after ``transient_failure_threshold``
transient failures inside ``failure_window_seconds``, stays OPEN for at least
``open_cooldown_seconds``, admits exactly one HALF_OPEN probe, and closes on a
successful probe. A failed probe reopens with a bounded exponential cooldown.
Authentication, configuration, throttling and ambiguous-acceptance outcomes are
neutral: they neither open a circuit nor prove recovery, and they never affect
another key.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from yantra.core.errors import YantraError

#: Candidate breaker parameters from §5.6. Every value is overridable, but all
#: configuration is explicit and finite.
DEFAULT_TRANSIENT_FAILURE_THRESHOLD: Final = 5
DEFAULT_FAILURE_WINDOW_SECONDS: Final = 60.0
DEFAULT_OPEN_COOLDOWN_SECONDS: Final = 30.0
DEFAULT_MAX_COOLDOWN_SECONDS: Final = 300.0

#: Bounds for waiting attempts and for the number of remembered keys.
DEFAULT_MAX_PENDING_TOTAL: Final = 256
DEFAULT_MAX_PENDING_PER_KEY: Final = 32
DEFAULT_MAX_KNOWN_KEYS: Final = 1024

CircuitState = Literal["closed", "open", "half_open"]
TransitionReason = Literal[
    "failure_threshold",
    "cooldown_elapsed",
    "probe_success",
    "probe_failure",
    "probe_neutral",
]

_IDENTIFIER_PATTERN: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")


class AttemptAdmissionError(YantraError):
    """Base class for provider attempt admission and circuit errors."""

    code = "attempt_admission_error"


class AttemptQueueSaturatedError(AttemptAdmissionError):
    """The bounded pending set would exceed its global or per-key limit."""

    code = "attempt_queue_saturated"

    def __init__(
        self,
        message: str,
        *,
        scope: Literal["global", "key"],
        limit: int,
        key: ProviderEndpointKey,
    ) -> None:
        self.scope = scope
        self.limit = limit
        self.key = key
        super().__init__(message)


class AttemptCircuitOpenError(AttemptAdmissionError):
    """The circuit for this key is open, or its single probe is already out."""

    code = "attempt_circuit_open"

    def __init__(
        self,
        message: str,
        *,
        key: ProviderEndpointKey,
        state: CircuitState,
        retry_after_seconds: float | None,
    ) -> None:
        self.key = key
        self.state = state
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class AttemptThrottledError(AttemptAdmissionError):
    """The provider instructed this account to pause new attempts."""

    code = "attempt_throttled"

    def __init__(self, key: ProviderEndpointKey, retry_after_seconds: float) -> None:
        self.key = key
        self.retry_after_seconds = retry_after_seconds
        super().__init__("provider account is temporarily throttled")


class AttemptDeadlineExceededError(AttemptAdmissionError):
    """A waiting attempt's absolute monotonic deadline passed before admission."""

    code = "attempt_deadline_exceeded"

    def __init__(
        self,
        message: str,
        *,
        key: ProviderEndpointKey,
        deadline: float | None,
    ) -> None:
        self.key = key
        self.deadline = deadline
        super().__init__(message)


class AttemptKeyLimitError(AttemptAdmissionError):
    """The bounded key table is full and no idle key could be evicted."""

    code = "attempt_key_limit"

    def __init__(self, message: str, *, limit: int) -> None:
        self.limit = limit
        super().__init__(message)


class InvalidAttemptPermitError(AttemptAdmissionError):
    """A permit was settled twice or did not belong to this gate."""

    code = "invalid_attempt_permit"

    def __init__(self, message: str, *, permit_id: UUID) -> None:
        self.permit_id = permit_id
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ProviderEndpointKey:
    """Trusted, opaque admission key for one provider endpoint and account.

    ``account_id`` is an identifier issued by the credential store, never a
    secret. Values are validated as short tokens so a caller cannot smuggle a
    URL, a header or a credential into diagnostics.
    """

    provider_id: str
    endpoint_policy: str
    account_id: str

    def __post_init__(self) -> None:
        for name in ("provider_id", "endpoint_policy", "account_id"):
            value = getattr(self, name)
            if not _IDENTIFIER_PATTERN.fullmatch(value):
                raise ValueError(f"{name} must be a bounded opaque token")

    @property
    def key_id(self) -> str:
        """Stable, non-secret identifier used in snapshots and transitions."""
        return f"{self.provider_id}/{self.endpoint_policy}/{self.account_id}"


class AttemptOutcome(StrEnum):
    """Normalized result of exactly one provider attempt.

    Usage and billing are deliberately absent: an attempt counter is not a
    token, request or cost counter.
    """

    SUCCESS = "success"
    TRANSIENT_FAILURE = "transient_failure"
    AUTH_FAILURE = "auth_failure"
    CONFIG_FAILURE = "config_failure"
    THROTTLED = "throttled"
    AMBIGUOUS_ACCEPTANCE = "ambiguous_acceptance"


@dataclass(frozen=True, slots=True)
class CircuitTransition:
    """Redacted record of one breaker state change."""

    key: ProviderEndpointKey
    from_state: CircuitState
    to_state: CircuitState
    at: float
    reason: TransitionReason

    def diagnostic(self) -> dict[str, str | float]:
        """Return a payload safe for logs: no credential material is present."""
        return {
            "key": self.key.key_id,
            "from": self.from_state,
            "to": self.to_state,
            "at": self.at,
            "reason": self.reason,
        }


class AttemptGateConfig(BaseModel):
    """Explicit, finite admission and breaker configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    global_capacity: int = Field(ge=1, le=4096)
    per_key_capacity: int = Field(ge=1, le=4096)
    max_pending_total: int = Field(default=DEFAULT_MAX_PENDING_TOTAL, ge=0, le=65536)
    max_pending_per_key: int = Field(default=DEFAULT_MAX_PENDING_PER_KEY, ge=0, le=65536)
    max_known_keys: int = Field(default=DEFAULT_MAX_KNOWN_KEYS, ge=1, le=65536)
    transient_failure_threshold: int = Field(
        default=DEFAULT_TRANSIENT_FAILURE_THRESHOLD, ge=1, le=100
    )
    failure_window_seconds: float = Field(default=DEFAULT_FAILURE_WINDOW_SECONDS, gt=0, le=3600)
    open_cooldown_seconds: float = Field(default=DEFAULT_OPEN_COOLDOWN_SECONDS, gt=0, le=3600)
    max_cooldown_seconds: float = Field(default=DEFAULT_MAX_COOLDOWN_SECONDS, gt=0, le=86400)

    @model_validator(mode="after")
    def cooldown_bounds_are_consistent(self) -> Self:
        if self.max_cooldown_seconds < self.open_cooldown_seconds:
            raise ValueError("max_cooldown_seconds must be >= open_cooldown_seconds")
        return self


class AttemptCircuitSnapshot(BaseModel):
    """Read-only, redacted view of one key's admission and breaker state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key_id: str
    provider_id: str
    endpoint_policy: str
    account_id: str
    state: CircuitState
    in_flight: int = Field(ge=0)
    pending: int = Field(ge=0)
    probe_in_flight: bool
    failures_in_window: int = Field(ge=0)
    cooldown_remaining_seconds: float = Field(ge=0)
    throttle_remaining_seconds: float = Field(ge=0)
    attempts_started: int = Field(ge=0)
    outcomes: dict[AttemptOutcome, int]


class AttemptGateSnapshot(BaseModel):
    """Consistent global view of admission counters and per-key breaker state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    generated_at: float
    global_capacity: int = Field(ge=1)
    per_key_capacity: int = Field(ge=1)
    in_flight: int = Field(ge=0)
    pending: int = Field(ge=0)
    tracked_keys: int = Field(ge=0)
    attempts_started_total: int = Field(ge=0)
    attempts_settled_total: int = Field(ge=0)
    attempts_released_without_outcome_total: int = Field(ge=0)
    circuit_rejections_total: int = Field(ge=0)
    throttle_rejections_total: int = Field(ge=0)
    queue_rejections_total: int = Field(ge=0)
    deadline_rejections_total: int = Field(ge=0)
    transitions_total: int = Field(ge=0)
    outcomes: dict[AttemptOutcome, int]
    keys: tuple[AttemptCircuitSnapshot, ...]


@dataclass(slots=True)
class _KeyState:
    """Mutable per-key admission and breaker state; only touched under the lock."""

    key: ProviderEndpointKey
    state: CircuitState = "closed"
    generation: int = 0
    in_flight: int = 0
    pending: int = 0
    probe_in_flight: bool = False
    failures: deque[float] = field(default_factory=lambda: deque[float]())
    open_until: float = 0.0
    throttled_until: float = 0.0
    consecutive_probe_failures: int = 0
    attempts_started: int = 0
    outcomes: dict[AttemptOutcome, int] = field(default_factory=lambda: dict[AttemptOutcome, int]())

    def record_outcome(self, outcome: AttemptOutcome) -> None:
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1


@dataclass(frozen=True, slots=True)
class AttemptPermit:
    """One admitted attempt. Settle it once, or release it without a result."""

    permit_id: UUID
    key: ProviderEndpointKey
    issued_at: float
    is_probe: bool
    circuit_generation: int
    _gate: ProviderAttemptGate = field(repr=False)

    @property
    def settled(self) -> bool:
        return self._gate.is_settled(self)

    async def settle(
        self, outcome: AttemptOutcome, *, retry_after_seconds: float | None = None
    ) -> None:
        """Record the normalized provider result and release all counters.

        Raises :class:`InvalidAttemptPermitError` when the permit was already
        settled or released, because a double settlement would corrupt the
        breaker's evidence.
        """
        await self._gate.settle(self, outcome, retry_after_seconds=retry_after_seconds)

    async def release(self) -> bool:
        """Release without a provider result; return ``True`` only once.

        Used for cancellation, abandonment and deadline teardown. No success or
        failure evidence is invented and no reservation survives the call.
        """
        return await self._gate.release(self)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        await self.release()


class ProviderAttemptGate:
    """Atomic provider attempt admission plus one circuit breaker per key.

    Invariants, all enforced while holding ``self._condition``:

    * ``in_flight`` never exceeds ``global_capacity`` or ``per_key_capacity``;
    * every live permit is counted in exactly one per-key and the global slot;
    * ``pending`` counts waiters only, never reserved attempts;
    * a cancelled, abandoned or expired waiter leaves no reservation behind;
    * at most one HALF_OPEN probe exists per key;
    * the key table and each failure history are bounded.
    """

    def __init__(
        self,
        config: AttemptGateConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        on_transition: Callable[[CircuitTransition], None] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._on_transition = on_transition
        self._condition = asyncio.Condition()
        self._keys: OrderedDict[ProviderEndpointKey, _KeyState] = OrderedDict()
        self._active: dict[UUID, AttemptPermit] = {}
        self._deadlines: dict[UUID, float] = {}
        self._in_flight = 0
        self._pending = 0
        self._attempts_started = 0
        self._attempts_settled = 0
        self._attempts_released_without_outcome = 0
        self._circuit_rejections = 0
        self._throttle_rejections = 0
        self._queue_rejections = 0
        self._deadline_rejections = 0
        self._transitions = 0
        self._outcomes: dict[AttemptOutcome, int] = {}

    @property
    def config(self) -> AttemptGateConfig:
        """The immutable gate configuration."""
        return self._config

    async def acquire(
        self,
        key: ProviderEndpointKey,
        *,
        deadline: float | None = None,
    ) -> AttemptPermit:
        """Reserve one attempt slot or wait in the bounded pending set.

        ``deadline`` is an absolute instant on the injected monotonic clock.
        Raises :class:`AttemptCircuitOpenError`,
        :class:`AttemptQueueSaturatedError`, :class:`AttemptDeadlineExceededError`
        or :class:`AttemptKeyLimitError` instead of blocking indefinitely.
        """
        if deadline is not None and (not math.isfinite(deadline) or deadline < 0):
            raise ValueError("deadline must be a finite nonnegative monotonic instant")

        events: list[CircuitTransition] = []
        try:
            async with self._condition:
                state = self._state_for_key_locked(key)
                while True:
                    now = self._clock()
                    self._refresh_breaker_locked(state, now, events)
                    if state.state == "open":
                        self._circuit_rejections += 1
                        raise AttemptCircuitOpenError(
                            f"circuit for {key.key_id} is open",
                            key=key,
                            state=state.state,
                            retry_after_seconds=max(state.open_until - now, 0.0),
                        )
                    if state.state == "half_open" and state.probe_in_flight:
                        self._circuit_rejections += 1
                        raise AttemptCircuitOpenError(
                            f"circuit for {key.key_id} already has its probe in flight",
                            key=key,
                            state=state.state,
                            retry_after_seconds=None,
                        )
                    if deadline is not None and self._clock() >= deadline:
                        self._deadline_rejections += 1
                        raise AttemptDeadlineExceededError(
                            f"deadline for {key.key_id} passed before admission",
                            key=key,
                            deadline=deadline,
                        )
                    if state.throttled_until > now:
                        self._throttle_rejections += 1
                        raise AttemptThrottledError(key, state.throttled_until - now)
                    if self._has_capacity_locked(state):
                        permit = self._issue_locked(state, key, now)
                        return permit
                    if self._pending >= self._config.max_pending_total:
                        self._queue_rejections += 1
                        raise AttemptQueueSaturatedError(
                            "attempt admission is at its global pending limit",
                            scope="global",
                            limit=self._config.max_pending_total,
                            key=key,
                        )
                    if state.pending >= self._config.max_pending_per_key:
                        self._queue_rejections += 1
                        raise AttemptQueueSaturatedError(
                            f"attempt admission for {key.key_id} is at its pending limit",
                            scope="key",
                            limit=self._config.max_pending_per_key,
                            key=key,
                        )
                    self._pending += 1
                    state.pending += 1
                    waiter_id = uuid4()
                    if deadline is not None:
                        self._deadlines[waiter_id] = deadline
                    try:
                        await self._wait_for_slot_locked(key, deadline)
                    finally:
                        self._deadlines.pop(waiter_id, None)
                        self._pending -= 1
                        state.pending -= 1
        finally:
            self._emit(events)

    async def settle(
        self,
        permit: AttemptPermit,
        outcome: AttemptOutcome,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        """Record one normalized result and the account's server-directed pause."""
        if retry_after_seconds is not None and (
            outcome is not AttemptOutcome.THROTTLED
            or not math.isfinite(retry_after_seconds)
            or retry_after_seconds < 0
        ):
            raise ValueError("retry-after must be finite and nonnegative on a throttled attempt")
        events: list[CircuitTransition] = []
        try:
            async with self._condition:
                state = self._require_active_locked(permit)
                self._retire_locked(state, permit)
                self._attempts_settled += 1
                self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1
                state.record_outcome(outcome)
                now = self._clock()
                if retry_after_seconds is not None:
                    state.throttled_until = max(state.throttled_until, now + retry_after_seconds)
                self._apply_outcome_locked(state, permit, outcome, now, events)
                self._condition.notify_all()
        finally:
            self._emit(events)

    async def release(self, permit: AttemptPermit) -> bool:
        """Release a permit without a provider result; idempotent by design."""
        events: list[CircuitTransition] = []
        try:
            async with self._condition:
                state = self._keys.get(permit.key)
                if state is None or self._active.get(permit.permit_id) is not permit:
                    return False
                self._retire_locked(state, permit)
                self._attempts_released_without_outcome += 1
                self._condition.notify_all()
                return True
        finally:
            self._emit(events)

    @asynccontextmanager
    async def attempt(
        self,
        key: ProviderEndpointKey,
        *,
        deadline: float | None = None,
    ) -> AsyncGenerator[AttemptPermit]:
        """Admit one attempt and release it without a result on any exit."""
        permit = await self.acquire(key, deadline=deadline)
        try:
            yield permit
        finally:
            await permit.release()

    async def expire_deadlines(self, *, now: float | None = None) -> tuple[UUID, ...]:
        """Wake waiters whose absolute deadline passed; no reservation is created.

        The host adapter drives this from its bounded timer, like the runtime
        admission scheduler. Each woken waiter re-checks its deadline before it
        can be granted a slot, so an expired wait always fails cleanly.
        """
        async with self._condition:
            instant = self._clock() if now is None else now
            expired = tuple(
                waiter_id for waiter_id, deadline in self._deadlines.items() if deadline <= instant
            )
            if expired:
                self._condition.notify_all()
            return expired

    async def snapshot(self) -> AttemptGateSnapshot:
        """Return a consistent, credential-free view of admission state."""
        async with self._condition:
            now = self._clock()
            keys: list[AttemptCircuitSnapshot] = []
            for state in self._keys.values():
                self._prune_failures_locked(state, now)
                keys.append(
                    AttemptCircuitSnapshot(
                        key_id=state.key.key_id,
                        provider_id=state.key.provider_id,
                        endpoint_policy=state.key.endpoint_policy,
                        account_id=state.key.account_id,
                        state=state.state,
                        in_flight=state.in_flight,
                        pending=state.pending,
                        probe_in_flight=state.probe_in_flight,
                        failures_in_window=len(state.failures),
                        cooldown_remaining_seconds=(
                            max(state.open_until - now, 0.0) if state.state == "open" else 0.0
                        ),
                        throttle_remaining_seconds=max(state.throttled_until - now, 0.0),
                        attempts_started=state.attempts_started,
                        outcomes=dict(state.outcomes),
                    )
                )
            return AttemptGateSnapshot(
                generated_at=now,
                global_capacity=self._config.global_capacity,
                per_key_capacity=self._config.per_key_capacity,
                in_flight=self._in_flight,
                pending=self._pending,
                tracked_keys=len(self._keys),
                attempts_started_total=self._attempts_started,
                attempts_settled_total=self._attempts_settled,
                attempts_released_without_outcome_total=(self._attempts_released_without_outcome),
                circuit_rejections_total=self._circuit_rejections,
                throttle_rejections_total=self._throttle_rejections,
                queue_rejections_total=self._queue_rejections,
                deadline_rejections_total=self._deadline_rejections,
                transitions_total=self._transitions,
                outcomes=dict(self._outcomes),
                keys=tuple(keys),
            )

    # -- internals (condition held by the caller) ---------------------------

    def _has_capacity_locked(self, state: _KeyState) -> bool:
        return (
            self._in_flight < self._config.global_capacity
            and state.in_flight < self._config.per_key_capacity
        )

    def _issue_locked(
        self, state: _KeyState, key: ProviderEndpointKey, now: float
    ) -> AttemptPermit:
        """Reserve every applicable counter in one step, then mint the permit."""
        is_probe = state.state == "half_open"
        if is_probe:
            state.probe_in_flight = True
        state.in_flight += 1
        self._in_flight += 1
        state.attempts_started += 1
        self._attempts_started += 1
        permit = AttemptPermit(
            permit_id=uuid4(),
            key=key,
            issued_at=now,
            is_probe=is_probe,
            circuit_generation=state.generation,
            _gate=self,
        )
        self._active[permit.permit_id] = permit
        return permit

    def _retire_locked(self, state: _KeyState, permit: AttemptPermit) -> None:
        del self._active[permit.permit_id]
        self._in_flight -= 1
        state.in_flight -= 1
        if permit.is_probe:
            state.probe_in_flight = False

    def _require_active_locked(self, permit: AttemptPermit) -> _KeyState:
        state = self._keys.get(permit.key)
        if state is None or self._active.get(permit.permit_id) is not permit:
            raise InvalidAttemptPermitError(
                f"permit {permit.permit_id} is not active on this gate",
                permit_id=permit.permit_id,
            )
        return state

    def is_settled(self, permit: AttemptPermit) -> bool:
        """Return an advisory read of one permit's lifecycle."""
        return self._active.get(permit.permit_id) is not permit

    def _state_for_key_locked(self, key: ProviderEndpointKey) -> _KeyState:
        state = self._keys.get(key)
        if state is not None:
            self._keys.move_to_end(key)
            return state
        while len(self._keys) >= self._config.max_known_keys:
            victim = next((candidate for candidate in self._keys if self._is_idle(candidate)), None)
            if victim is None:
                raise AttemptKeyLimitError(
                    "attempt gate key table is full and every key is busy",
                    limit=self._config.max_known_keys,
                )
            del self._keys[victim]
        fresh = _KeyState(key=key)
        self._keys[key] = fresh
        return fresh

    def _is_idle(self, key: ProviderEndpointKey) -> bool:
        state = self._keys[key]
        now = self._clock()
        self._prune_failures_locked(state, now)
        return (
            state.state == "closed"
            and state.throttled_until <= now
            and state.in_flight == 0
            and state.pending == 0
            and not state.failures
        )

    def _refresh_breaker_locked(
        self, state: _KeyState, now: float, events: list[CircuitTransition]
    ) -> None:
        if state.state == "open" and now >= state.open_until:
            self._transition_locked(state, "half_open", now, "cooldown_elapsed", events)

    def _transition_locked(
        self,
        state: _KeyState,
        to_state: CircuitState,
        now: float,
        reason: TransitionReason,
        events: list[CircuitTransition],
    ) -> None:
        events.append(
            CircuitTransition(
                key=state.key,
                from_state=state.state,
                to_state=to_state,
                at=now,
                reason=reason,
            )
        )
        self._transitions += 1
        state.state = to_state
        state.generation += 1
        if to_state == "closed":
            state.open_until = 0.0
            state.probe_in_flight = False
            state.failures.clear()
            state.consecutive_probe_failures = 0

    def _apply_outcome_locked(
        self,
        state: _KeyState,
        permit: AttemptPermit,
        outcome: AttemptOutcome,
        now: float,
        events: list[CircuitTransition],
    ) -> None:
        if permit.circuit_generation != state.generation:
            return
        if outcome is AttemptOutcome.SUCCESS:
            if state.state == "half_open" and permit.is_probe:
                self._transition_locked(state, "closed", now, "probe_success", events)
            return
        if outcome is AttemptOutcome.TRANSIENT_FAILURE:
            if state.state == "half_open" and permit.is_probe:
                state.consecutive_probe_failures += 1
                exponent = state.consecutive_probe_failures - 1
                cooldown = min(
                    self._config.open_cooldown_seconds * (2**exponent),
                    self._config.max_cooldown_seconds,
                )
                self._transition_locked(state, "open", now, "probe_failure", events)
                state.open_until = now + cooldown
                return
            state.failures.append(now)
            self._prune_failures_locked(state, now)
            if len(state.failures) >= self._config.transient_failure_threshold:
                self._transition_locked(state, "open", now, "failure_threshold", events)
                state.open_until = now + self._config.open_cooldown_seconds
            return
        # Auth, configuration, throttling and ambiguous acceptance are neutral:
        # they are not evidence about endpoint availability and must not open a
        # circuit for this or any other account.
        if state.state == "half_open" and permit.is_probe:
            self._transition_locked(state, "open", now, "probe_neutral", events)
            state.open_until = now + self._config.open_cooldown_seconds

    def _prune_failures_locked(self, state: _KeyState, now: float) -> None:
        window_start = now - self._config.failure_window_seconds
        while state.failures and state.failures[0] <= window_start:
            state.failures.popleft()

    async def _wait_for_slot_locked(self, key: ProviderEndpointKey, deadline: float | None) -> None:
        if deadline is None:
            await self._condition.wait()
            return
        remaining = deadline - self._clock()
        if remaining <= 0:
            self._deadline_rejections += 1
            raise AttemptDeadlineExceededError(
                f"deadline for {key.key_id} passed while waiting",
                key=key,
                deadline=deadline,
            )
        try:
            await asyncio.wait_for(self._condition.wait(), timeout=remaining)
        except TimeoutError as exc:
            self._deadline_rejections += 1
            raise AttemptDeadlineExceededError(
                f"deadline for {key.key_id} passed while waiting",
                key=key,
                deadline=deadline,
            ) from exc

    def _emit(self, events: list[CircuitTransition]) -> None:
        listener = self._on_transition
        if listener is None:
            return
        for event in events:
            try:
                listener(event)
            except Exception:  # noqa: BLE001 - a failing log sink must not leak a permit
                # Transitions are committed before emission; a broken observer
                # cannot roll them back, so it is isolated instead of unwinding
                # the caller after its counters were already reserved.
                pass
