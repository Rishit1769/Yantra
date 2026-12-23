FORCE-Task: T-F15-cli-connect
FORCE-Domain: cli

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Corrective follow-up to commit a5af756. `accounts.begin_connect`/`accounts.reauthorize` in src/yantra/runtime/service/server.py store a PendingAuthorization, but nothing completes it, so `yantra connect gmail` can never bind an account. Add the completion step. Spec: dream_build.md 23.4 Connect row and 23.5 (trusted browser/prompt, nothing secret in argv/logs).

# Decisions
- Add service method `accounts.complete_connect` with params `attempt_id` and `callback_url`. The server parses the query from the loopback callback URL, looks up and removes the pending attempt (single use, expired attempts rejected), and calls the existing `complete_authorization` in src/yantra/integrations/accounts/oauth.py. It uses the server's injected registry/vault/id_token_verifier/httpx client. Add these as optional constructor injections following the existing accounts pattern. If they are absent, return the existing unavailable error. Return only the allowlisted `_account_summary`.
- Begin attempts must use a concrete loopback redirect. The CLI side, in src/yantra/cli_runtime.py, opens a one-shot stdlib loopback HTTP listener on 127.0.0.1 with an ephemeral port. It passes that redirect URI to begin_connect (add an optional `redirect_uri` param; validate that it is loopback http). It prints the authorization URL, waits up to a bounded timeout (e.g. 300s; configurable for tests) for a single GET callback, replies with a plain "you can close this window" page, and then calls complete_connect. As a fallback with `--manual`, it reads the redirected URL via getpass (not echoed). The authorization code and state must never be printed or logged.
- Add the matching client method to RuntimeServiceClient and the CLI Protocol.

# Scope
src/yantra/cli.py, src/yantra/cli_runtime.py, src/yantra/runtime/service/{server,client}.py, tests/unit/test_v1_cli_commands.py, tests/unit/test_v1_runtime_service.py, docs/features/cli.md.

# Red first
Server: complete_connect binds an account via fakes; second use is rejected; expired is rejected; the code value is absent from the response. CLI: the loopback listener receives a simulated callback (the test issues an HTTP GET to the printed redirect) and stdout has no code/state; the timeout path exits non-zero.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "cli or runtime_service" && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
