FORCE-Task: T-R-MCP-client-protocol
FORCE-Domain: mcp

# Goal
In /Users/rishitsingh/Coding /Yantra implement an MCP client that satisfies the verified `ExternalToolAdapter` protocol (commit fb62d1f, src/yantra/integrations/mcp/adapter.py) for two explicitly supported protocol revisions over stdio and Streamable HTTP. Spec dream_build.md §11.2 and §11.4 (lines 2170-2231). Run `git status --short` / `git log -3 --oneline` first. No new dependencies (use stdlib asyncio subprocess, json, httpx which is already a dependency).

# Decisions already made
- Files: src/yantra/integrations/mcp/jsonrpc.py (bounded JSON-RPC 2.0 framing: newline-delimited for stdio; max message 4 MiB; id correlation; error objects mapped to typed errors), transport_stdio.py (operator-configured argv list only, `shell=False`, minimal env allowlist, cwd fixed, stderr drained/bounded, process killed on close; reuse patterns from src/yantra/runtime/host_capacity.py minimal env if helpful), transport_http.py (Streamable HTTP via httpx.AsyncClient, HTTPS required except explicit loopback test mode, configured URL only, no redirects followed to other origins, `Authorization: Bearer` from an injected token provider whose token is audience-bound to the configured resource; never forwards tokens elsewhere; response size cap), client.py (`McpClientAdapter`).
- Revisions: SUPPORTED = ("2025-11-25", "2026-07-28"). Config pins an allowed set. Legacy era 2025-11-25: `initialize` (protocolVersion, capabilities, clientInfo) -> validate server-selected version is in allowed set and equals requested or a supported one, then `notifications/initialized`; keep `Mcp-Session-Id` header for HTTP; on disconnect reinitialize. Modern era 2026-07-28: `server/discover` request (no initialize), stateless; send `MCP-Protocol-Version` header on every HTTP request; never send legacy initialize when modern is pinned. Mismatched/unsupported version => `ExternalProtocolError` and close.
- Discovery: `tools/list` with cursor; page size bounded by caller limit (<=100), validate each tool shape into ExternalToolDescriptor; invalid => protocol error. invoke => `tools/call` with name (un-namespaced original) and arguments; map `isError` / JSON-RPC errors to ExternalToolResult failed; transport failure after send => raise ExternalTransportError (catalog classifies ambiguous). cancel => `notifications/cancelled` with requestId. health => available/unavailable.
- Server-originated requests (sampling/createMessage, roots/list, elicitation/create, and MRTR continuations): route to an injected `ServerRequestPolicy` Protocol; default policy denies all with JSON-RPC error -32601/-32603 style generic. Sampling if allowed must go through a host callback with budget counter (max calls per session, max output tokens) — the client never holds model credentials. Elicitation requires a host `TrustedElicitation` callback bound to (session, request id, continuation token); duplicate continuation token => reject. Bound round trips per request (<=8), wait time (deadline), and server requests per session (<=32); exceed => cancel request and close session.
- Resources/prompts: not auto-loaded; no API in this task beyond refusing unsolicited list_changed effects (on `notifications/tools/list_changed` mark adapter as needing catalog refresh via a flag the catalog can read).

# Scope
May create/edit: the four new files above, src/yantra/integrations/mcp/__init__.py (exports), src/yantra/integrations/mcp/errors.py (add errors only), tests/unit/test_v1_mcp_client.py, tests/fixtures/mcp/fake_stdio_server.py (a small scripted fake server for both eras, run via sys.executable), docs/architecture/mcp-adapter.md (protocol section). Off-limits: catalog.py/adapter.py semantics, src/yantra/integrations/accounts/*, dream_build.md. Do not stage or commit.

# Red first
Tests: stdio legacy handshake + tools/list pagination + tools/call against fake server; modern era over httpx.MockTransport asserts no `initialize` sent and MCP-Protocol-Version header present; server choosing an unsupported version rejected; oversized message rejected; sampling request denied by default; elicitation with duplicate continuation rejected; round-trip cap closes session; disconnect (server exits) => health unavailable and invoke raises transport error; HTTP redirect to another origin not followed; bearer token not sent to non-configured URL.

# Checks
uv run pytest -q tests/unit/test_v1_mcp_client.py tests/unit/test_v1_mcp_catalog.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
