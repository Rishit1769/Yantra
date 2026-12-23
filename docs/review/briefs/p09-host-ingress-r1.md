FORCE-Task: T-F14-host-ingress
FORCE-Domain: remote

# Goal
In <repo> implement host-side remote ingress (transport-agnostic, no network) in src/yantra/remote/. Spec dream_build.md §21.2–21.5 (lines 3660-3760), §21.6.1 acceptance, §21.7 and §22.3 (lines 3760-3880). Run `git status --short` / `git log -3 --oneline` first. src/yantra/remote/__init__.py exists (staged docstring); you may add exports.

# Decisions already made
- contracts.py: exactly `RemoteEnvelope{schema_version, envelope_id, channel: telegram|discord, platform_event_id, platform_user_id, chat_id, binding_id, instance_id, session_ref?, command, content_refs, issued_at, expires_at, correlation_id}` plus §21.5 transport fields `nonce, sequence, body_digest`; `RelayBinding{binding_id, instance_id, owner_ref, channel, user_id, allowed_chat_id, granted_remote_scopes, state: active|revoked, created_at, revoked_at?}`; `RemoteResult{correlation_id, run_id?, status, safe_text, artifact_refs, approval_preview?, delivery_state, event_cursor?}`. Frozen, extra forbid, bounded (ids <=128, safe_text <=4000, content_refs <=8). `RemoteCommand` normalized enum: start, status, cancel, select_model, select_instance, select_session, file_exchange, approval_request_hint, deny_hint.
- pairing.py: `PairingService(instance_id, owner_ref, clock, rng=secrets)`: `create_challenge(channel, ttl<=10min) -> PairingChallenge{challenge_id, code (8 chars from unambiguous alphabet, >=40 bits) or link token (32 bytes)}`; store ONLY sha256(code+challenge salt); max 5 attempts per challenge and global rate limit per channel user (e.g. 10/hour); `claim(code, channel, platform_user_id, chat_id, is_private_chat)` -> PendingClaim requiring host confirmation (`confirm(claim_id, confirmed_identity)` shows exact platform user id; display names never identity); consume once; replay, expired, wrong channel, cross-owner, non-private chat => refuse. Confirm creates RelayBinding (active) atomically. `revoke(binding_id)` sets revoked, records revoked_at, invokes registered callbacks (terminate sessions, invalidate pending remote approvals/callbacks).
- ingress.py: `RemoteIngress(instance_id, bindings, policy: RemoteScopePolicy, replay_ledger, clock)`: `accept(envelope, raw_body: bytes) -> RemoteDecision` validates schema_version, instance_id matches, binding active and channel/user/chat exactly match, issued_at <= now <= expires_at (and expires within max TTL 15 min), replay window (reject issued_at older than 5 min), body sha256 == body_digest, dedupe by (channel, platform_event_id) and envelope_id in a bounded ledger (max 10k entries, TTL), per-binding monotonic sequence (reject <= last seen), per-binding rate limit. Duplicate => `duplicate` outcome returning the previous correlation result (never a second run). Builds a restricted trusted principal (reuse `Principal` from src/yantra/core/identity.py with a dedicated remote trust level if one exists; otherwise document mapping) with only granted_remote_scopes.
- `RemoteScopePolicy`: routine remote requests allowed only for start/status/cancel/select_*; file_exchange requires explicit scope; always deny (regardless of scopes) arbitrary shell, sensitive file export, account modification, destructive effects and approvals; approval_request_hint/deny_hint produce a `LocalApprovalRequired` result (never consume approvals). Message text is objective text only, never parsed as a shell command.
- Offline/queue: `RemoteDeliveryQueue(max_items=64 per instance, max_bytes, ttl)`; expired items are rejected on dequeue with `expired` status; approvals never queued (hint dropped with `local_approval_required`).
- Output minimization: `make_safe_result(text, max_chars)` truncates with explicit marker, strips anything matching configured secret patterns (reuse redaction helpers if present in src/yantra/observability or core; else simple bounded patterns) and never includes tokens.

# Scope
May create/edit only: src/yantra/remote/{__init__,contracts,pairing,ingress}.py, tests/unit/test_v1_remote_ingress.py, tests/unit/test_v1_remote_pairing.py, docs/architecture/remote.md (new; Implemented vs Planned: relay connection/service and local approval tasks pending). Off-limits: src/yantra/remote/approval.py (another worker), everything else, dream_build.md. Do not stage or commit.

# Red first
Tests: wrong/expired/reused code cannot bind; 6th attempt locked; non-private chat refused; cross-owner claim refused; host confirmation required; duplicate platform_event_id returns duplicate without new run; stale sequence/expired/replayed/body digest mismatch rejected; revoked binding or different chat/user rejected; shell/export/destructive/approval commands denied even with scopes; queue expiry; safe text truncation marker.

# Checks
uv run pytest -q tests/unit/test_v1_remote_ingress.py tests/unit/test_v1_remote_pairing.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
