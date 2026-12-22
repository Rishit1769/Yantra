# Optional OAuth Broker

Status: **Implemented and tested** for the core state/callback/sealing logic and
the thin FastAPI routes, against mocked provider HTTP transports
(`yantra.integrations.accounts.broker_core` and
`yantra.integrations.accounts.broker_app`, dream_build.md §17.3–17.4).
**Planned / not bundled**: real provider verification evidence, production
Id-token/issuer claim validation inside the broker, HTTPS termination, provider
client registrations, and persistent/production handoff storage adapters.

The broker is an **optional** component installed through the
`yantra[broker]` extra (`fastapi`, `cryptography`). Importing `yantra` or
`yantra.integrations.accounts` never imports FastAPI or cryptography, and the
native loopback PKCE and Microsoft device-code flows remain fully available
without the broker.

## Purpose

For provider-approved web/server OAuth flows (including headless Google
connection where no local browser/loopback exists), the broker:

1. Holds confidential web-client credentials only on its server (as
   `SecretStr`, never logged or placed in URLs).
2. Issues HMAC-signed, expiring (at most 10 minutes) single-use state bound to
   `(instance_id, owner_id, provider, operation, nonce)` and recorded
   server-side.
3. Receives the provider callback on `GET /v1/callback`, validates exact
   redirect, state signature, expiry, single-use, provider and redirect, then
   exchanges the authorization code server-side using the confidential client.
4. Seals the token payload to the paired host's registered X25519 public key
   with X25519 + HKDF-SHA256 + ChaCha20Poly1305 and
   `AAD = instance_id|owner_id|state_id`.
5. Stores a one-time handoff record retrievable once by the authenticated
   instance (`POST /v1/handoff`) and deletes it on retrieval. Authorization
   codes and plaintext tokens are never persisted or logged.

## Public interfaces

- `BrokerProviderConfig`: per-provider web registration (`provider`, `mode:
  "web"`, `client_id`, `client_secret`, HTTPS `authorization_endpoint`,
  `token_endpoint`, exact HTTPS `redirect_uri`, `scopes`, optional `issuer`).
  Broker web registrations are distinct from native/device public-client
  registrations and are not interchangeable.
- `BrokerConfig`: `public_base_url` (HTTPS only), `callback_path` (default
  `/v1/callback`), provider map, `handoff_ttl` (default 5 minutes, max 10).
  Each provider `redirect_uri` must exactly equal
  `public_base_url + callback_path`.
- `BrokerStateStore(secret, ttl=..., clock=...)`: `issue(...)` returns a signed
  `IssuedState`; `validate(state_token, provider=..., redirect_uri=...)`
  checks signature, expiry, provider/redirect match and single use. Forged,
  expired, reused and wrong-provider states are rejected.
- `BrokerCallback.handle(params)` performs callback validation, token
  exchange via an injected `httpx.AsyncClient` and sealed handoff creation,
  returning a `HandoffReceipt` without token material.
- `open_handoff(sealed, host_private_key, expected_instance, expected_owner)`
  opens the sealed envelope only for the paired host key and exact AAD.
- `HostKeyRegistry`, `InMemoryHandoffStore` (TTL, in-memory default) and the
  `HandoffStore` protocol for deployment-supplied storage.
- `create_broker_app(config, store, *, host_keys, handoffs, authenticator,
  http, clock=None)` creates the FastAPI app with:
  - `POST /v1/authorize`: authenticated instance (`authenticator` verifier)
    returns a signed expiring authorization URL; no token material.
  - `GET /v1/callback`: static HTML success/error page; duplicate query
    parameters and invalid callbacks are rejected; no code/token is echoed.
  - `POST /v1/handoff`: authenticated instance retrieves its sealed handoff
    once; subsequent calls return `handoff_unavailable`.

The app refuses to start unless `config.public_base_url` is HTTPS. HTTPS
termination, host authentication, key registration and network exposure are
deployment responsibilities.

## Provider and deployment requirements (Planned verification)

- **Google**: headless connection uses the official registered web client's
  HTTPS callback through this optional broker; there is no generic Google
  device-code assumption. Broker handling of restricted Gmail/Calendar data
  remains **Planned** pending provider verification, security review and
  documented data handling; if that approval is absent, headless official
  connection is unavailable rather than improvised.
- **Microsoft**: native authorization-code + PKCE and eligible MSAL
  device-code flows remain preferred. The broker may be used for registered
  web flows, but tenant Conditional Access, MFA and admin consent must not be
  weakened, and registrations/tokens are not interchangeable across
  provider/mode.
- Never place access or refresh tokens in browser URL parameters, relay chat,
  logs or ordinary persistence tables. Ordinary token persistence is forbidden:
  the default handoff store is in-memory with TTL, and deployments may inject
  a storage port implementation only with approved protection.
- Maintaining provider branding, redirect/authorized domain registration,
  scope minimization and verification evidence is outside this code and
  remains **Planned**.
