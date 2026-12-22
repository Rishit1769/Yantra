# MCP external tool adapter boundary

Status: Implemented and unit-tested against a fake adapter. No live MCP
transport client is implemented here yet; this module is the
transport-agnostic boundary described by approved specification chapter 11
(§11.1–11.3.1 and the semantic-classification rule in §11.4).

## Modules

- `src/yantra/integrations/mcp/adapter.py` — bounded pydantic models and the
  `ExternalToolAdapter` protocol:
  `discover(limit, cursor)`, `invoke(authorized_call, deadline)`,
  `cancel(execution_id)`, `health()`.
- `src/yantra/integrations/mcp/catalog.py` — operator-configured
  `ExternalToolCatalog(TrustedServerConfig, adapter)`.
- `src/yantra/integrations/mcp/errors.py` — typed errors derived from
  `YantraError`; messages are generic and never echo server text.

## Classification boundary

`ToolSemantics` in operator configuration is the only source of a tool's
`side_effect`, `required_scopes` and `mail_operation`. Descriptor
`annotations` (such as `readOnlyHint`) and `description` are untrusted data:
they are bounded and retained for display only, never consulted for policy.
A discovered tool absent from `allowed_tools` is hidden; a configured tool
with prohibited mail semantics is refused at refresh.

## Pinning and change review

Discovery is paginated with at most 10 pages of at most 100 descriptors;
duplicate tool names within one server are refused. The first approved
descriptor pins a SHA-256 digest over name, description and input schema.
A later refresh that changes that digest marks the tool
`CHANGED_PENDING_REVIEW`: `resolve()` for new runs raises
`ToolChangePendingReviewError`, while `pinned(name, old_digest)` still returns
the old approved descriptor for active runs. `approve_change(name)` pins the
new digest and re-enables resolution.

## Availability and invocation outcomes

Adapter health or a transport failure marks the catalog unavailable; new
invocations raise `ExternalServiceUnavailableError`. `reconnect()` retries
health and rediscovery up to 5 times with exponential backoff capped at 30s
(injectable sleep) before becoming available again.

`ExternalToolCatalog.invoke()` normalizes outcomes: adapter timeout or elapsed
deadline becomes `timed_out`; cancellation calls `adapter.cancel` and becomes
`cancelled`; a transport failure after send becomes `ambiguous` and is never
retried for non-read-only tools. Read-only tools may retry once.

`to_tool_definitions(owner)` exports approved non-mail tools as async
`ToolDefinition`s with operator-declared scopes, risk and side-effect; an
executor invokes the adapter with the captured pinned digest and a deadline
derived from `timeout_seconds`.

## Known limitations

- Only the adapter boundary and catalog lifecycle exist; concrete stdio and
  Streamable HTTP transports, protocol-version negotiation (§11.4) and mail
  adapter registration are not implemented in this module.
- Non-identifier JSON schema property names are not mapped into the generated
  local input model and are refused as extra arguments.
