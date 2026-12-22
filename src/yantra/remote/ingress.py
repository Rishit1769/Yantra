"""Host-side remote ingress: validation, replay protection and scope policy.

Implements spec 21.3-21.5, 21.6.1, 21.7 and 22.3 without network I/O. The
host treats every remote envelope as a scoped untrusted request: relay
authentication is routing authority only, message text is objective text and
never an executable shell command, and approval hints never consume approvals.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field

from yantra.core.identity import Principal, TrustLevel
from yantra.remote.contracts import (
    SUPPORTED_SCHEMA_VERSION,
    BindingState,
    BoundedRemoteId,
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

MAX_ENVELOPE_TTL = timedelta(minutes=15)
REPLAY_WINDOW = timedelta(minutes=5)
MAX_BODY_BYTES = 64 * 1024
MAX_LEDGER_ENTRIES = 10_000
LEDGER_TTL = timedelta(minutes=15)
MAX_TRACKED_SEQUENCES = 1024
RATE_LIMIT_MAX_PER_BINDING = 20
RATE_LIMIT_WINDOW = timedelta(seconds=60)
MAX_QUEUE_ITEMS = 64
MAX_QUEUE_ITEM_BYTES = 64 * 1024
MAX_QUEUE_TOTAL_BYTES = 1024 * 1024
DEFAULT_QUEUE_TTL_SECONDS = 300.0

_ALWAYS_DENIED_ACTIONS = frozenset(action.value for action in ProhibitedRemoteAction) | frozenset(
    {
        "arbitrary_shell",
        "run_shell",
        "exec",
        "file_export",
        "export_sensitive_file",
        "account_modify",
        "modify_account",
        "destructive",
        "destructive_action",
        "privileged_approval",
        "approve",
        "approve_action",
        "consume_approval",
    }
)

_REQUIRED_SCOPE: Mapping[RemoteCommand, RemoteScope] = {
    RemoteCommand.START: RemoteScope.START,
    RemoteCommand.STATUS: RemoteScope.STATUS,
    RemoteCommand.CANCEL: RemoteScope.CANCEL,
    RemoteCommand.SELECT_MODEL: RemoteScope.SELECT,
    RemoteCommand.SELECT_INSTANCE: RemoteScope.SELECT,
    RemoteCommand.SELECT_SESSION: RemoteScope.SELECT,
    RemoteCommand.FILE_EXCHANGE: RemoteScope.FILE_EXCHANGE,
}

_HINT_COMMANDS = frozenset({RemoteCommand.APPROVAL_REQUEST_HINT, RemoteCommand.DENY_HINT})


class PolicyOutcome(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"


class PolicyDecision(BaseModel):
    """Scope policy result for one remote request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: PolicyOutcome
    reason: str = Field(min_length=1, max_length=128)
    required_scope: RemoteScope | None = None


class RemoteScopePolicy:
    """Stateless remote authorization policy (spec 21.7 and 22.3).

    Routine requests require their dedicated scope. Prohibited actions (shell,
    sensitive file export, account modification, destructive effects and
    approvals) are always denied regardless of granted scopes. Approval and
    deny hints only yield ``local_approval_required``.
    """

    def __init__(self, prohibited_actions: frozenset[str] | None = None) -> None:
        extra = _ALWAYS_DENIED_ACTIONS if prohibited_actions is None else prohibited_actions
        self._prohibited = frozenset(action.strip().lower() for action in extra)

    @property
    def prohibited_actions(self) -> frozenset[str]:
        return self._prohibited

    @staticmethod
    def normalize_command(command: RemoteCommand | str) -> RemoteCommand | None:
        if isinstance(command, RemoteCommand):
            return command
        try:
            return RemoteCommand(command.strip().lower())
        except ValueError:
            return None

    def required_scope(self, command: RemoteCommand) -> RemoteScope | None:
        return _REQUIRED_SCOPE.get(command)

    def evaluate(self, binding: RelayBinding, command: RemoteCommand | str) -> PolicyDecision:
        if binding.state is not BindingState.ACTIVE:
            return PolicyDecision(outcome=PolicyOutcome.DENY, reason="binding_revoked")
        raw = command.value if isinstance(command, RemoteCommand) else command.strip().lower()
        if raw in self._prohibited:
            return PolicyDecision(outcome=PolicyOutcome.DENY, reason="prohibited_action")
        normalized = self.normalize_command(command)
        if normalized is None:
            return PolicyDecision(outcome=PolicyOutcome.DENY, reason="unknown_command")
        if normalized in _HINT_COMMANDS:
            return PolicyDecision(
                outcome=PolicyOutcome.LOCAL_APPROVAL_REQUIRED,
                reason="local_approval_required",
            )
        required = _REQUIRED_SCOPE.get(normalized)
        if required is None:
            return PolicyDecision(outcome=PolicyOutcome.DENY, reason="unknown_command")
        if required not in binding.granted_remote_scopes:
            return PolicyDecision(
                outcome=PolicyOutcome.DENY,
                reason="scope_denied",
                required_scope=required,
            )
        return PolicyDecision(
            outcome=PolicyOutcome.ALLOW,
            reason="allowed",
            required_scope=required,
        )


def _uuid_for(namespace: str, value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        return uuid5(NAMESPACE_URL, f"yantra-remote-{namespace}:{value}")


def _scope_digest(scopes: frozenset[RemoteScope]) -> str:
    joined = ",".join(sorted(scope.value for scope in scopes))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def build_remote_principal(
    binding: RelayBinding,
    *,
    granted_scopes: frozenset[RemoteScope],
    policy_version: str = "v1",
) -> Principal:
    """Build the restricted remote principal mapped onto ``Principal``.

    Mapping: ``TrustLevel.UNTRUSTED`` (no dedicated remote trust level exists
    in ``yantra.core.identity``), ``channel = "remote:<channel>"``,
    ``policy_ref = "remote:<binding_id>:<scope-digest>"`` carrying only the
    granted scopes, and deterministic UUIDs derived from owner/instance refs
    when those refs are not UUIDs.
    """

    effective = granted_scopes & binding.granted_remote_scopes
    return Principal(
        owner_id=_uuid_for("owner", binding.owner_ref),
        tenant_id=_uuid_for("tenant", binding.owner_ref),
        instance_id=_uuid_for("instance", binding.instance_id),
        channel=f"remote:{binding.channel.value}",
        policy_ref=f"remote:{binding.binding_id}:{_scope_digest(effective)}:{policy_version}",
        trust_level=TrustLevel.UNTRUSTED,
    )


class ReplayLedger:
    """Bounded replay/deduplication ledger with TTL (max 10k entries).

    Deduplicates by (channel, platform_event_id) and envelope_id, records
    used nonces and tracks per-binding monotonic sequences.
    """

    def __init__(
        self,
        clock: Callable[[], datetime],
        *,
        max_entries: int = MAX_LEDGER_ENTRIES,
        ttl: timedelta = LEDGER_TTL,
    ) -> None:
        if max_entries < 1 or max_entries > MAX_LEDGER_ENTRIES:
            raise ValueError("max_entries must be between 1 and 10000")
        if ttl <= timedelta(0):
            raise ValueError("ledger ttl must be positive")
        self._clock = clock
        self._max_entries = max_entries
        self._ttl = ttl
        self._entries: OrderedDict[str, tuple[datetime, RemoteResult | None]] = OrderedDict()
        self._sequences: OrderedDict[str, int] = OrderedDict()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    def purge_expired(self) -> None:
        now = self._now()
        expired = [key for key, (expires_at, _) in self._entries.items() if expires_at <= now]
        for key in expired:
            del self._entries[key]

    def _get(self, key: str) -> tuple[bool, RemoteResult | None]:
        self.purge_expired()
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        return True, entry[1]

    def prior_result(self, key: str) -> RemoteResult | None:
        """Return the stored result for a duplicate key, or ``None`` if unseen."""

        _, result = self._get(key)
        return result

    def has_key(self, key: str) -> bool:
        present, _ = self._get(key)
        return present

    def record(self, key: str, result: RemoteResult | None = None) -> None:
        if len(self._entries) >= self._max_entries and key not in self._entries:
            self.purge_expired()
        now = self._now()
        self._entries[key] = (now + self._ttl, result)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def last_sequence(self, binding_id: str) -> int | None:
        return self._sequences.get(binding_id)

    def record_sequence(self, binding_id: str, sequence: int) -> None:
        self._sequences[binding_id] = sequence
        self._sequences.move_to_end(binding_id)
        while len(self._sequences) > MAX_TRACKED_SEQUENCES:
            self._sequences.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


class RemoteDecision(BaseModel):
    """Host decision for one inbound remote envelope."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: DecisionOutcome
    reason: str = Field(min_length=1, max_length=128)
    result: RemoteResult
    principal: Principal | None = None
    remote_scopes: frozenset[RemoteScope] = frozenset()

    @property
    def accepted(self) -> bool:
        return self.outcome is DecisionOutcome.ACCEPTED


class RemoteIngress:
    """Transport-agnostic host ingress for remote channel envelopes."""

    def __init__(
        self,
        instance_id: str,
        bindings: Mapping[str, RelayBinding] | Callable[[str], RelayBinding | None],
        policy: RemoteScopePolicy,
        replay_ledger: ReplayLedger,
        clock: Callable[[], datetime],
        *,
        rate_limit_max: int = RATE_LIMIT_MAX_PER_BINDING,
        rate_limit_window: timedelta = RATE_LIMIT_WINDOW,
    ) -> None:
        if not instance_id or len(instance_id) > 128:
            raise ValueError("instance_id must be a bounded identifier")
        if rate_limit_max < 1:
            raise ValueError("rate_limit_max must be positive")
        if rate_limit_window <= timedelta(0):
            raise ValueError("rate_limit_window must be positive")
        self._instance_id = instance_id
        self._bindings = bindings
        self._policy = policy
        self._ledger = replay_ledger
        self._clock = clock
        self._rate_limit_max = rate_limit_max
        self._rate_limit_window = rate_limit_window
        self._rate_windows: dict[str, deque[datetime]] = {}

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    def _lookup_binding(self, binding_id: str) -> RelayBinding | None:
        if callable(self._bindings):
            return self._bindings(binding_id)
        return self._bindings.get(binding_id)

    @staticmethod
    def _rejected(reason: str, correlation_id: str) -> RemoteDecision:
        result = RemoteResult(
            correlation_id=correlation_id,
            status=ResultStatus.REJECTED,
            safe_text=make_safe_result(f"Remote request rejected: {reason}."),
            delivery_state=DeliveryState.PROVIDER_ACCEPTED,
        )
        return RemoteDecision(
            outcome=DecisionOutcome.REJECTED,
            reason=reason,
            result=result,
        )

    def _check_rate(self, binding_id: str, now: datetime) -> bool:
        cutoff = now - self._rate_limit_window
        window = self._rate_windows.setdefault(binding_id, deque())
        while window and window[0] <= cutoff:
            window.popleft()
        if len(window) >= self._rate_limit_max:
            return False
        window.append(now)
        return True

    def accept(self, envelope: RemoteEnvelope, raw_body: bytes) -> RemoteDecision:
        """Validate one envelope and return the host decision.

        Accepted, hint and policy-denied deliveries are recorded in the replay
        ledger and advance the per-binding sequence. Validation failures are
        rejected without recording state.
        """

        correlation_id = envelope.correlation_id

        # --- structural validation -----------------------------------------
        if envelope.schema_version != SUPPORTED_SCHEMA_VERSION:
            return self._rejected("unsupported_schema_version", correlation_id)
        if envelope.instance_id != self._instance_id:
            return self._rejected("instance_mismatch", correlation_id)
        binding = self._lookup_binding(envelope.binding_id)
        if binding is None:
            return self._rejected("unknown_binding", correlation_id)
        if binding.state is not BindingState.ACTIVE:
            return self._rejected("binding_revoked", correlation_id)
        if (
            binding.instance_id != envelope.instance_id
            or binding.channel is not envelope.channel
            or binding.user_id != envelope.platform_user_id
            or binding.allowed_chat_id != envelope.chat_id
        ):
            return self._rejected("binding_mismatch", correlation_id)

        # --- time window and replay window ---------------------------------
        now = self._now()
        if envelope.issued_at > now:
            return self._rejected("not_yet_valid", correlation_id)
        if envelope.expires_at <= now:
            return self._rejected("expired", correlation_id)
        if envelope.expires_at - envelope.issued_at > MAX_ENVELOPE_TTL:
            return self._rejected("ttl_exceeds_limit", correlation_id)
        if now - envelope.issued_at > REPLAY_WINDOW:
            return self._rejected("outside_replay_window", correlation_id)

        # --- bounded body and digest ---------------------------------------
        if len(raw_body) > MAX_BODY_BYTES:
            return self._rejected("body_too_large", correlation_id)
        actual_digest = hashlib.sha256(raw_body).hexdigest()
        if actual_digest != envelope.body_digest:
            return self._rejected("body_digest_mismatch", correlation_id)

        # --- deduplication (before sequence: duplicates reuse old sequence) --
        event_key = f"event:{envelope.channel.value}:{envelope.platform_event_id}"
        envelope_key = f"envelope:{envelope.envelope_id}"
        nonce_key = f"nonce:{binding.binding_id}:{envelope.nonce}"
        prior = self._ledger.prior_result(event_key)
        if prior is None:
            prior = self._ledger.prior_result(envelope_key)
        if prior is not None:
            return RemoteDecision(
                outcome=DecisionOutcome.DUPLICATE,
                reason="duplicate",
                result=prior,
            )
        if self._ledger.has_key(event_key) or self._ledger.has_key(envelope_key):
            return self._rejected("duplicate_id", correlation_id)
        if self._ledger.has_key(nonce_key):
            return self._rejected("replayed_nonce", correlation_id)

        # --- per-binding monotonic sequence and throttling -----------------
        last_sequence = self._ledger.last_sequence(binding.binding_id)
        if last_sequence is not None and envelope.sequence <= last_sequence:
            return self._rejected("stale_sequence", correlation_id)
        if not self._check_rate(binding.binding_id, now):
            return self._rejected("rate_limited", correlation_id)

        # --- scope policy ---------------------------------------------------
        decision = self._policy.evaluate(binding, envelope.command)
        if decision.outcome is PolicyOutcome.DENY:
            result = RemoteResult(
                correlation_id=correlation_id,
                status=ResultStatus.REJECTED,
                safe_text=make_safe_result("Remote request denied by host policy."),
                delivery_state=DeliveryState.PROVIDER_ACCEPTED,
            )
            self._record_processed(envelope, event_key, envelope_key, nonce_key, result)
            return RemoteDecision(
                outcome=DecisionOutcome.REJECTED,
                reason=decision.reason,
                result=result,
            )
        if decision.outcome is PolicyOutcome.LOCAL_APPROVAL_REQUIRED:
            result = RemoteResult(
                correlation_id=correlation_id,
                status=ResultStatus.LOCAL_APPROVAL_REQUIRED,
                safe_text=make_safe_result(
                    "Local host approval required; remote hints cannot authorize actions."
                ),
                delivery_state=DeliveryState.PROVIDER_ACCEPTED,
            )
            principal = build_remote_principal(binding, granted_scopes=frozenset())
            self._record_processed(envelope, event_key, envelope_key, nonce_key, result)
            return RemoteDecision(
                outcome=DecisionOutcome.LOCAL_APPROVAL_REQUIRED,
                reason="local_approval_required",
                result=result,
                principal=principal,
                remote_scopes=frozenset(),
            )

        granted = frozenset(binding.granted_remote_scopes)
        principal = build_remote_principal(binding, granted_scopes=granted)
        result = RemoteResult(
            correlation_id=correlation_id,
            status=ResultStatus.ACCEPTED,
            safe_text=make_safe_result(
                f"Remote command accepted for instance {binding.instance_id}."
            ),
            delivery_state=DeliveryState.PROVIDER_ACCEPTED,
        )
        self._record_processed(envelope, event_key, envelope_key, nonce_key, result)
        return RemoteDecision(
            outcome=DecisionOutcome.ACCEPTED,
            reason="accepted",
            result=result,
            principal=principal,
            remote_scopes=granted,
        )

    def _record_processed(
        self,
        envelope: RemoteEnvelope,
        event_key: str,
        envelope_key: str,
        nonce_key: str,
        result: RemoteResult,
    ) -> None:
        self._ledger.record(event_key, result)
        self._ledger.record(envelope_key, result)
        self._ledger.record(nonce_key, None)
        self._ledger.record_sequence(envelope.binding_id, envelope.sequence)


class QueueOutcome(StrEnum):
    """Outcome of a bounded offline delivery-queue operation."""

    QUEUED = "queued"
    EMPTY = "empty"
    EXPIRED = "expired"
    FULL = "full"
    TOO_LARGE = "too_large"
    LOCAL_APPROVAL_REQUIRED = "local_approval_required"


class QueuedDelivery(BaseModel):
    """One bounded offline delivery entry with an explicit expiry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    queue_id: BoundedRemoteId
    binding_id: BoundedRemoteId
    channel: RemoteChannel
    command: RemoteCommand
    result: RemoteResult
    enqueued_at: datetime
    expires_at: datetime


class _QueueItem:
    __slots__ = ("delivery", "size_bytes")

    def __init__(self, delivery: QueuedDelivery, size_bytes: int) -> None:
        self.delivery = delivery
        self.size_bytes = size_bytes


class RemoteDeliveryQueue:
    """Bounded per-instance offline delivery queue with explicit expiration.

    Approvals are never queued: approval request/deny hints are dropped with
    ``local_approval_required``. Expired items are never returned by
    ``dequeue``; they are discarded with ``QueueOutcome.EXPIRED``.
    """

    def __init__(
        self,
        clock: Callable[[], datetime],
        *,
        max_items: int = MAX_QUEUE_ITEMS,
        max_item_bytes: int = MAX_QUEUE_ITEM_BYTES,
        max_total_bytes: int = MAX_QUEUE_TOTAL_BYTES,
        ttl_seconds: float = DEFAULT_QUEUE_TTL_SECONDS,
    ) -> None:
        if max_items < 1 or max_items > MAX_QUEUE_ITEMS:
            raise ValueError("max_items must be between 1 and 64")
        if max_item_bytes < 1 or max_total_bytes < max_item_bytes:
            raise ValueError("queue byte bounds are invalid")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self._clock = clock
        self._max_items = max_items
        self._max_item_bytes = max_item_bytes
        self._max_total_bytes = max_total_bytes
        self._ttl = timedelta(seconds=ttl_seconds)
        self._items: deque[_QueueItem] = deque()
        self._total_bytes = 0
        self._counter = 0

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock must return timezone-aware datetimes")
        return now

    def _drop_expired(self, now: datetime) -> None:
        kept: deque[_QueueItem] = deque()
        for item in self._items:
            if item.delivery.expires_at <= now:
                self._total_bytes -= item.size_bytes
            else:
                kept.append(item)
        self._items = kept

    def __len__(self) -> int:
        return len(self._items)

    def enqueue(
        self,
        result: RemoteResult,
        *,
        command: RemoteCommand,
        binding_id: str,
        channel: RemoteChannel,
    ) -> QueueOutcome:
        if command in _HINT_COMMANDS or result.status is ResultStatus.LOCAL_APPROVAL_REQUIRED:
            return QueueOutcome.LOCAL_APPROVAL_REQUIRED
        now = self._now()
        self._drop_expired(now)
        size_bytes = len(result.safe_text.encode("utf-8")) + len(
            (result.approval_preview or "").encode("utf-8")
        )
        if size_bytes > self._max_item_bytes:
            return QueueOutcome.TOO_LARGE
        if (
            len(self._items) >= self._max_items
            or self._total_bytes + size_bytes > self._max_total_bytes
        ):
            return QueueOutcome.FULL
        self._counter += 1
        delivery = QueuedDelivery(
            queue_id=f"queue-{self._counter}",
            binding_id=binding_id,
            channel=channel,
            command=command,
            result=result,
            enqueued_at=now,
            expires_at=now + self._ttl,
        )
        self._items.append(_QueueItem(delivery=delivery, size_bytes=size_bytes))
        self._total_bytes += size_bytes
        return QueueOutcome.QUEUED

    def dequeue(self) -> tuple[QueuedDelivery | None, QueueOutcome]:
        if not self._items:
            return None, QueueOutcome.EMPTY
        now = self._now()
        item = self._items.popleft()
        self._total_bytes -= item.size_bytes
        if item.delivery.expires_at <= now:
            return None, QueueOutcome.EXPIRED
        return item.delivery, QueueOutcome.QUEUED


__all__ = [
    "DEFAULT_QUEUE_TTL_SECONDS",
    "LEDGER_TTL",
    "MAX_BODY_BYTES",
    "MAX_ENVELOPE_TTL",
    "MAX_LEDGER_ENTRIES",
    "MAX_QUEUE_ITEMS",
    "REPLAY_WINDOW",
    "PolicyDecision",
    "PolicyOutcome",
    "QueueOutcome",
    "QueuedDelivery",
    "RemoteDecision",
    "RemoteDeliveryQueue",
    "RemoteIngress",
    "RemoteScopePolicy",
    "ReplayLedger",
    "build_remote_principal",
]
