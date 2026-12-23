FORCE-Task: T-F13-connector-quota-policy
FORCE-Domain: connector-quota

# Goal
In /Users/rishitsingh/Coding /Yantra implement connector quota coordination and provider data-processing restrictions. Spec dream_build.md §17.2 (lines 3100-3140), §17.7 and §17.8 (lines 3262-3302). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- File src/yantra/integrations/accounts/quota.py: `QuotaConfig{project_daily_units (default 5000), per_account_daily_units, max_concurrent_per_account, max_concurrent_project, operation_weights: Mapping[str,int] (e.g. list_drafts=10, search_threads=10, default 1)}`. `ConnectorQuota` with injectable clock: `async acquire(account_key, operation) -> QuotaPermit` (async context manager) enforcing per-account and per-project daily weighted units (UTC day reset; display `reset_at`), concurrency semaphores, and a circuit breaker: on provider quota error or Retry-After (record via `permit.record_retry_after(seconds)` / `record_quota_exhausted()`), the account (or project if flagged) is blocked until max(retry_after, reset); acquire raises `QuotaExhaustedError(reset_at, cost_uncertain=True)` immediately while blocked (no waiting beyond deadline). Unrelated accounts/connectors continue. Units are debited at acquire and not refunded (documented as conservative). Bounded memory (<= 4096 accounts tracked, LRU of idle).
- File src/yantra/integrations/accounts/policy.py: provider data policy. `ProviderDataPolicy.check(provider, data_class, purpose, destination) -> PolicyDecision` with explicit deny for Google Workspace data (provider google, data classes mail/calendar/technical_info) for purposes: persistent_memory, adaptation, training, evaluation_dataset, distillation; allow transient_task_context; technical info max retention 30 days (`max_retention(provider, data_class)`); a remote/cloud model destination requires a `disclosure_consent` flag AND is still denied if provider policy disallows regardless of consent. Microsoft: Mail.Send scope string is refused by `validate_requested_scopes(provider, scopes)` along with Google `https://mail.google.com/` when narrower scopes are configured (raise on any send-capable scope: Mail.Send, gmail.send).
- Typed errors deriving YantraError; generic messages.

# Scope
May create/edit only: src/yantra/integrations/accounts/quota.py, src/yantra/integrations/accounts/policy.py, tests/unit/test_v1_connector_quota.py, tests/unit/test_v1_provider_data_policy.py, docs/architecture/connector-quota.md (new). Do NOT edit src/yantra/integrations/accounts/__init__.py (another worker owns it; I will add exports). Off-limits everything else, dream_build.md. Do not stage or commit.

# Red first
Tests: weighted units exhaust per account while another account continues; project cap blocks all; Retry-After blocks until time passes (fake clock); concurrency bound; day reset; Google mail to persistent_memory denied even with consent; cloud model destination without consent denied; Mail.Send and gmail.send refused.

# Checks
uv run pytest -q tests/unit/test_v1_connector_quota.py tests/unit/test_v1_provider_data_policy.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
