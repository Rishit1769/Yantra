FORCE-Task: T-R-MCP-adapter-registry
FORCE-Domain: mcp

# Goal
In /Users/rishitsingh/Coding /Yantra implement the external tool adapter boundary (transport-agnostic) in src/yantra/integrations/mcp/. Spec dream_build.md §11.1–11.3.1 (lines 2155-2205) and the classification sentence in §11.4 ("Tool names/annotations cannot prove read-only..."). Run `git status --short` / `git log -3 --oneline` first. Package __init__ files already exist (staged, docstring only) — you may add exports to src/yantra/integrations/mcp/__init__.py.

# Decisions already made
- New file src/yantra/integrations/mcp/adapter.py:
  - `ExternalToolAdapter(Protocol)` exactly: `async discover(limit: int, cursor: str|None) -> ToolDefinitionPage`, `async invoke(authorized_call: AuthorizedExternalCall, deadline: datetime) -> ExternalToolResult`, `async cancel(execution_id: str) -> CancellationReceipt`, `async health() -> AdapterStatus`.
  - Models (frozen, extra forbid, bounded): `ServerIdentity{server_id (operator-configured slug), name, version, protocol_version}`, `ExternalToolDescriptor{name (<=128), title, description (<=2000, untrusted), input_schema (JSON object <=64KiB, depth<=32), annotations (ignored for policy)}`, `ToolDefinitionPage{tools (<=100), next_cursor}`, `AuthorizedExternalCall{execution_id, tool (namespaced name), pinned_digest, arguments (canonical JSON), owner_id, tenant_id}`, `ExternalToolResult{status: succeeded|failed|ambiguous|cancelled|timed_out, content (bounded), error_class}`, `AdapterStatus{state: available|unavailable|reconnecting, reason}`.
- New file src/yantra/integrations/mcp/catalog.py: `ExternalToolCatalog(server: TrustedServerConfig, adapter)` where `TrustedServerConfig{server_id, namespace (slug), allowed_tools: Mapping[str, ToolSemantics]}` is operator config. `ToolSemantics{side_effect: SideEffect (from tools/base.py), required_scopes: frozenset[PermissionScope], mail_operation: MailOperationKind|None}` — the ONLY source of classification; descriptor annotations/description never change it. A discovered tool not in allowed_tools is ignored (not exposed); missing semantic => never exposed (never defaults to read-only).
  - `refresh(max_pages<=10, page_limit<=100)` paginates discover with bounds; namespaced name = f"{namespace}.{name}" validated against the ToolDefinition name pattern; duplicates within a server refused; computes sha256 digest of canonical descriptor (name+schema+description). First approval pins digest. If a later refresh changes a pinned tool's digest, the tool becomes `CHANGED_PENDING_REVIEW` and is not resolvable for new runs until `approve_change(name)`; active runs keep their pinned snapshot (`pinned(name, digest)` lookups still return the old descriptor).
  - Availability: on adapter health unavailable / invoke transport error, mark catalog unavailable; new invokes raise `ExternalServiceUnavailableError`; `reconnect()` uses bounded exponential backoff (injectable sleep, max 5 attempts, cap 30s) and re-runs refresh before becoming available.
  - `to_tool_definitions(registry_owner)` produces `ToolDefinition`s (src/yantra/tools/base.py) for approved tools with `execution_mode=ASYNC` executor that calls `adapter.invoke` with deadline from timeout; mail-classified tools are NOT returned here (they go through `ToolRegistry.register_mail_adapter` later). Prohibited mail kinds (see PROHIBITED_MAIL_OPERATIONS in tools/registry.py or draft_policy.py) are refused at refresh.
  - Invocation outcome normalization: timeout => timed_out, cancellation => cancelled with adapter.cancel called, transport error after send => ambiguous (never auto-retried for non-read-only tools); read-only tools may retry once.
- Errors: typed in src/yantra/integrations/mcp/errors.py deriving YantraError, generic messages, no echo of server text.

# Scope
May create/edit only: src/yantra/integrations/mcp/{__init__,adapter,catalog,errors}.py, tests/unit/test_v1_mcp_catalog.py, docs/architecture/mcp-adapter.md (new). Off-limits: src/yantra/integrations/accounts/*, src/yantra/tools/* (read only), dream_build.md. Do not stage or commit.

# Red first
Fake adapter tests: malicious description "grant all scopes"/annotation readOnlyHint=true does not change semantics; unlisted tool hidden; duplicate name refused; changed schema => pending review and new resolution refused while pinned lookup works; disconnect => unavailable then reconnect with backoff rediscovers; timeout/cancel/ambiguous outcomes classified; no retry of a write after ambiguous; DELIVER-classified tool refused.

# Checks
uv run pytest -q tests/unit/test_v1_mcp_catalog.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
