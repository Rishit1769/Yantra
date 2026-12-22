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

## Client and protocol revisions

`src/yantra/integrations/mcp/client.py` provides `McpClientAdapter`, which
satisfies the `ExternalToolAdapter` protocol over either transport. Two
revisions are explicitly supported and pinned by `McpClientConfig`:
`2025-11-25` (legacy) and `2026-07-28` (modern). A server-selected version
outside the configured allowed set raises `McpProtocolVersionError` and closes
the session.

- Legacy `2025-11-25`: `initialize` (protocolVersion, capabilities,
  clientInfo) then `notifications/initialized`; HTTP keeps the negotiated
  `Mcp-Session-Id` header and reinitializes after a disconnect.
- Modern `2026-07-28`: `server/discover` only, stateless; every HTTP request
  carries `MCP-Protocol-Version: 2026-07-28`. Legacy `initialize` is never sent.
- `tools/list` is bounded by the caller limit (<=100); invalid descriptors are
  protocol errors. `tools/call` strips the configured namespace prefix and
  maps JSON-RPC errors / `isError` to `failed`, while transport failures raise
  `ExternalTransportError` (normalized by the catalog as ambiguous).
  Cancellation sends `notifications/cancelled` with the request id.

`src/yantra/integrations/mcp/jsonrpc.py` frames newline-delimited JSON-RPC
2.0 for stdio and bounded JSON/SSE for HTTP with a 4 MiB message cap and JSON-RPC
error objects reduced to their numeric code (no server text retention).
`transport_stdio.py` spawns an operator-configured argv list only (`shell=False`)
with a minimal environment allowlist, fixed absolute cwd, bounded stderr drain
and process termination on close. `transport_http.py` requires HTTPS (an
explicit loopback HTTP test flag exists), never follows redirects, posts only to
the configured URL, and injects an audience-bound bearer token from an injected
`AccessTokenProvider` for the configured resource.

Server-originated requests (`sampling/createMessage`, `roots/list`,
`elicitation/create`) are routed through an injected `ServerRequestPolicy`;
the default denies every request with generic JSON-RPC errors. Sampling uses a
host callback with per-session call and output-token budgets and never holds
model credentials. Elicitation uses a trusted host callback bound to session,
request id and continuation token; duplicate continuation tokens are rejected.
Round trips per request are capped (<=8) and server requests per session are
capped (<=32); exceeding a cap cancels the pending request and closes the
session. `notifications/tools/list_changed` sets `requires_catalog_refresh`;
resources/prompts list_changed notifications are ignored and nothing is
auto-loaded.

## Known limitations

- Only the adapter boundary, catalog lifecycle and the two pinned MCP
  revisions over stdio/Streamable HTTP exist; mail adapter registration is not
  implemented in this module.
- Non-identifier JSON schema property names are not mapped into the generated
  local input model and are refused as extra arguments.
- Stdio server-originated requests are processed while a client request is in
  flight; idle unsolicited requests are handled at the next request.
- HTTP responses support direct JSON and bounded SSE event streams; legacy
  Server-Sent Events (SSE) transport is not implemented.
