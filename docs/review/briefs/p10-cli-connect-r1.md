FORCE-Task: T-F15-cli-connect
FORCE-Domain: cli

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path contains a space). Replace the honest "not available" stubs for `yantra connect …` and `yantra remote …` (src/yantra/cli.py ~lines 405-414) with real service-backed behaviour. Spec: dream_build.md 23.4 Connect/Remote rows and 23.5 (credentials via trusted prompt/browser, never argv or logs). Do not edit dream_build.md.

# Decisions already made
- Add optional runtime-service methods, authorized via the existing `_authorize_service` path in src/yantra/runtime/service/server.py `_dispatch`: `accounts.list`, `accounts.disconnect`, `accounts.begin_connect` (returns a provider authorization URL from the existing PKCE loopback flow in src/yantra/integrations/accounts/oauth.py, plus an opaque attempt id), `accounts.reauthorize`, `remote.list`, `remote.revoke`, `remote.status`, `remote.begin_pair` (returns a short pairing code from src/yantra/remote/pairing.py). The server gets these capabilities from optional injected registries/services. If one is not configured, return a typed `UnknownMethodError`/unavailable error, which the CLI renders as a clear non-zero message.
- Add matching typed methods to RuntimeServiceClient (src/yantra/runtime/service/client.py), and add them to the CLI ServiceClient Protocol in src/yantra/cli_runtime.py.
- The CLI prints the authorization URL / pairing code only. Never print tokens, refresh tokens, client secrets or raw provider payloads. Add no secret flags.
- Any disconnect/revoke goes through the existing binding/pairing modules, so grant revocation, approval cancellation and credential deletion semantics are reused rather than reimplemented.
- No new dependencies. Optional-extra imports stay lazy (importlib + Any).

# Scope (allowed files)
src/yantra/cli.py, src/yantra/cli_runtime.py, src/yantra/cli_events.py, src/yantra/runtime/service/{server,client}.py, tests/unit/test_v1_cli_*.py, tests/unit/test_v1_runtime_service*.py (append only), docs/features/cli.md (move connect/remote from Planned to Implemented only for what actually works).

# Red first
Tests with fake registries: list/disconnect/revoke round-trip over real IPC; unconfigured capability -> CLI non-zero clear error; no secret strings appear in stdout/stderr (seed fake tokens and assert absent); argparse has no token/secret options.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "cli or runtime_service or tui" && uv run pytest -q

# Parity
Use the same authorization as the existing methods; no bypass.

# Reply
Files changed, test counts, deviations, LANE NOTES. Do not commit.
