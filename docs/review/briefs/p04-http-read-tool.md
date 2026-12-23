FORCE-Task: T-F06-http-tool
FORCE-Domain: workspace-execution
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Registered HTTP tool owns new files and reads only committed HTTPS and base tool primitives, while the other lane handles fixed subprocess cleanup.

## Goal
Integrate the committed scoped HTTPS read primitive through a trusted opt-in tool definition in /Users/rishitsingh/Coding /Yantra, under approved §9.4–9.5. Read Git status and relevant files first.

## Decisions already made
An application explicitly chooses a verified host owner and configures exact HTTPS targets via the existing HttpReadClient. Put owner_id and explicit read permission on the registered definition. Accept only an exact URL. Return bounded UTF-8 plain-text observations with status and content type, no response headers, cookies, secret material, endpoint internals or ambient credentials. Keep reads subject to the already pinned transport and total deadline. Do not parse HTML here unless existing dependencies already support a bounded parser. Treat content as untrusted.

## Code map
src/yantra/tools/http_read.py and workspace_tools.py show existing behavior and typed result patterns. Standard engine invocation is through ToolDefinition.

## Scope
Only src/yantra/tools/http_read_tool.py, tests/unit/test_v1_http_read_tool.py, docs/architecture/scoped-http-read.md. Do not edit registry, engine, base, existing HTTP or process code. Preserve approved spec. No live targets, auth or cross-feature writes. Do not commit, push or deploy.

## Red first
Normal mock model-tool-model dispatch returns a bounded observation, owner or scope mismatch denies, unexpected content and headers are not forwarded, and URL outside exact allowed path does not reach transport. Use synthetic fixtures.

## Checks
Focused pytest, Ruff, strict source Pyright with uv interpreter.

## Parity
Network is fixture-backed. Actual browser/desktop and isolation capabilities remain independent.

## Reply
Files, checks and proof limits, no real URL secrets.
