# Account Bindings and Token Lifecycle

Status: **Implemented and tested** for the in-memory binding lifecycle,
keyring token vault adapter, single-flight token refresher and native OAuth
connection flows (`yantra.integrations.accounts`, dream_build.md §17.1–17.6).
The optional OAuth broker and persistent registry adapters are **Planned** and
not implemented in this package yet.

## Implemented

- `bindings.py`. `AccountBinding` is an immutable (frozen, extra-forbidden)
  §17.5 record with the exact fields `account_id`, `owner_id`, `provider`
  (`google` | `microsoft`), `issuer`, `subject`, `tenant_hint`, `display_email`,
  `alias`, `granted_scopes`, `local_tool_grants`, `credential_ref`, `status`,
  `last_verified_at`, `grant_version`. `AccountStatus` is a `StrEnum` with
  exactly `CONNECTING`, `CONNECTED`, `EXPIRED`, `CONSENT_REQUIRED`, `REVOKED`,
  `DISCONNECTED`, `ERROR`. `credential_ref` must be a valid `keyring://`
  reference parsed by `CredentialReference`. `account_key` is
  `sha256(json([provider, issuer, subject, tenant_hint]))`; display email is
  never part of the key, so a display email change does not create a new
  identity. Bindings contain no token fields and reject extra fields.
- `ConnectorTool` declares `name`, `account_ref`,
  `required_provider_scopes`, `required_local_scopes`, `input_schema`,
  `effect_class`. `WritePreviewAccount` exposes `account_id`, `alias`,
  `display_email`.
- `AccountRegistry` is an in-memory, owner-scoped registry. `connect` promotes
  a `CONNECTING` binding to `CONNECTED` (recording `last_verified_at`),
  rejecting duplicate ids and duplicate immutable account keys per owner.
  `select(owner_id, account_id)` is exact and fails for a wrong owner.
  `resolve_for_write(owner_id, agent_id, account_id=None)` returns the explicit
  account or the agent's explicitly configured default, never a silent
  fallback; `preview_for_write` returns the account identity shown in every
  write preview. `disconnect` sets `DISCONNECTED`, clears `local_tool_grants`
  immediately, removes the agent default, invokes registered pending-approval
  cancellers for the binding, deletes the vault credential, and calls the
  optional `ProviderRevocationPort`; without a revoker it returns manual
  provider-side removal instructions. The binding record and its historical
  scope/grant metadata are retained — disconnect is not data deletion.
- `vault.py`. `TokenVault` protocol with `load`, `store`, `delete`.
  `StoredToken` holds only `pydantic.SecretStr` refresh-token material (access
  tokens are never persisted). `KeyringTokenVault` wraps the existing
  `CredentialManager`/OS keyring; there is no plaintext fallback. Errors are
  raised as `TokenVaultError` without token contents.
- `refresh.py`. `TokenRefresher` performs per-binding single-flight refresh:
  concurrent callers share one in-flight task, with a per-account
  `asyncio.Lock` serializing sequential refreshes. Distinct bindings refresh
  concurrently and independently. Access tokens live in memory only and expire
  with configurable clock skew. A rotated refresh token is written to the
  vault before use; a vault write failure leaves the old refresh token in
  place, drops cached access and marks the binding `ERROR`. `InvalidGrantError`
  marks `CONSENT_REQUIRED` (or `REVOKED` when the provider reports revocation)
  and drops cached access; missing stored credentials mark `EXPIRED`.
  `handle_revocation` drops cached access, marks `REVOKED` and invokes pending
  action cancellers. Logs carry only account ids and exception class names —
  never token values, and error messages omit token material.

## Native OAuth connection flows (`oauth.py`)

Status: implemented and tested with `httpx.MockTransport`; real provider
network calls and JWKS signature verification are not bundled here.

- `ProviderOAuthConfig` is strictly a public-client configuration: `provider`
  (`google` | `microsoft`), `client_id`, HTTPS-only `authorization_endpoint`,
  `token_endpoint`, `issuer`, optional HTTPS
  `device_authorization_endpoint`, `redirect_mode: loopback`, and default
  `scopes`. Extra fields (including `client_secret`) are rejected. Built-in
  Google/Microsoft endpoint constants are exported for maintainer config; no
  client IDs are embedded.
- `start_authorization(owner_id, config, requested_scopes, *, redirect_uri,
  now)` validates scopes through `ProviderDataPolicy.validate_requested_scopes`
  (send-capable scopes are refused before any URL is built), creates 32-byte
  urlsafe `state`, a 43–128 character PKCE S256 `code_verifier` (SecretStr in
  repr/export), `nonce`, at most a 10-minute expiry and the provider
  authorization URL with no client secret.
- `LoopbackCallbackServer` binds `asyncio.start_server` to `127.0.0.1` on an
  ephemeral port only, accepts one GET request on the exact callback path,
  rejects duplicate parameters, returns a static page without echoing query
  parameters, and closes after the first valid/invalid callback or timeout.
- `complete_authorization(pending, callback_params, *, http, now, owner_id,
  registry, vault, provider_config, id_token_verifier, ...)` consumes the
  pending pairing immediately (single-use even on failure), checks owner,
  expiry, exact redirect URI, provider error codes (`access_denied` =>
  `ConsentDeniedError`; `admin_consent_required`/`interaction_required` =>
  `AdminApprovalRequiredError`), constant-time state, then exchanges the code
  at `token_endpoint` as a public client using `code_verifier` (no secret).
  The ID token is parsed without a JWT dependency: header/payload decode,
  `alg` not `none`, injected `IdTokenVerifier.verify_signature` call, then
  exact `iss`, `aud == client_id`, `nonce`, future `exp` and non-empty `sub`
  checks. Microsoft bindings require `tid` and record it as `tenant_hint`.
  Only after all checks pass is the refresh token written to the vault
  (`keyring://yantra-accounts/<account_id>`) and the binding connected; an
  existing identity under this or another owner is refused before any vault
  write. Error signatures are delegated to the injected verifier: production
  must supply JWKS signature verification.
- `start_device_flow` / `poll_device_flow` implement Microsoft device-code
  authorization only when `provider == microsoft` and
  `device_authorization_endpoint` is configured. Google device flow is
  refused with `HeadlessUnavailableError` pointing at the optional OAuth
  broker. Polling handles `authorization_pending`, `slow_down` (interval +5s),
  `expired_token`, `authorization_declined`/`access_denied` and is bounded by
  the device-code expiry and `max_wait_seconds`.
- Tokens, authorization codes, device codes and PKCE verifiers are held as
  `SecretStr` or transient strings and never appear in logs, exception
  messages or model reprs/exports.

## Planned / not yet implemented

- Production JWKS-backed `IdTokenVerifier` implementation and real provider
  HTTP clients for token/device endpoints.
- Optional OAuth broker/relay integration for Google headless/server flows
  (§17.3–17.4); browser UI wiring for starting/selecting connections.
- Persistent `AccountRegistry` storage adapter behind the registry port.
- Provider-specific token endpoint adapters implementing
  `ProviderTokenEndpoint` and revocation ports; Gmail/Microsoft connectors.
- Quota coordination and connector policy modules (owned separately).

## Privacy and security notes

OAuth scopes are the provider ceiling; `local_tool_grants` are stricter and
are revoked immediately on disconnect. Disconnect does not touch historical
mail/calendar data. Raw tokens never appear in bindings, exports, logs, error
messages or prompt-visible previews.
