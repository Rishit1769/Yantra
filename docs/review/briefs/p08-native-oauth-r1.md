FORCE-Task: T-F13-native-oauth
FORCE-Domain: accounts

# Goal
In /Users/rishitsingh/Coding /Yantra implement the native OAuth connection flows that produce the verified `AccountBinding` (commit 52c0967, src/yantra/integrations/accounts/bindings.py) and store tokens in the `TokenVault`. Spec dream_build.md §17.1, §17.3, §17.4 (lines 3081-3190) and §17.7.1 bullets 1-2 ("Wrong state, redirect, expired pairing, mismatched owner, revoked consent or stolen code cannot bind another account"; unsupported account/tenant policies return actionable error). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- File src/yantra/integrations/accounts/oauth.py. `ProviderOAuthConfig{provider, client_id (public), authorization_endpoint, token_endpoint, issuer, redirect_mode: loopback, scopes, device_authorization_endpoint?}` — HTTPS endpoints only; NO client secret field (reject extra). Provide built-in google/microsoft defaults only as endpoint constants; client_id comes from maintainer config.
- `start_authorization(owner_id, provider_config, requested_scopes) -> PendingAuthorization{state (32 bytes urlsafe), code_verifier (43-128 chars), code_challenge S256, nonce, redirect_uri, expires_at (<=10 min), owner_id, authorization_url}`; scopes validated through `ProviderDataPolicy.validate_requested_scopes` (src/yantra/integrations/accounts/policy.py) — send-capable scopes refused before any URL is built.
- `LoopbackCallbackServer`: binds 127.0.0.1 on an ephemeral port only (never 0.0.0.0), single request, exact path, returns a static page without echoing params, closes after first valid or invalid callback or timeout. Use asyncio.start_server; no new dependency.
- `complete_authorization(pending, callback_params, *, http: httpx.AsyncClient, now)`: exact redirect_uri match, constant-time state compare, not expired, single-use (pending consumed even on failure), `error=` param => actionable typed error (e.g. ConsentDenied/AdminApprovalRequired for `access_denied`/`admin_consent_required`/`interaction_required`), exchange code with code_verifier (no secret) via token_endpoint, validate id_token claims WITHOUT a JWT dependency: parse header/payload, check iss == config issuer, aud == client_id, nonce == pending.nonce, exp in future, sub present; signature verification is delegated to an injected `IdTokenVerifier` Protocol (required; tests use a fake) — document that production must supply JWKS verification. Owner mismatch => refuse. Then build AccountBinding(subject/issuer/tenant from claims, `tid` for Microsoft), store refresh token in vault via credential_ref keyring://yantra-accounts/<account_id>, and `AccountRegistry.connect`. Existing binding for the same account_key under another owner => refuse.
- Microsoft device-code flow (`start_device_flow` / `poll_device_flow` with interval/slow_down/expired_token/authorization_declined handling, bounded total time) only when config has device_authorization_endpoint and provider == microsoft; Google device flow is refused (`HeadlessUnavailableError` with actionable message pointing to the optional broker).
- Never log or include tokens/codes/verifiers in exceptions or reprs (SecretStr).

# Scope
May create/edit only: src/yantra/integrations/accounts/oauth.py, src/yantra/integrations/accounts/__init__.py (add exports), tests/unit/test_v1_account_oauth.py, docs/architecture/accounts.md (OAuth section). Off-limits: bindings.py/refresh.py/vault.py semantics (call them), quota.py/policy.py, src/yantra/integrations/mcp/*, dream_build.md. Do not stage or commit.

# Red first
Tests with httpx.MockTransport: happy path binds account; wrong state, wrong redirect, expired pending, reused pending, mismatched owner, nonce/aud/iss mismatch, provider `access_denied` each fail without binding or vault write; loopback server binds 127.0.0.1 only and ignores a second request; send scope rejected before URL; Microsoft device flow handles slow_down then success; Google device flow refused; no secret/code in logs or error strings.

# Checks
uv run pytest -q tests/unit/test_v1_account_oauth.py tests/unit/test_v1_account_bindings.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
