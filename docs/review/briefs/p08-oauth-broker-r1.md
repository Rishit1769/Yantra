FORCE-Task: T-F13-oauth-broker
FORCE-Domain: oauth-broker

# Goal
In /Users/rishitsingh/Coding /Yantra implement the OPTIONAL OAuth broker for provider-approved web/server OAuth flows and headless Google connection. Spec dream_build.md §17.3–17.4 (lines 3151-3190). The broker must never be required for local use. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- Optional extra in pyproject.toml: `broker = ["fastapi>=0.115,<1", "cryptography>=43,<46"]` under [project.optional-dependencies]; run `uv lock`. Core package must not import fastapi/cryptography at import time (guard imports inside the broker modules only; `import yantra` and all existing tests must work without the extra). Add a test that importing yantra.integrations.accounts does not import fastapi.
- Core logic (no FastAPI) in src/yantra/integrations/accounts/broker_core.py: `BrokerStateStore` issuing expiring (<=10 min) single-use state bound to (instance_id, owner_id, provider, operation, nonce) — HMAC-signed with a server secret held only by the broker (SecretStr) and recorded server-side for single use; `BrokerCallback.handle(params)` validates exact redirect, state signature + not expired + not used + provider match, then exchanges the code server-side using the confidential web client credentials (SecretStr; never logged; exchange via injected httpx.AsyncClient), and seals the token payload for the paired host using X25519 + HKDF-SHA256 + ChaCha20Poly1305 (cryptography) with the host's registered public key and AAD = instance_id|owner_id|state id; produces a one-time handoff record retrievable once by the authenticated instance, then deletes transient material (code, tokens). Host side `open_handoff(sealed, host_private_key, expected_instance, expected_owner)` in the same module.
- Thin FastAPI app in src/yantra/integrations/accounts/broker_app.py: `create_broker_app(config, store, ...)` with routes POST /v1/authorize (authenticated instance via injected verifier -> returns signed expiring authorization URL), GET /v1/callback (provider redirect; static response, no token in URL or body), POST /v1/handoff (authenticated instance retrieves its single sealed handoff, then it is deleted). HTTPS termination is deployment's job; refuse to start unless config.public_base_url is https.
- Never place tokens in URLs, logs, responses other than the sealed handoff; ordinary persistence of tokens forbidden (in-memory store with TTL by default; storage port Protocol for deployments).
- Microsoft: broker may be used, but native/device flows remain preferred; registrations are not interchangeable (config per provider+mode).

# Scope
May create/edit only: pyproject.toml (the one extra), uv.lock, src/yantra/integrations/accounts/broker_core.py, broker_app.py, tests/unit/test_v1_oauth_broker.py (skip module cleanly with pytest.importorskip("fastapi") / ("cryptography") for app/crypto tests, but keep the import-isolation test unconditional), docs/architecture/oauth-broker.md (new; optional component, deployment and provider verification requirements as Planned). Do NOT edit src/yantra/integrations/accounts/__init__.py. Off-limits everything else, dream_build.md. Do not stage or commit.

# Red first
Tests (with `uv sync --extra broker`): state forgery/expiry/reuse/wrong provider rejected; callback with stolen code for another instance cannot be opened by a different host key or instance AAD; handoff retrievable once; transient code/token removed after handoff; no token substring in any response body, URL or caplog; app refuses non-https base URL; core import without fastapi works.

# Checks
uv sync --locked --extra broker ; uv run pytest -q tests/unit/test_v1_oauth_broker.py ; uv sync --locked ; uv run pytest -q tests/unit/test_v1_oauth_broker.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
