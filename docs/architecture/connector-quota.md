# Connector Quota Coordination and Provider Data Policy

Status: implemented for the approved v1.0.0 connector slice (spec sections
17.2, 17.7, 17.8). Scope and limitation notes are recorded at the end.

This document describes `yantra.integrations.accounts.quota` and
`yantra.integrations.accounts.policy`. Both are local, in-process building
blocks; they do not coordinate across independent installations and do not
persist state.

## Quota configuration

`QuotaConfig` (frozen Pydantic model, `extra="forbid"`):

| Field | Default | Meaning |
|---|---|---|
| `project_daily_units` | `5000` | Shared project daily weighted units (official Standard Tier figure) |
| `per_account_daily_units` | `2000` | Per-account daily weighted units |
| `max_concurrent_per_account` | `2` | Concurrent requests per account |
| `max_concurrent_project` | `4` | Concurrent requests across the project |
| `operation_weights` | `{"list_drafts": 10, "search_threads": 10}` | Weighted units per operation; unknown operations use the `"default"` entry or `1` |
| `max_tracked_accounts` | `4096` | Hard ceiling for tracked accounts (LRU eviction of idle accounts) |

All numeric fields are bounded positive integers. `ConnectorQuota(config,
clock=...)` accepts an injectable clock returning UTC epoch seconds (default
`time.time`), so day boundaries and Retry-After blocks are deterministic in
tests.

## Permit semantics

`await quota.acquire(account_key, operation)` returns a `QuotaPermit` usable as
an async context manager (or released with `permit.release()`).

- Daily windows reset at UTC midnight; `quota.reset_at()` and
  `QuotaExhaustedError.reset_at` display the next reset epoch second.
- Weighted units are debited from both the account and project counters at
  acquire time and are never refunded, even if the operation fails or is
  cancelled. This is conservative because provider-side consumption is not
  observable locally; `QuotaExhaustedError.cost_uncertain` is therefore `True`.
- Project and account concurrency semaphores are acquired in a fixed order
  (project then account) to avoid deadlock.
- Acquiring while blocked or out of units raises `QuotaExhaustedError`
  immediately; it never waits for the deadline.
- `permit.record_retry_after(seconds)` blocks the account until `now +
  seconds`. `permit.record_quota_exhausted(project_wide=False)` blocks the
  account until the next UTC reset; `project_wide=True` blocks every account in
  the shared project. Combined blocks keep the later deadline, so a Retry-After
  and a reset together block until `max(retry_after, reset)`. Unrelated accounts
  and other connectors continue to operate.
- Idle accounts are evicted least-recently-used once `max_tracked_accounts` is
  reached. If every tracked account is in flight, acquire raises
  `QuotaTrackingLimitError` instead of growing memory.

Errors derive from `YantraError`: `QuotaError`, `QuotaExhaustedError`
(`connector_quota_exhausted`), and `QuotaTrackingLimitError`
(`connector_quota_tracking_limit`). Messages are generic and contain no
identifiers or tokens.

## Provider data policy

`ProviderDataPolicy.check(provider, data_class, purpose, destination,
disclosure_consent=False) -> PolicyDecision` returns an explicit allow/deny. It
defaults to deny for unknown providers, data classes, purposes, and malformed
inputs.

Google Workspace data (`provider="google"`, `data_class` in `mail`,
`calendar`, `technical_info`):

- `transient_task_context` is the only allowed purpose.
- `persistent_memory`, `adaptation`, `training`, `evaluation_dataset` and
  `distillation` are denied with reason `provider_policy_denied`, regardless of
  `disclosure_consent` or destination.
- Any non-local destination (anything not labelled `local`, `local_model`,
  `local_only`, `device`, `on_device`, or prefixed `local_`/`local-`) is treated
  as remote/cloud and requires `disclosure_consent=True`; without it the
  decision is `disclosure_consent_required`. Consent only satisfies the
  disclosure gate and never overrides a provider-policy denial.

Microsoft (`provider="microsoft"`): `transient_task_context` and
`persistent_memory` are allowed locally; training, evaluation, distillation and
adaptation are denied. Remote destinations still require disclosure consent.

`max_retention(provider, data_class)` returns `timedelta(days=30)` for Google
Technical Information and zero (`timedelta(0)`) for Google mail/calendar,
signalling that no persistent-retention basis is defined in this slice. Other
combinations return `None` (no local ceiling; provider terms still apply).

## Scope validation

`validate_requested_scopes(provider, scopes)` returns the deduplicated,
order-preserving tuple of valid scopes or raises `ScopePolicyError`
(a `YantraError` subclass) with a generic message that does not echo the scope:

- Microsoft: `Mail.Send` and its variants (`Mail.Send.Shared`, full Graph URL).
- Google: `gmail.send`, `https://www.googleapis.com/auth/gmail.send`,
  `https://mail.google.com/`, and `gmail.modify` (carries send capability).
- Malformed, whitespace-containing, empty, oversized, or non-string scope lists
  are refused; passing a bare string is refused.

## Known limitations

- Local estimates only; project-wide consumption across installations is not
  observable here. Maintainers still monitor the official provider dashboard.
- State is in-memory per `ConnectorQuota` instance; there is no durable quota
  ledger or cross-process coordination.
- `validate_requested_scopes` enforces the send-capability gate only; full
  scope verification remains a separate provider-registration dependency.
- No provider network calls, token handling, or credential access happen in
  these modules.
