# Optional Relay Service (Telegram and Discord)

Status: optional relay core, official-provider webhook adapters and thin
FastAPI app implemented for the approved v1.0.0 remote slice (spec 21.6,
21.6.1, 21.7 and 22.1-22.3). Durable multi-instance metadata storage and live
provider network clients are planned, not implemented in this slice.

## Scope

Files:

- `yantra.remote.relay_core`: provider-agnostic routing, minimal metadata,
  bounded offline queue and server configuration. Imports without the optional
  `relay` extra (no FastAPI or cryptography dependency).
- `yantra.remote.relay_telegram`: Telegram Bot API webhook adapter. Requires no
  optional dependency; outbound delivery uses an injected `TelegramSender`.
- `yantra.remote.relay_discord`: Discord interactions adapter using Ed25519
  verification (`cryptography` from the `relay` extra).
- `yantra.remote.relay_app`: thin FastAPI app created by
  `create_relay_app(config, router, telegram, discord)`. FastAPI is imported
  lazily inside the factory.

The optional packages are declared by the `relay` extra in `pyproject.toml`
(`fastapi`, `cryptography`). This slice does not change packaging.

## Configuration and secrets

`RelayServiceConfig` requires an `https://` `public_base_url` with no embedded
credentials, query or fragment. Construction fails otherwise and
`create_relay_app` re-validates the value before starting.

- `TelegramRelayConfig`: `bot_token` (`SecretStr`), `webhook_secret`
  (`SecretStr`), `max_file_bytes` (default 20 MiB, capped at 100 MiB).
- `DiscordRelayConfig`: `application_id`, `public_key` (64 hex characters),
  `bot_token` (`SecretStr`), optional `allowed_guild_ids` (empty by default, so
  guild interactions are refused).
- `RelayOwnerSettings`: per-owner `queue_ttl_seconds` (default `0.0`, which
  disables offline queueing).

Secret values are only read at the verification/sending boundary. They are not
stored in router metadata, included in results, rendered in responses or
returned by the health endpoint. Configuration serialization masks `SecretStr`
values.

## Routing (`RelayRouter`)

`RelayRouter(connections, clock, *, owner_settings=None, dedupe_ttl=15m,
max_dedupe_entries=10000, max_queue_items=64)` receives live instance state and
delivery through the `InstanceConnections` protocol:

- `is_online(instance_id)`
- `deliver(instance_id, envelope)` returning `RemoteResult`
- `deliver_pairing_claim(instance_id, notice)` returning `RemoteResult`

Metadata stored in memory is intentionally minimal: active/revoked
`RelayBinding` records, one explicitly selected instance per owner, pairing
challenge-owner references, bounded event deduplication records (default
10,000 entries, 15-minute TTL) and bounded queues. No provider credentials,
raw task payloads or task history are retained; event bodies are hashed into
`body_digest` only.

Routing rules:

- Provider identity `(channel, user_id, chat_id)` must map to an active binding
  and the owner must have an explicitly selected instance. Unknown identities
  and revoked bindings are rejected.
- Only the selected instance receives the envelope; if it is offline the result
  has status `unavailable`. The router never falls back to another instance.
- Duplicate `(channel, platform_event_id)` deliveries return the prior bounded
  result with outcome `duplicate` and never create a second envelope.
- Approval/deny hints return `local_approval_required` and are never routed as
  approvals or queued. Only local host approval can authorize consequential
  actions.
- Envelopes contain a random `envelope_id`/`nonce`/`correlation_id`, a
  monotonically increasing per-binding `sequence`, SHA-256 `body_digest` and
  `issued_at`/`expires_at` with a TTL of 15 minutes.
- Pairing claims are routed only to the instance registered as owning the
  challenge reference; expired or unknown references are rejected. Claim
  notices exclude the code from `repr`.

### Offline queue

Queueing is disabled by default. When an owner sets `queue_ttl_seconds > 0`,
offline dispatches are stored per instance up to 64 items and each item expires
at the smaller of the queue TTL and the envelope expiry. `flush_queue` delivers
only non-expired envelopes to a reconnected instance; expired items are
discarded and never delivered. A full queue returns `unavailable`.

## Telegram adapter (`TelegramRelay`)

- Webhook authentication compares `X-Telegram-Bot-Api-Secret-Token` with the
  configured secret in constant time; missing/wrong secrets return HTTP 401
  before parsing or dispatch.
- `update_id` values are deduplicated in a bounded 15-minute/10,000-entry
  ledger; a duplicate yields no second envelope or reply.
- Only `message.chat.type == "private"` is processed. Group/supergroup updates
  are ignored without dispatch. Identity uses immutable numeric `from.id`/chat
  ID; display names are not identity.
- Commands map to normalized commands: `/start`, `/pair` and `/run` start;
  `/status`; `/cancel`; plain private text is passed as an objective (never
  parsed as a shell command). `/start <ref>` routes a pairing claim when the
  relay holds that challenge reference.
- `callback_query` data becomes `approval_request_hint` only.
- Documents and voice messages become `file_exchange` references: file bytes
  are never downloaded. The attachment size limit is enforced, and the content
  ref is derived from a truncated SHA-256 of the provider file ID.
- Outbound messages use `TelegramSender.send_message(chat_id, text)` with
  redacted output split into chunks of at most 4096 characters.

## Discord adapter (`DiscordRelay`)

- Interactions are verified with Ed25519 over
  `timestamp + raw_body` using `X-Signature-Ed25519` and
  `X-Signature-Timestamp`. Missing/invalid signatures return HTTP 401; a
  timestamp more than 5 minutes from the service clock is rejected as stale.
- `type: 1` PING returns `{"type": 1}`.
- Application commands map `/pair` and `/run` to start, `/status`, `/cancel`.
- DM interactions use immutable `user.id` and `channel_id`. Any guild context
  is refused unless the guild ID is explicitly listed in `allowed_guild_ids`.
- Application command starts return a deferred ephemeral acknowledgement
  (`type: 5`, `flags: 64`) with a correlation ID; status/cancel return an
  ephemeral message (type 4, `flags: 64`).
- Button/message-component interactions produce `approval_request_hint` bound
  to the immutable user, channel, action and expiry and return only an
  ephemeral acknowledgement; they never represent approval.
- Interaction IDs are deduplicated in a bounded 15-minute/10,000-entry ledger.

## FastAPI app (`relay_app`)

`create_relay_app(config, router, telegram, discord)` exposes:

- `GET /health`: `{"status": "ok", "channels": [...], "metadata": {...}}` with
  no secrets or public URL.
- `POST /telegram/webhook`: passes the exact raw request body and secret header
  to the Telegram adapter; returns 404 if Telegram is not configured.
- `POST /discord/interactions`: passes the exact raw request body and headers
  to the Discord adapter; returns 404 if Discord is not configured.

Swagger/OpenAPI routes are disabled. Responses contain bounded safe text and
status metadata only; no bot tokens, webhook secrets, signing keys or raw
provider payloads are echoed.

## Deployment notes

- Register one official Telegram bot and one official Discord application per
  deployment. Configure the Telegram webhook URL to
  `https://<public_host>/telegram/webhook` with a random secret token, and the
  Discord interactions endpoint to
  `https://<public_host>/discord/interactions`.
- Terminate TLS with an HTTPS public base URL; the service refuses non-HTTPS
  base URLs.
- Store bot tokens and webhook secrets in server secret storage and inject them
  as `SecretStr` configuration. Do not place them in browser clients, task
  history or logs.
- A single-instance relay can run with in-memory routing metadata. A durable
  metadata store (for example PostgreSQL for binding/dedupe/expiry records) and
  optional shared coordination for multiple relay replicas are **Planned** and
  not implemented here.
- Self-hosted single-user bot mode uses the same adapter and host contract with
  the owner's own credentials; this slice provides the contract boundary but no
  long-polling client.

## Tests and limitations

Focused tests: `tests/unit/test_v1_remote_relay.py` (34 tests) cover Telegram
wrong secret, duplicate `update_id`, group chat ignore, command mapping,
pairing reference claim routing, callback hints, attachment size limits and no
download, chunking; Discord bad signature, stale timestamp, PING/PONG, guild
refusal, button hint-only, deferred ephemeral ack with correlation, command
mapping, duplicate interaction and secret-free responses; router selection,
offline/unavailable behavior, duplicate envelopes, revocation, approval hint
isolation, disabled-by-default and bounded/expiring queues, pairing claim owner
routing and config validation; app HTTPS refusal, health and both webhook
routes with raw-body verification.

Limitations:

- Router metadata, dedupe ledgers and queues are in-process and bounded; a
  restart clears them. Durable persistence is planned.
- Outbound Telegram delivery requires the host to provide a `TelegramSender`
  implementation; no live Bot API HTTP client is included in this slice.
- Discord follow-up delivery for deferred acknowledgements is left to the
  deployment's bot transport.
- No Windows or macOS runtime-specific code is present; verification was run
  on macOS only.
