FORCE-Task: T-F14-relay-service
FORCE-Domain: remote-relay
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Relay service modules are disjoint from the host connection client and only consume the verified remote contracts.

# Goal
In /Users/rishitsingh/Coding /Yantra implement the OPTIONAL relay service core and thin FastAPI app hosting official Telegram and Discord adapters and instance routing. Spec dream_build.md §21.6 (lines 3762-3780), §22.1–22.3 (lines 3800-3880), §21.6.1 acceptance. Uses verified contracts in src/yantra/remote/contracts.py (commit 6ff8321). Optional extra `relay` (fastapi, cryptography) exists (commit 869c3b5) — do not edit pyproject/uv.lock. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- Files: src/yantra/remote/relay_core.py (no FastAPI), relay_telegram.py, relay_discord.py, relay_app.py (FastAPI, lazily imported). Core must import without the extra.
- Telegram: webhook handler validates header `X-Telegram-Bot-Api-Secret-Token` with constant-time compare against a configured secret (SecretStr); dedupe by update_id (bounded TTL ledger); accept only `message.chat.type == "private"` and immutable `from.id`; map /start <ref>, /pair, /run, /status, /cancel, plain text => start objective; callback_query => approval_request_hint only; documents/voice => file_exchange reference only (file_id, size, mime; enforce size limit; never auto-download). Outbound via an injected `TelegramSender` Protocol (sendMessage with chunking <=4096 chars).
- Discord: verify interactions with Ed25519 over `timestamp + raw_body` using headers X-Signature-Ed25519 / X-Signature-Timestamp and the application public key (cryptography); reject stale timestamp (>5 min); PING => PONG; application commands /pair, /run, /status, /cancel; component (button) interactions => approval_request_hint bound to user/channel/action/expiry but never approval; guild context without explicit configured scope => refused (DM/private only baseline); respond with deferred ephemeral ack and correlation id for long tasks.
- relay_core: `RelayRouter` maps provider identity (channel, user_id, chat_id) -> active RelayBinding -> instance_id; routes only to the explicitly selected connected instance (registry of live instances fed by a `InstanceConnections` Protocol); offline => RemoteResult status unavailable; optional bounded per-instance queue only when owner setting `queue_ttl_seconds>0` (max 64 items, TTL), expired never delivered; pairing claims routed to the instance owning the challenge reference; builds RemoteEnvelope with nonce, sequence (per binding), body_digest, issued_at/expires_at (<=15 min). Minimal metadata stored (bindings, dedupe, expiry) — no provider credentials, no task history; bot tokens/signing secrets as SecretStr from config.
- relay_app: `create_relay_app(config, router, telegram, discord)` routes POST /telegram/webhook, POST /discord/interactions, plus health; raw body used for signature verification; responses contain no secrets; refuse to start without https public base URL.

# Scope
May create/edit only: src/yantra/remote/relay_core.py, relay_telegram.py, relay_discord.py, relay_app.py, tests/unit/test_v1_remote_relay.py (importorskip fastapi/cryptography where needed; core tests unconditional), docs/architecture/remote-relay.md (new; official bot registration, deployment, durable metadata store as Planned). Do NOT edit src/yantra/remote/__init__.py (another worker). Off-limits: connection.py and other remote modules' semantics, pyproject/uv.lock, dream_build.md. Do not stage or commit.

# Red first
Tests: Telegram wrong secret rejected; duplicate update_id yields one envelope; group chat ignored; Discord bad signature/stale timestamp rejected, valid PING => PONG; guild interaction refused; button => hint only; routing to unselected/offline instance => unavailable; queue disabled by default; expired queued item not delivered; revoked binding cannot route; no secret in responses/logs.

# Checks
uv sync --locked --all-groups --extra relay ; uv run pytest -q tests/unit/test_v1_remote_relay.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright ; uv sync --locked --all-groups

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
