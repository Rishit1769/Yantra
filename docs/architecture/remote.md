# Remote Ingress, Pairing and Relay Contracts

Status: host-side contracts, pairing and ingress implemented for the approved
v1.0.0 remote slice (spec sections 21.2-21.7, 22.3 and 22.4 boundaries).

Scope implemented in this slice (transport-agnostic, no network I/O):

- `yantra.remote.contracts`: frozen wire models and output minimization.
- `yantra.remote.pairing`: host pairing service with hashed challenges and
  revocable bindings.
- `yantra.remote.ingress`: host ingress validation, replay ledger, scope
  policy, restricted principal mapping and bounded offline delivery queue.

Planned / not in this slice:

- Relay connection and outbound authenticated TLS transport, heartbeats,
  reconnect backoff, key enrollment/rotation and relay service endpoints.
- Local approval UI/task integration (`src/yantra/remote/approval.py` is a
  separate task). Approval hints only produce `local_approval_required`.
- Telegram and Discord adapter network clients and provider signature checks.

## Contracts (`yantra.remote.contracts`)

All models are frozen Pydantic models with `extra="forbid"` and bounded
identifiers (1-128 chars). `content_refs` and `artifact_refs` are capped at 8.

- `RemoteEnvelope`: `schema_version, envelope_id, channel (telegram|discord),
  platform_event_id, platform_user_id, chat_id, binding_id, instance_id,
  session_ref?, command, content_refs, issued_at, expires_at, correlation_id`
  plus section 21.5 transport fields `nonce, sequence, body_digest` (64 hex
  chars). Timestamps must be timezone-aware and `expires_at > issued_at`.
- `RelayBinding`: `binding_id, instance_id, owner_ref, channel, user_id,
  allowed_chat_id, granted_remote_scopes, state (active|revoked), created_at,
  revoked_at?`. Revoked bindings require `revoked_at`; active ones forbid it.
- `RemoteResult`: `correlation_id, run_id?, status, safe_text (<=4000),
  artifact_refs, approval_preview?, delivery_state, event_cursor?`.
- `RemoteCommand`: `start, status, cancel, select_model, select_instance,
  select_session, file_exchange, approval_request_hint, deny_hint`.
- `RemoteScope`: `remote.start, remote.status, remote.cancel, remote.select,
  remote.file_exchange`.
- `make_safe_result(text, max_chars=4000)` redacts credential-style patterns
  (`api_key=...`, `password=...`, `Bearer ...`) using the same expressions as
  the observability logger and truncates with an explicit `...[truncated]`
  marker. `max_chars` must be within 1..4000.

## Pairing (`yantra.remote.pairing`)

`PairingService(instance_id, owner_ref, clock, rng=secrets)`:

- `create_challenge(channel, ttl<=10min, *, link_token=False, owner_ref=None)`
  returns `PairingChallenge{challenge_id, channel, code|link_token,
  expires_at}`. Codes are 8 characters from a 32-character unambiguous
  alphabet (40 bits, derived from 5 random bytes). Link tokens are 32 random
  bytes (base64url, 43 chars). Only `sha256(secret + salt)` and the random
  salt are stored; the raw secret is returned once to the host.
- `claim(code, channel, platform_user_id, chat_id, is_private_chat,
  *, owner_ref=None)` requires a private chat, a matching channel and a live
  unused challenge. Failures are capped at 5 per channel identity (the 6th
  attempt is refused even with the correct code, reason `attempts_exhausted`)
  and all attempts are rate limited to 10 per channel identity per hour
  (`rate_limited`). Successful claims reset the failure counter.
- Claim returns `PendingClaim`; no binding exists until the host calls
  `confirm(claim_id, ConfirmedIdentity(platform_user_id, display_name?,
  granted_remote_scopes), *, owner_ref=None)`. Confirmation requires the exact
  immutable platform user ID; display names never participate in identity.
  Claims expire after at most 5 minutes or the challenge expiry, and replay of
  a claim or confirmation is refused (`challenge_consumed`, `claim_consumed`).
- Cross-owner creation, claim or confirmation with a mismatched `owner_ref`
  is refused (`cross_owner`). Unknown codes, wrong channel, expired challenges
  and reused codes are refused (`invalid_code`, `challenge_expired`,
  `challenge_consumed`).
- Confirmation atomically stores one active `RelayBinding`.
- `revoke(binding_id)` sets `state=revoked`, records `revoked_at` and invokes
  registered callbacks so the host can terminate sessions and invalidate
  pending remote approvals/callbacks. Revocation is idempotent; callbacks run
  once. `get_binding` and the `bindings` property expose stored bindings for
  ingress wiring.

## Ingress (`yantra.remote.ingress`)

`RemoteIngress(instance_id, bindings, policy, replay_ledger, clock)` accepts
`bindings` as a mapping or a lookup callable (for example
`PairingService.get_binding`) and returns `RemoteDecision{outcome, reason,
result, principal?, remote_scopes}`.

`accept(envelope, raw_body)` validates, in order:

1. `schema_version == 1`, matching `instance_id`, known active binding whose
   instance, channel, user ID and chat ID exactly match the envelope.
2. `issued_at <= now < expires_at`, envelope TTL `<= 15 min`, and
   `now - issued_at <= 5 min` (replay window).
3. Body size `<= 64 KiB` and `sha256(raw_body) == body_digest`.
4. Deduplication by `(channel, platform_event_id)` and `envelope_id` in the
   bounded `ReplayLedger` (max 10,000 entries, 15-minute TTL). A duplicate
   returns outcome `duplicate` with the previous stored `RemoteResult`
   (same correlation ID) and never starts a second run. Nonce reuse with new
   event/envelope IDs is rejected (`replayed_nonce`).
5. Per-binding monotonic sequence: `sequence <= last seen` is rejected
   (`stale_sequence`). Sequence tracking is bounded to 1,024 bindings.
6. Per-binding rate limit (default 20 delivered requests per 60 seconds,
   `rate_limited`).
7. Scope policy evaluation.

Validation failures return outcome `rejected` with bounded reason codes and
do not record ledger or sequence state. Accepted, hint and policy-denied
deliveries are recorded in the ledger and advance the sequence.

`RemoteScopePolicy.evaluate(binding, command_or_action)`:

- `start`, `status`, `cancel` and `select_*` require their dedicated scope
  (`remote.start`, `remote.status`, `remote.cancel`, `remote.select`).
- `file_exchange` requires the explicit `remote.file_exchange` scope.
- `approval_request_hint` and `deny_hint` return `local_approval_required`
  regardless of scopes, produce a `local_approval_required` result and never
  accept, consume or queue an approval. No scopes are granted to the principal
  for hints.
- Shell, sensitive file export, account modification, destructive effects and
  approvals (`ProhibitedRemoteAction` plus common aliases), any unknown action
  and revoked bindings are always denied regardless of granted scopes.
- Message text (`raw_body`) is treated as objective text only. It is never
  parsed as a shell command or as proof of approval; accepted results carry a
  fixed safe acknowledgement rather than echoing raw text.

### Principal mapping

`Principal` in `yantra.core.identity` has no dedicated remote trust level, so
remote decisions map onto the existing contract as:

- `trust_level = TrustLevel.UNTRUSTED` (always).
- `channel = "remote:<telegram|discord>"`.
- `policy_ref = "remote:<binding_id>:<first 16 hex of sha256(sorted granted
  scopes)>:v1"`, encoding only the binding's granted scopes.
- `owner_id`, `tenant_id`, `instance_id`: parsed UUIDs when the refs are UUIDs,
  otherwise deterministic `uuid5(NAMESPACE_URL, "yantra-remote-...")` values.
- The decision also carries the exact `remote_scopes` frozenset; the runtime
  should authorize against that set and never infer broader authority.

## Bounded offline delivery queue

`RemoteDeliveryQueue(clock, max_items=64, max_item_bytes=64 KiB,
max_total_bytes=1 MiB, ttl_seconds=300)` queues `RemoteResult` deliveries per
instance.

- Approval hints (hint commands or `local_approval_required` results) are
  never stored and return `local_approval_required`.
- Items carry `enqueued_at` and `expires_at`. `dequeue()` pops the oldest item;
  an expired item is discarded and reported as `(None, QueueOutcome.EXPIRED)`
  so stale commands are never executed after reconnect.
- Enqueue enforces item count, per-item bytes and total bytes
  (`full`, `too_large`). Expired entries are purged on enqueue.

## Tests and limitations

Focused tests: `tests/unit/test_v1_remote_pairing.py` and
`tests/unit/test_v1_remote_ingress.py` cover wrong/expired/reused codes,
attempt lockout, rate limiting, non-private chats, cross-owner refusal,
confirmation and replay, duplicate delivery deduplication, stale sequence,
expired envelopes, replay window, body digest mismatch, nonce replay, binding
mismatch/revocation, scope requirements, prohibited actions with all scopes,
approval hint handling, objective text handling, safe text truncation and
redaction, ledger bounds and queue expiry/bounds.

Limitations: this slice performs no network I/O and has no relay transport,
key enrollment/rotation, provider adapters, or local approval UI. Sequence
memory is in-process and bounded; a host restart resets it, so deployments
relying on strict cross-restart sequence tracking must persist the ledger.
Cross-platform behavior is pure Python; verification here covers macOS only.
