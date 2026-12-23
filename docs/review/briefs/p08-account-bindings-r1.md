FORCE-Task: T-F13-account-bindings
FORCE-Domain: accounts

# Goal
In /Users/rishitsingh/Coding /Yantra implement account binding lifecycle in src/yantra/integrations/accounts/. Spec dream_build.md §17.5–17.6 (lines 3190-3260) and §17.7.1 bullets 3-4 (multiple accounts refresh independently; never silently use a different account; no raw tokens in logs, DB, prompt context, relay or export). Run `git status --short` / `git log -3 --oneline` first. Package __init__ exists (docstring only); you may add exports.

# Decisions already made
- File bindings.py: `AccountStatus` StrEnum exactly CONNECTING, CONNECTED, EXPIRED, CONSENT_REQUIRED, REVOKED, DISCONNECTED, ERROR. `AccountBinding` exactly the §17.5 fields {account_id, owner_id, provider (google|microsoft), issuer, subject, tenant_hint?, display_email, alias, granted_scopes, local_tool_grants, credential_ref, status, last_verified_at, grant_version} frozen; `account_key` = sha256 of (provider, issuer, subject, tenant_hint) — never display email. `ConnectorTool{name, account_ref, required_provider_scopes, required_local_scopes, input_schema, effect_class}`.
- `credential_ref` is a string reference handled by the existing `CredentialManager` / `CredentialReference` (src/yantra/security/credentials.py; keyring scheme). Token material is `pydantic.SecretStr` only, stored/retrieved via a `TokenVault` Protocol whose default implementation wraps CredentialManager/keyring; tests use an in-memory fake vault. Bindings themselves never contain tokens; `model_dump`/repr/export of a binding must contain no token.
- `AccountRegistry` (in-memory, owner-scoped; persistence port optional Protocol for later): connect(binding) (CONNECTING->CONNECTED), select(owner_id, account_id) exact (no fallback/default switching unless explicitly configured default per agent; `resolve_for_write(agent_id, account_id|None)` returns the explicit or configured default and the preview must include it — expose `WritePreviewAccount{account_id, alias, display_email}`), `disconnect(account_id)`: status DISCONNECTED, revokes local_tool_grants immediately, invokes registered pending-approval cancel callbacks, deletes vault credentials, calls provider revocation port if supported else returns instructions text, does not touch historical data.
- `TokenRefresher`: per-binding asyncio.Lock single-flight refresh (concurrent callers await the same in-flight refresh), refresh via injected `ProviderTokenEndpoint` Protocol, atomic rotation (write new refresh token to vault before discarding old; on vault failure keep old and mark ERROR), respect expiry with skew, cached access token in memory only; on invalid_grant => CONSENT_REQUIRED/REVOKED and cached access dropped; revocation invalidates cached access and cancels pending actions. Different bindings refresh independently in parallel.
- Logging: never log token values; add a test capturing logs with caplog asserting no token substring.

# Scope
May create/edit only: src/yantra/integrations/accounts/__init__.py, bindings.py, vault.py, refresh.py, tests/unit/test_v1_account_bindings.py, docs/architecture/accounts.md (new; Implemented vs Planned, note OAuth flows/broker pending). Off-limits: src/yantra/integrations/mcp/*, quota.py (another worker in same package: src/yantra/integrations/accounts/quota.py and policy.py are theirs), src/yantra/security/* (read only), dream_build.md. Do not stage or commit.

# Red first
Tests: two bindings refresh concurrently and independently; 10 concurrent refreshes of one binding hit the endpoint once; rotated refresh token stored atomically, vault failure keeps old; invalid_grant => CONSENT_REQUIRED and access dropped; disconnect revokes grants, cancels pending approvals, deletes vault entry; account key ignores display email change; select with wrong owner fails; no token in repr/model_dump/json/logs.

# Checks
uv run pytest -q tests/unit/test_v1_account_bindings.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
