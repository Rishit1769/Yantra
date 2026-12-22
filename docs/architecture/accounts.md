# Account Bindings and Token Lifecycle

Status: **Implemented and tested** for the in-memory binding lifecycle,
keyring token vault adapter and single-flight token refresher
(`yantra.integrations.accounts`, dream_build.md §17.5–17.6). Native OAuth
flows, the optional OAuth broker and persistence adapters are **Planned** and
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

## Planned / not yet implemented

- Official native OAuth authorization-code + PKCE flows and browser account
  selection, state/redirect/pairing validation (§17.7.1 bullets 1–2).
- Optional OAuth broker/relay integration.
- Persistent `AccountRegistry` storage adapter behind the registry port.
- Provider-specific token endpoint adapters implementing
  `ProviderTokenEndpoint` and revocation ports; Gmail/Microsoft connectors.
- Quota coordination and connector policy modules (owned separately).

## Privacy and security notes

OAuth scopes are the provider ceiling; `local_tool_grants` are stricter and
are revoked immediately on disconnect. Disconnect does not touch historical
mail/calendar data. Raw tokens never appear in bindings, exports, logs, error
messages or prompt-visible previews.
