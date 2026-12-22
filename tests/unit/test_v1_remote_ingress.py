"""Red-first tests for host-side remote ingress (dream_build.md 21.2-21.7, 22.3)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest

from yantra.core.identity import TrustLevel
from yantra.remote.contracts import (
    BindingState,
    DecisionOutcome,
    DeliveryState,
    ProhibitedRemoteAction,
    RelayBinding,
    RemoteChannel,
    RemoteCommand,
    RemoteEnvelope,
    RemoteResult,
    RemoteScope,
    ResultStatus,
    make_safe_result,
)
from yantra.remote.ingress import (
    PolicyOutcome,
    QueueOutcome,
    RemoteDeliveryQueue,
    RemoteIngress,
    RemoteScopePolicy,
    ReplayLedger,
    build_remote_principal,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
CHANNEL = RemoteChannel.TELEGRAM
ALL_SCOPES = frozenset(RemoteScope)


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def make_binding(
    *,
    scopes: frozenset[RemoteScope] = ALL_SCOPES,
    state: BindingState = BindingState.ACTIVE,
    user_id: str = "user-1",
    chat_id: str = "chat-1",
) -> RelayBinding:
    return RelayBinding(
        binding_id="binding-1",
        instance_id="instance-1",
        owner_ref="owner-1",
        channel=CHANNEL,
        user_id=user_id,
        allowed_chat_id=chat_id,
        granted_remote_scopes=scopes,
        state=state,
        created_at=NOW,
        revoked_at=NOW if state is BindingState.REVOKED else None,
    )


class Harness:
    def __init__(self, binding: RelayBinding | None = None) -> None:
        self.clock = FakeClock(NOW)
        self.binding = binding or make_binding()
        self.ledger = ReplayLedger(self.clock)
        self.policy = RemoteScopePolicy()
        self.ingress = RemoteIngress(
            "instance-1",
            {self.binding.binding_id: self.binding},
            self.policy,
            self.ledger,
            self.clock,
        )
        self.counter = 0

    def envelope(
        self,
        *,
        command: RemoteCommand = RemoteCommand.START,
        body: bytes = b"summarize inbox",
        sequence: int | None = None,
        issued_at: datetime | None = None,
        expires_at: datetime | None = None,
        envelope_id: str | None = None,
        platform_event_id: str | None = None,
        nonce: str | None = None,
        correlation_id: str | None = None,
        platform_user_id: str | None = None,
        chat_id: str | None = None,
        binding_id: str | None = None,
        instance_id: str = "instance-1",
        schema_version: int = 1,
    ) -> tuple[RemoteEnvelope, bytes]:
        self.counter += 1
        index = self.counter
        issued = issued_at or self.clock.now
        expires = expires_at or (issued + timedelta(minutes=5))
        envelope = RemoteEnvelope(
            schema_version=schema_version,
            envelope_id=envelope_id or f"env-{index}",
            channel=CHANNEL,
            platform_event_id=platform_event_id or f"event-{index}",
            platform_user_id=platform_user_id or self.binding.user_id,
            chat_id=chat_id or self.binding.allowed_chat_id,
            binding_id=binding_id or self.binding.binding_id,
            instance_id=instance_id,
            command=command,
            issued_at=issued,
            expires_at=expires,
            correlation_id=correlation_id or f"corr-{index}",
            nonce=nonce or f"nonce-{index}",
            sequence=self.counter if sequence is None else sequence,
            body_digest=hashlib.sha256(body).hexdigest(),
        )
        return envelope, body


# ---------------------------------------------------------------------------
# Acceptance and principal construction
# ---------------------------------------------------------------------------


def test_valid_start_accepted_with_restricted_remote_principal() -> None:
    harness = Harness()
    envelope, body = harness.envelope()
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.ACCEPTED
    assert decision.result.correlation_id == envelope.correlation_id
    assert decision.result.status is ResultStatus.ACCEPTED
    assert decision.principal is not None
    assert decision.principal.trust_level is TrustLevel.UNTRUSTED
    assert decision.principal.channel == "remote:telegram"
    assert decision.principal.policy_ref.startswith("remote:binding-1:")
    assert decision.remote_scopes == ALL_SCOPES


def test_principal_never_escalates_trust_and_is_deterministic() -> None:
    binding = make_binding()
    first = build_remote_principal(binding, granted_scopes=frozenset({RemoteScope.START}))
    second = build_remote_principal(binding, granted_scopes=frozenset({RemoteScope.START}))
    assert first == second
    assert first.trust_level is TrustLevel.UNTRUSTED
    assert (
        first.policy_ref
        != build_remote_principal(
            binding, granted_scopes=frozenset({RemoteScope.CANCEL})
        ).policy_ref
    )


# ---------------------------------------------------------------------------
# Deduplication and replay protection
# ---------------------------------------------------------------------------


def test_duplicate_platform_event_returns_duplicate_without_second_run() -> None:
    harness = Harness()
    envelope, body = harness.envelope()
    first = harness.ingress.accept(envelope, body)
    assert first.outcome is DecisionOutcome.ACCEPTED
    again = harness.ingress.accept(envelope, body)
    assert again.outcome is DecisionOutcome.DUPLICATE
    assert again.reason == "duplicate"
    assert again.result.correlation_id == first.result.correlation_id
    assert again.principal is None

    # Same provider event with a new envelope/correlation still dedupes.
    replayed, replayed_body = harness.envelope(
        platform_event_id=envelope.platform_event_id,
        correlation_id="corr-other",
    )
    dup2 = harness.ingress.accept(replayed, replayed_body)
    assert dup2.outcome is DecisionOutcome.DUPLICATE
    assert dup2.result.correlation_id == first.result.correlation_id


def test_duplicate_envelope_id_deduped() -> None:
    harness = Harness()
    envelope, body = harness.envelope()
    first = harness.ingress.accept(envelope, body)
    second, second_body = harness.envelope(envelope_id=envelope.envelope_id)
    dup = harness.ingress.accept(second, second_body)
    assert dup.outcome is DecisionOutcome.DUPLICATE
    assert dup.result.correlation_id == first.result.correlation_id


def test_stale_sequence_rejected() -> None:
    harness = Harness()
    first, body = harness.envelope(sequence=5)
    assert harness.ingress.accept(first, body).outcome is DecisionOutcome.ACCEPTED
    stale, stale_body = harness.envelope(sequence=5)
    decision = harness.ingress.accept(stale, stale_body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "stale_sequence"
    older, older_body = harness.envelope(sequence=3)
    assert harness.ingress.accept(older, older_body).reason == "stale_sequence"
    newer, newer_body = harness.envelope(sequence=6)
    assert harness.ingress.accept(newer, newer_body).outcome is DecisionOutcome.ACCEPTED


def test_expired_envelope_rejected() -> None:
    harness = Harness()
    envelope, body = harness.envelope(
        issued_at=NOW - timedelta(minutes=4),
        expires_at=NOW - timedelta(seconds=1),
    )
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "expired"


def test_envelope_older_than_replay_window_rejected() -> None:
    harness = Harness()
    envelope, body = harness.envelope(
        issued_at=NOW - timedelta(minutes=6),
        expires_at=NOW + timedelta(minutes=5),
    )
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "outside_replay_window"


def test_ttl_longer_than_fifteen_minutes_rejected() -> None:
    harness = Harness()
    envelope, body = harness.envelope(
        issued_at=NOW,
        expires_at=NOW + timedelta(minutes=16),
    )
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "ttl_exceeds_limit"


def test_body_digest_mismatch_rejected() -> None:
    harness = Harness()
    envelope, _ = harness.envelope(body=b"original objective")
    decision = harness.ingress.accept(envelope, b"tampered objective")
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "body_digest_mismatch"


def test_replayed_nonce_rejected() -> None:
    harness = Harness()
    first, body = harness.envelope(nonce="nonce-fixed")
    assert harness.ingress.accept(first, body).outcome is DecisionOutcome.ACCEPTED
    reused, reused_body = harness.envelope(nonce="nonce-fixed")
    decision = harness.ingress.accept(reused, reused_body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "replayed_nonce"


def test_unsupported_schema_and_wrong_instance_rejected() -> None:
    harness = Harness()
    envelope, body = harness.envelope(schema_version=2)
    assert harness.ingress.accept(envelope, body).reason == "unsupported_schema_version"
    wrong, wrong_body = harness.envelope(instance_id="instance-2")
    assert harness.ingress.accept(wrong, wrong_body).reason == "instance_mismatch"


# ---------------------------------------------------------------------------
# Binding and identity checks
# ---------------------------------------------------------------------------


def test_revoked_binding_rejected() -> None:
    binding = make_binding(state=BindingState.REVOKED)
    harness = Harness(binding)
    envelope, body = harness.envelope()
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "binding_revoked"
    assert decision.principal is None


def test_different_user_chat_or_unknown_binding_rejected() -> None:
    harness = Harness()
    wrong_user, body1 = harness.envelope(platform_user_id="user-2")
    assert harness.ingress.accept(wrong_user, body1).reason == "binding_mismatch"
    wrong_chat, body2 = harness.envelope(chat_id="chat-2")
    assert harness.ingress.accept(wrong_chat, body2).reason == "binding_mismatch"
    unknown, body3 = harness.envelope(binding_id="binding-missing")
    assert harness.ingress.accept(unknown, body3).reason == "unknown_binding"


def test_binding_for_different_channel_rejected() -> None:
    binding = make_binding()
    harness = Harness(binding)
    envelope, body = harness.envelope()
    discord = envelope.model_copy(update={"channel": RemoteChannel.DISCORD})
    assert harness.ingress.accept(discord, body).reason == "binding_mismatch"


# ---------------------------------------------------------------------------
# Remote scope policy and prohibited actions
# ---------------------------------------------------------------------------


def test_routine_command_requires_its_scope() -> None:
    binding = make_binding(scopes=frozenset({RemoteScope.STATUS}))
    harness = Harness(binding)
    start, body = harness.envelope(command=RemoteCommand.START)
    decision = harness.ingress.accept(start, body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "scope_denied"
    status, status_body = harness.envelope(command=RemoteCommand.STATUS)
    assert harness.ingress.accept(status, status_body).outcome is DecisionOutcome.ACCEPTED


def test_file_exchange_requires_explicit_scope() -> None:
    without = Harness(make_binding(scopes=frozenset({RemoteScope.START})))
    envelope, body = without.envelope(command=RemoteCommand.FILE_EXCHANGE)
    assert without.ingress.accept(envelope, body).reason == "scope_denied"
    with_scope = Harness(make_binding(scopes=frozenset({RemoteScope.FILE_EXCHANGE})))
    envelope2, body2 = with_scope.envelope(command=RemoteCommand.FILE_EXCHANGE)
    assert with_scope.ingress.accept(envelope2, body2).outcome is DecisionOutcome.ACCEPTED


@pytest.mark.parametrize(
    "action",
    [
        *[action.value for action in ProhibitedRemoteAction],
        "arbitrary_shell",
        "run_shell",
        "shell",
        "file_export",
        "sensitive_file_export",
        "account_modification",
        "modify_account",
        "destructive",
        "destructive_effect",
        "approval",
        "approve",
        "privileged_approval",
        "unknown_command",
    ],
)
def test_prohibited_and_unknown_actions_denied_even_with_all_scopes(action: str) -> None:
    policy = RemoteScopePolicy()
    binding = make_binding(scopes=ALL_SCOPES)
    decision = policy.evaluate(binding, action)
    assert decision.outcome is PolicyOutcome.DENY
    if action in policy.prohibited_actions:
        assert decision.reason == "prohibited_action"
    else:
        assert decision.reason == "unknown_command"


def test_prohibited_actions_cannot_be_constructed_as_envelope_commands() -> None:
    with pytest.raises(ValueError):
        RemoteCommand("shell")


def test_approval_hints_never_authorize_and_yield_local_approval_required() -> None:
    harness = Harness(make_binding(scopes=ALL_SCOPES))
    for command in (RemoteCommand.APPROVAL_REQUEST_HINT, RemoteCommand.DENY_HINT):
        envelope, body = harness.envelope(command=command)
        decision = harness.ingress.accept(envelope, body)
        assert decision.outcome is DecisionOutcome.LOCAL_APPROVAL_REQUIRED
        assert decision.accepted is False
        assert decision.result.status is ResultStatus.LOCAL_APPROVAL_REQUIRED
        assert decision.remote_scopes == frozenset()
        assert "Local host approval required" in decision.result.safe_text


def test_message_text_is_objective_not_shell_command() -> None:
    harness = Harness()
    envelope, body = harness.envelope(command=RemoteCommand.START, body=b"rm -rf / # text")
    decision = harness.ingress.accept(envelope, body)
    assert decision.outcome is DecisionOutcome.ACCEPTED
    assert "rm -rf" not in decision.result.safe_text


def test_per_binding_rate_limit_applied() -> None:
    harness = Harness()
    for _ in range(20):
        envelope, body = harness.envelope()
        assert harness.ingress.accept(envelope, body).outcome is DecisionOutcome.ACCEPTED
    limited, limited_body = harness.envelope()
    decision = harness.ingress.accept(limited, limited_body)
    assert decision.outcome is DecisionOutcome.REJECTED
    assert decision.reason == "rate_limited"


# ---------------------------------------------------------------------------
# Safe results and output minimization
# ---------------------------------------------------------------------------


def test_safe_text_truncation_has_explicit_marker() -> None:
    long_text = "x" * 5000
    safe = make_safe_result(long_text, 100)
    assert len(safe) == 100
    assert safe.endswith("...[truncated]")
    assert make_safe_result("short", 100) == "short"
    assert len(make_safe_result("y" * 4000, 4000)) == 4000
    with pytest.raises(ValueError):
        make_safe_result("x", 0)
    with pytest.raises(ValueError):
        make_safe_result("x", 4001)


def test_safe_text_strips_secret_patterns() -> None:
    text = "use api_key=supersecret and Authorization: tok and Bearer abc.def.ghi"
    safe = make_safe_result(text)
    assert "supersecret" not in safe
    assert "abc.def.ghi" not in safe
    assert "[REDACTED]" in safe


# ---------------------------------------------------------------------------
# Bounded replay ledger and offline delivery queue
# ---------------------------------------------------------------------------


def test_replay_ledger_is_bounded_and_expires() -> None:
    clock = FakeClock(NOW)
    ledger = ReplayLedger(clock, max_entries=2, ttl=timedelta(minutes=5))
    ledger.record("a")
    ledger.record("b")
    ledger.record("c")
    assert len(ledger) == 2
    assert not ledger.has_key("a")
    assert ledger.has_key("c")
    clock.advance(timedelta(minutes=6))
    assert not ledger.has_key("c")


def test_queue_expired_item_rejected_with_expired_status() -> None:
    clock = FakeClock(NOW)
    queue = RemoteDeliveryQueue(clock, ttl_seconds=60)
    result = RemoteResult(
        correlation_id="corr-1",
        status=ResultStatus.ACCEPTED,
        safe_text="accepted",
        delivery_state=DeliveryState.PENDING,
    )
    assert (
        queue.enqueue(
            result,
            command=RemoteCommand.START,
            binding_id="binding-1",
            channel=CHANNEL,
        )
        is QueueOutcome.QUEUED
    )
    clock.advance(timedelta(seconds=61))
    item, outcome = queue.dequeue()
    assert item is None
    assert outcome is QueueOutcome.EXPIRED


def test_queue_never_stores_approval_hints() -> None:
    clock = FakeClock(NOW)
    queue = RemoteDeliveryQueue(clock)
    hint = RemoteResult(
        correlation_id="corr-1",
        status=ResultStatus.LOCAL_APPROVAL_REQUIRED,
        safe_text="local approval required",
        delivery_state=DeliveryState.PENDING,
    )
    assert (
        queue.enqueue(
            hint,
            command=RemoteCommand.APPROVAL_REQUEST_HINT,
            binding_id="binding-1",
            channel=CHANNEL,
        )
        is QueueOutcome.LOCAL_APPROVAL_REQUIRED
    )
    assert (
        queue.enqueue(
            hint,
            command=RemoteCommand.START,
            binding_id="binding-1",
            channel=CHANNEL,
        )
        is QueueOutcome.LOCAL_APPROVAL_REQUIRED
    )
    assert len(queue) == 0
    assert queue.dequeue() == (None, QueueOutcome.EMPTY)


def test_queue_bounds_items_and_size() -> None:
    clock = FakeClock(NOW)
    queue = RemoteDeliveryQueue(clock, max_items=2, max_item_bytes=100, max_total_bytes=150)
    result = RemoteResult(
        correlation_id="corr-1",
        status=ResultStatus.ACCEPTED,
        safe_text="a" * 80,
        delivery_state=DeliveryState.PENDING,
    )
    assert (
        queue.enqueue(result, command=RemoteCommand.START, binding_id="b", channel=CHANNEL)
        is QueueOutcome.QUEUED
    )
    assert (
        queue.enqueue(result, command=RemoteCommand.START, binding_id="b", channel=CHANNEL)
        is QueueOutcome.FULL
    )
    huge = result.model_copy(update={"safe_text": "a" * 101})
    assert (
        queue.enqueue(huge, command=RemoteCommand.START, binding_id="b", channel=CHANNEL)
        is QueueOutcome.TOO_LARGE
    )
    item, outcome = queue.dequeue()
    assert item is not None and outcome is QueueOutcome.QUEUED
    assert item.result.correlation_id == "corr-1"
