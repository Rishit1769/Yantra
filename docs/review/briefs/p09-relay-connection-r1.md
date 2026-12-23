FORCE-Task: T-F14-relay-connection
FORCE-Domain: remote

# Goal
In /Users/rishitsingh/Coding /Yantra implement the host's outbound authenticated relay connection client. Spec dream_build.md §21.4, §21.5 and §21.7 (lines 3720-3800). Builds on verified src/yantra/remote/{contracts,ingress,pairing}.py (commit 6ff8321). The optional extra `remote` (websockets, cryptography) already exists in pyproject (commit 869c3b5) — do not edit pyproject/uv.lock. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/remote/connection.py; import websockets/cryptography lazily inside functions/classes so `import yantra.remote` works without the extra.
- `InstanceIdentity`: Ed25519 key pair generated locally (cryptography), private key stored via an injected `KeyStore` Protocol (default implementation uses the existing keyring CredentialManager reference scheme; tests use in-memory). Public key fingerprint = sha256 hex.
- Handshake over a `RelayTransport` Protocol (send/recv bytes, close) with a default websockets implementation (wss:// only; ws:// only to 127.0.0.1 in test mode; max frame 256 KiB; no inbound listening socket ever). Relay sends challenge {nonce, relay_time, instance_id}; host signs canonical bytes `yantra-relay-auth-v1|instance_id|nonce|relay_time|binding_version` and replies with signature + public key fingerprint; relay acceptance message required before traffic. Key rotation: `rotate(old_identity)` produces new key and a rotation proof signed by the old key; requires an `owner_confirmed: bool` parameter True or raises.
- `RelayConnection(identity, transport_factory, ingress: RemoteIngress, clock, sleep, random)`: heartbeat every 30 s (configurable), offline detection after 2 missed heartbeats; reconnect with exponential backoff with full jitter between 1 and 60 s (cap) using injected random/sleep; bounded inbound and outbound queues (64 items per instance, byte cap) — overflow returns `busy`, never unbounded buffering; resume from the last acknowledged cursor only (send `resume_from` = last acked; messages <= cursor ignored); every inbound envelope goes through `RemoteIngress.accept` before anything else; expired messages rejected; outbound results are acknowledged by relay before being dropped from the outbound queue.
- Never transmit model keys, OAuth tokens or reusable dispatch claims: outbound `RemoteResult.safe_text` only (validate with ingress's make_safe_result).

# Scope
May create/edit only: src/yantra/remote/connection.py, src/yantra/remote/__init__.py (exports; keep imports lazy-safe), tests/unit/test_v1_remote_connection.py (use pytest.importorskip("cryptography") for key tests; transport faked in-memory; no real network), docs/architecture/remote.md (connection section). Off-limits: other remote modules' semantics, src/yantra/remote/relay_* (another worker), pyproject/uv.lock, dream_build.md. Do not stage or commit.

# Red first
Tests: handshake signature verifies with the public key and fails with another key; rotation without owner confirmation raises; heartbeat loss marks offline; backoff delays bounded within [1,60] with jitter and increasing; queue overflow => busy; resume skips acked messages; expired inbound rejected via ingress; import yantra.remote without websockets installed path (simulate by checking no top-level import in module source).

# Checks
uv sync --locked --all-groups --extra remote ; uv run pytest -q tests/unit/test_v1_remote_connection.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright ; uv sync --locked --all-groups

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
