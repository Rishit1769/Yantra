"""Focused tests for bounded provider attempt admission and circuit breaking.

Every test drives the gate through an injected monotonic clock, so breaker
windows, cooldowns and deadlines are deterministic and no test sleeps.
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from yantra.providers.attempt_gate import (
    AttemptCircuitOpenError,
    AttemptDeadlineExceededError,
    AttemptGateConfig,
    AttemptGateSnapshot,
    AttemptKeyLimitError,
    AttemptOutcome,
    AttemptQueueSaturatedError,
    AttemptThrottledError,
    CircuitTransition,
    InvalidAttemptPermitError,
    ProviderAttemptGate,
    ProviderEndpointKey,
)

KEY_A = ProviderEndpointKey("openai", "api-v1", "acct-alpha")
KEY_B = ProviderEndpointKey("openai", "api-v1", "acct-beta")
KEY_C = ProviderEndpointKey("anthropic", "official-api", "acct-gamma")


class FakeClock:
    """Injectable monotonic clock shared by the gate and the test."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _gate(clock: FakeClock, **overrides: object) -> ProviderAttemptGate:
    settings: dict[str, object] = {
        "global_capacity": 4,
        "per_key_capacity": 2,
        "max_pending_total": 8,
        "max_pending_per_key": 4,
    }
    settings.update(overrides)
    return ProviderAttemptGate(AttemptGateConfig(**settings), clock=clock)  # type: ignore[arg-type]


async def _wait_for_pending(gate: ProviderAttemptGate, expected: int) -> None:
    """Yield until the gate reports the expected number of queued attempts."""
    for _ in range(200):
        if (await gate.snapshot()).pending == expected:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"gate never reached {expected} pending attempts")


async def _open_circuit(gate: ProviderAttemptGate, key: ProviderEndpointKey) -> None:
    """Drive one key to OPEN through the configured transient threshold."""
    threshold = gate.config.transient_failure_threshold
    for _ in range(threshold):
        permit = await gate.acquire(key)
        await permit.settle(AttemptOutcome.TRANSIENT_FAILURE)


# -- capacity and queue bounds ------------------------------------------------


async def test_per_key_capacity_isolates_accounts() -> None:
    clock = FakeClock()
    gate = _gate(clock, per_key_capacity=1)
    first_a = await gate.acquire(KEY_A)

    waiting = asyncio.create_task(gate.acquire(KEY_A))
    await _wait_for_pending(gate, 1)
    assert not waiting.done()

    permit_b = await gate.acquire(KEY_B)
    snapshot = await gate.snapshot()
    assert snapshot.in_flight == 2
    assert snapshot.pending == 1
    assert {entry.key_id: entry.state for entry in snapshot.keys} == {
        KEY_A.key_id: "closed",
        KEY_B.key_id: "closed",
    }

    await first_a.release()
    second_a = await asyncio.wait_for(waiting, timeout=1.0)
    assert (await gate.snapshot()).in_flight == 2

    await second_a.release()
    await permit_b.release()
    assert (await gate.snapshot()).in_flight == 0


async def test_global_capacity_bounds_every_key() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=2, per_key_capacity=2)
    held_a = await gate.acquire(KEY_A)
    held_b = await gate.acquire(KEY_B)

    third = asyncio.create_task(gate.acquire(KEY_C))
    await _wait_for_pending(gate, 1)
    assert not third.done()

    await held_a.release()
    permit_c = await asyncio.wait_for(third, timeout=1.0)
    snapshot = await gate.snapshot()
    assert snapshot.in_flight == 2
    assert snapshot.pending == 0

    await held_b.release()
    await permit_c.release()


async def test_global_pending_limit_rejects_without_queueing() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=1, per_key_capacity=1, max_pending_total=1)
    held = await gate.acquire(KEY_A)
    waiting = asyncio.create_task(gate.acquire(KEY_A))
    await _wait_for_pending(gate, 1)

    with pytest.raises(AttemptQueueSaturatedError) as rejected:
        await gate.acquire(KEY_B)
    assert rejected.value.scope == "global"
    assert rejected.value.limit == 1
    assert (await gate.snapshot()).pending == 1

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await held.release()


async def test_per_key_pending_limit_rejects_without_queueing() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=2, per_key_capacity=1, max_pending_per_key=1)
    held = await gate.acquire(KEY_A)
    waiting = asyncio.create_task(gate.acquire(KEY_A))
    await _wait_for_pending(gate, 1)

    with pytest.raises(AttemptQueueSaturatedError) as rejected:
        await gate.acquire(KEY_A)
    assert rejected.value.scope == "key"
    assert rejected.value.limit == 1

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await held.release()


async def test_cancelled_waiter_leaves_no_reservation() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=1, per_key_capacity=1)
    held = await gate.acquire(KEY_A)
    waiting = asyncio.create_task(gate.acquire(KEY_A, deadline=clock.now + 30))
    await _wait_for_pending(gate, 1)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    snapshot = await gate.snapshot()
    assert snapshot.pending == 0
    assert snapshot.in_flight == 1
    assert snapshot.attempts_started_total == 1
    assert snapshot.keys[0].pending == 0

    await held.release()
    replacement = await gate.acquire(KEY_A)
    await replacement.release()
    assert (await gate.snapshot()).attempts_started_total == 2


# -- deadlines ----------------------------------------------------------------


async def test_expired_wait_leaves_no_reservation() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=1, per_key_capacity=1)
    held = await gate.acquire(KEY_A)

    waiting = asyncio.create_task(gate.acquire(KEY_A, deadline=clock.now + 5))
    await _wait_for_pending(gate, 1)

    clock.advance(6)
    expired = await gate.expire_deadlines()
    assert len(expired) == 1
    with pytest.raises(AttemptDeadlineExceededError):
        await asyncio.wait_for(waiting, timeout=1.0)

    snapshot = await gate.snapshot()
    assert snapshot.pending == 0
    assert snapshot.in_flight == 1
    assert snapshot.attempts_started_total == 1
    assert snapshot.deadline_rejections_total == 1

    await held.release()
    recovered = await gate.acquire(KEY_A)
    await recovered.settle(AttemptOutcome.SUCCESS)
    assert (await gate.snapshot()).in_flight == 0


async def test_deadline_already_passed_is_rejected_before_queueing() -> None:
    clock = FakeClock()
    gate = _gate(clock, global_capacity=1, per_key_capacity=1)
    with pytest.raises(AttemptDeadlineExceededError):
        await gate.acquire(KEY_A, deadline=clock.now - 1)
    assert (await gate.snapshot()).pending == 0


# -- circuit breaker ----------------------------------------------------------


async def test_transient_threshold_opens_after_five_failures() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=5)
    for _ in range(4):
        permit = await gate.acquire(KEY_A)
        await permit.settle(AttemptOutcome.TRANSIENT_FAILURE)
        clock.advance(5)
    state = (await gate.snapshot()).keys[0]
    assert state.state == "closed"
    assert state.failures_in_window == 4

    fifth = await gate.acquire(KEY_A)
    await fifth.settle(AttemptOutcome.TRANSIENT_FAILURE)
    state = (await gate.snapshot()).keys[0]
    assert state.state == "open"
    assert state.cooldown_remaining_seconds == pytest.approx(30.0)

    with pytest.raises(AttemptCircuitOpenError) as rejected:
        await gate.acquire(KEY_A)
    assert rejected.value.retry_after_seconds == pytest.approx(30.0)
    assert rejected.value.state == "open"


async def test_failures_outside_window_do_not_open() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=2, failure_window_seconds=60)
    first = await gate.acquire(KEY_A)
    await first.settle(AttemptOutcome.TRANSIENT_FAILURE)

    clock.advance(61)
    second = await gate.acquire(KEY_A)
    await second.settle(AttemptOutcome.TRANSIENT_FAILURE)

    snapshot = await gate.snapshot()
    assert snapshot.keys[0].state == "closed"
    assert snapshot.keys[0].failures_in_window == 1


async def test_stale_attempt_failure_does_not_replace_the_half_open_probe() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=1, per_key_capacity=3)
    opening = await gate.acquire(KEY_A)
    stale = await gate.acquire(KEY_A)
    await opening.settle(AttemptOutcome.TRANSIENT_FAILURE)
    clock.advance(30)
    probe = await gate.acquire(KEY_A)
    await stale.settle(AttemptOutcome.TRANSIENT_FAILURE)
    with pytest.raises(AttemptCircuitOpenError) as rejected:
        await gate.acquire(KEY_A)
    assert rejected.value.state == "half_open"
    await probe.settle(AttemptOutcome.SUCCESS)
    assert (await gate.snapshot()).keys[0].state == "closed"


async def test_key_pressure_does_not_discard_an_open_circuit() -> None:
    clock = FakeClock()
    gate = _gate(clock, max_known_keys=1, transient_failure_threshold=1)
    await _open_circuit(gate, KEY_A)
    with pytest.raises(AttemptKeyLimitError):
        await gate.acquire(KEY_B)
    with pytest.raises(AttemptCircuitOpenError):
        await gate.acquire(KEY_A)


async def test_cooldown_elapsed_admits_one_half_open_probe() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=1, open_cooldown_seconds=30)
    await _open_circuit(gate, KEY_A)

    clock.advance(29.9)
    with pytest.raises(AttemptCircuitOpenError) as rejected:
        await gate.acquire(KEY_A)
    assert rejected.value.retry_after_seconds == pytest.approx(0.1)

    clock.advance(0.1)
    probe = await gate.acquire(KEY_A)
    assert probe.is_probe

    with pytest.raises(AttemptCircuitOpenError) as second:
        await gate.acquire(KEY_A)
    assert second.value.state == "half_open"
    assert second.value.retry_after_seconds is None
    snapshot = await gate.snapshot()
    assert snapshot.keys[0].probe_in_flight is True
    assert snapshot.in_flight == 1

    await probe.settle(AttemptOutcome.SUCCESS)
    snapshot = await gate.snapshot()
    assert snapshot.keys[0].state == "closed"
    assert snapshot.keys[0].probe_in_flight is False

    reopened = await gate.acquire(KEY_A)
    await reopened.settle(AttemptOutcome.SUCCESS)


async def test_probe_failure_reopens_with_bounded_cooldown() -> None:
    clock = FakeClock()
    gate = _gate(
        clock,
        transient_failure_threshold=1,
        open_cooldown_seconds=30,
        max_cooldown_seconds=60,
    )
    await _open_circuit(gate, KEY_A)

    clock.advance(30)
    first_probe = await gate.acquire(KEY_A)
    await first_probe.settle(AttemptOutcome.TRANSIENT_FAILURE)
    state = (await gate.snapshot()).keys[0]
    assert state.state == "open"
    assert state.cooldown_remaining_seconds == pytest.approx(30.0)

    clock.advance(30)
    second_probe = await gate.acquire(KEY_A)
    await second_probe.settle(AttemptOutcome.TRANSIENT_FAILURE)
    assert (await gate.snapshot()).keys[0].cooldown_remaining_seconds == pytest.approx(60.0)

    clock.advance(60)
    third_probe = await gate.acquire(KEY_A)
    await third_probe.settle(AttemptOutcome.TRANSIENT_FAILURE)
    assert (await gate.snapshot()).keys[0].cooldown_remaining_seconds == pytest.approx(60.0)


async def test_auth_and_config_failures_never_trip_a_circuit() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=1)
    for outcome in (
        AttemptOutcome.AUTH_FAILURE,
        AttemptOutcome.CONFIG_FAILURE,
        AttemptOutcome.THROTTLED,
        AttemptOutcome.AMBIGUOUS_ACCEPTANCE,
    ):
        for _ in range(3):
            permit = await gate.acquire(KEY_A)
            await permit.settle(outcome)
            clock.advance(1)

    snapshot = await gate.snapshot()
    state = next(entry for entry in snapshot.keys if entry.key_id == KEY_A.key_id)
    assert state.state == "closed"
    assert state.failures_in_window == 0

    unaffected = await gate.acquire(KEY_B)
    await unaffected.settle(AttemptOutcome.SUCCESS)


async def test_probe_auth_failure_returns_to_open_without_escalation() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=1, open_cooldown_seconds=30)
    await _open_circuit(gate, KEY_A)

    clock.advance(30)
    probe = await gate.acquire(KEY_A)
    await probe.settle(AttemptOutcome.AUTH_FAILURE)

    state = (await gate.snapshot()).keys[0]
    assert state.state == "open"
    assert state.probe_in_flight is False
    assert state.cooldown_remaining_seconds == pytest.approx(30.0)


async def test_probe_abandonment_frees_the_probe_without_evidence() -> None:
    clock = FakeClock()
    gate = _gate(clock, transient_failure_threshold=1, open_cooldown_seconds=30)
    await _open_circuit(gate, KEY_A)

    clock.advance(30)
    probe = await gate.acquire(KEY_A)
    assert probe.is_probe
    assert await probe.release() is True

    snapshot = await gate.snapshot()
    assert snapshot.keys[0].state == "half_open"
    assert snapshot.keys[0].probe_in_flight is False
    assert snapshot.attempts_settled_total == 1

    later = await gate.acquire(KEY_A)
    assert later.is_probe
    await later.settle(AttemptOutcome.SUCCESS)
    assert (await gate.snapshot()).keys[0].state == "closed"


async def test_transitions_are_redacted_and_reported() -> None:
    clock = FakeClock()
    seen: list[CircuitTransition] = []
    gate = ProviderAttemptGate(
        AttemptGateConfig(global_capacity=2, per_key_capacity=1, transient_failure_threshold=1),
        clock=clock,
        on_transition=seen.append,
    )
    await _open_circuit(gate, KEY_A)
    clock.advance(30)
    probe = await gate.acquire(KEY_A)
    await probe.settle(AttemptOutcome.SUCCESS)

    assert [event.reason for event in seen] == [
        "failure_threshold",
        "cooldown_elapsed",
        "probe_success",
    ]
    payload = seen[0].diagnostic()
    assert payload["key"] == KEY_A.key_id
    assert set(payload) == {"key", "from", "to", "at", "reason"}
    assert (await gate.snapshot()).transitions_total == 3


async def test_failing_transition_listener_does_not_leak_a_permit() -> None:
    clock = FakeClock()

    def boom(event: CircuitTransition) -> None:
        raise RuntimeError(f"log sink down for {event.key.key_id}")

    gate = ProviderAttemptGate(
        AttemptGateConfig(global_capacity=1, per_key_capacity=1, transient_failure_threshold=1),
        clock=clock,
        on_transition=boom,
    )
    await _open_circuit(gate, KEY_A)
    clock.advance(30)
    probe = await gate.acquire(KEY_A)
    await probe.settle(AttemptOutcome.SUCCESS)

    snapshot = await gate.snapshot()
    assert snapshot.in_flight == 0
    assert snapshot.keys[0].state == "closed"


# -- permit lifecycle and accounting ------------------------------------------


async def test_release_without_outcome_invents_no_result() -> None:
    clock = FakeClock()
    gate = _gate(clock)
    permit = await gate.acquire(KEY_A)
    assert await permit.release() is True
    assert await permit.release() is False

    snapshot = await gate.snapshot()
    assert snapshot.attempts_started_total == 1
    assert snapshot.attempts_settled_total == 0
    assert snapshot.attempts_released_without_outcome_total == 1
    assert snapshot.outcomes == {}
    assert snapshot.in_flight == 0
    state = snapshot.keys[0]
    assert state.state == "closed"
    assert state.failures_in_window == 0
    assert state.outcomes == {}

    with pytest.raises(InvalidAttemptPermitError):
        await permit.settle(AttemptOutcome.SUCCESS)


async def test_context_manager_releases_on_error_without_a_result() -> None:
    clock = FakeClock()
    gate = _gate(clock)
    with pytest.raises(RuntimeError):
        async with gate.attempt(KEY_A) as permit:
            assert not permit.settled
            raise RuntimeError("transport blew up")

    snapshot = await gate.snapshot()
    assert snapshot.in_flight == 0
    assert snapshot.attempts_settled_total == 0
    assert snapshot.attempts_released_without_outcome_total == 1


async def test_attempt_counts_are_separate_from_usage() -> None:
    clock = FakeClock()
    gate = _gate(clock)
    first = await gate.acquire(KEY_A)
    await first.settle(AttemptOutcome.SUCCESS)
    second = await gate.acquire(KEY_A)
    await second.settle(AttemptOutcome.TRANSIENT_FAILURE)
    third = await gate.acquire(KEY_A)
    await third.release()

    snapshot = await gate.snapshot()
    assert snapshot.attempts_started_total == 3
    assert snapshot.attempts_settled_total == 2
    assert snapshot.attempts_released_without_outcome_total == 1
    assert snapshot.outcomes == {
        AttemptOutcome.SUCCESS: 1,
        AttemptOutcome.TRANSIENT_FAILURE: 1,
    }
    assert not {"usage", "cost", "tokens", "credential"} & set(AttemptGateSnapshot.model_fields)


# -- bounds and validation ----------------------------------------------------


async def test_known_keys_are_bounded_and_idle_keys_are_evicted() -> None:
    clock = FakeClock()
    gate = _gate(clock, max_known_keys=2)

    for key in (KEY_A, KEY_B):
        permit = await gate.acquire(key)
        await permit.settle(AttemptOutcome.SUCCESS)

    evicting = await gate.acquire(KEY_C)
    snapshot = await gate.snapshot()
    assert snapshot.tracked_keys == 2
    assert {entry.key_id for entry in snapshot.keys} == {KEY_B.key_id, KEY_C.key_id}

    held_a = await gate.acquire(KEY_A)
    with pytest.raises(AttemptKeyLimitError):
        await gate.acquire(ProviderEndpointKey("mistral", "api-v1", "acct-delta"))

    await held_a.release()
    await evicting.settle(AttemptOutcome.SUCCESS)


def test_configuration_is_explicit_and_finite() -> None:
    with pytest.raises(ValidationError):
        AttemptGateConfig(global_capacity=0, per_key_capacity=1)
    with pytest.raises(ValidationError):
        AttemptGateConfig(
            global_capacity=1, per_key_capacity=1, failure_window_seconds=float("inf")
        )
    with pytest.raises(ValidationError):
        AttemptGateConfig(
            global_capacity=1, per_key_capacity=1, open_cooldown_seconds=10, max_cooldown_seconds=5
        )

    config = AttemptGateConfig(global_capacity=3, per_key_capacity=2)
    assert config.transient_failure_threshold == 5
    assert config.failure_window_seconds == 60.0
    assert config.open_cooldown_seconds == 30.0


def test_keys_reject_raw_or_malformed_identities() -> None:
    for account in ("", "has space", "sk-live-\nsecret", "a" * 129):
        with pytest.raises(ValueError):
            ProviderEndpointKey("openai", "api-v1", account)
    assert KEY_A.key_id == "openai/api-v1/acct-alpha"


async def test_retry_after_pauses_only_the_affected_account() -> None:
    clock = FakeClock()
    gate = _gate(clock, per_key_capacity=1)
    first = await gate.acquire(KEY_A)
    queued = asyncio.create_task(gate.acquire(KEY_A))
    await _wait_for_pending(gate, 1)

    await first.settle(AttemptOutcome.THROTTLED, retry_after_seconds=600)

    with pytest.raises(AttemptThrottledError) as denied:
        await queued
    assert denied.value.retry_after_seconds == 600
    await (await gate.acquire(KEY_B)).release()
    balance = await gate.snapshot()
    assert balance.pending == 0
    assert balance.throttle_rejections_total == 1
    assert balance.keys[0].throttle_remaining_seconds == 600
    assert balance.keys[0].state == "closed"

    clock.advance(600)
    await (await gate.acquire(KEY_A)).release()


async def test_account_table_pressure_preserves_throttle_state() -> None:
    clock = FakeClock()
    gate = _gate(clock, max_known_keys=1)
    first = await gate.acquire(KEY_A)
    with pytest.raises(ValueError):
        await first.settle(AttemptOutcome.THROTTLED, retry_after_seconds=float("inf"))
    assert not first.settled
    await first.settle(AttemptOutcome.THROTTLED, retry_after_seconds=30)
    with pytest.raises(AttemptKeyLimitError):
        await gate.acquire(KEY_B)
    clock.advance(30)
    await (await gate.acquire(KEY_B)).release()
